"""Tarcza na dwóch prawdziwych fakturach i cały przepływ w Home Assistant."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import State
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry, async_fire_time_changed, mock_restore_cache_with_extra_data,
)

from custom_components.pstryk_aio.bill import price_with_shield, shield_discount

TZ = ZoneInfo("Europe/Warsaw")
UTC = ZoneInfo("UTC")
URL = "https://api.pstryk.pl/integrations/meter-data/unified-metrics/"
SALE = "https://api.pstryk.pl/integrations/prosumer-pricing/"


def test_invoice_november_2026_user():
    """Faktura prognozowana za 11.2026: 1354,40 kWh, średnia 1,060 zł/kWh."""
    r = shield_discount(2026, 1354.40, 1302.84 / 1.23, 133.27 / 1.23)
    assert round(r.discount, 2) == 611.48
    assert round(r.average, 3) == 1.060
    assert round(1302.84 + 133.27 + 303.67 + 6.77 - r.discount, 2) == 1135.07


def test_invoice_november_2026():
    r = shield_discount(2026, 1513.586, 1197.73 / 1.23, 148.94 / 1.23)
    assert round(r.discount, 2) == 425.12


def test_rules():
    assert shield_discount(2027, 100, 60, 8).discount == pytest.approx(12.30)
    assert shield_discount(2027, 100, 49, 8).discount == 0
    assert shield_discount(2026, 100, 41, 8).discount == 0
    assert shield_discount(2028, 100, 90, 8).limit is None
    assert shield_discount(2026, 0, 0, 0).average is None


@pytest.mark.parametrize("year", [2026, 2027])
def test_marginal_price_matches_bill(year):
    """Dołożenie 1 kWh po dowolnej cenie zmienia rachunek dokładnie o cenę z Tarczą."""
    def total(kwh, energy):
        gross = (energy + kwh * 0.08 + kwh * 0.2) * 1.23 + kwh * 0.005
        return gross - shield_discount(year, kwh, energy, kwh * 0.08).discount
    for tge in (0.05, 0.9, 1.8):
        gross = (tge + 0.08 + 0.2) * 1.23 + 0.005
        delta = total(301, 300 * 0.7 + tge) - total(300, 300 * 0.7)
        assert price_with_shield(year, gross, tge, 0.08) == pytest.approx(delta)


def hour(start, kwh=1.0, tge=0.7, sold=0.5, billed=True):
    total = (tge + 0.08 + 0.2) * kwh * 1.23 + 0.005 * kwh + 0.05
    f = lambda d: d.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"start": f(start), "end": f(start + timedelta(hours=1)), "metrics": {
        "meter_values": {"energy_active_import_register": kwh, "energy_active_export_register": 1, "energy_balance": 0},
        "cost": {"energy_import_cost": total, "energy_cost_net": tge * kwh, "service_cost_net": .08 * kwh,
                 "excise": .005 * kwh, "fix_dist_cost_net": .05 / 1.23, "power_fee_cost_net": 0, "energy_sold_value": sold, "energy_balance_value": total - sold}
                if billed else {"energy_import_cost": 0, "energy_cost_net": 0, "energy_sold_value": 0},
        "pricing": {"tge_price": tge, "price_prosumer_net": tge, "price_prosumer_gross": tge * 1.23, "price_net": tge, "price_gross": (tge + .28) * 1.23 + .005, "service_price": .08}}}


class Api:
    """Udaje API: dane do `now`, licznik zapytań, opcjonalne 429."""
    def __init__(self, mock):
        self.calls, self.fail, self.lag = [], False, timedelta(0)
        from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMockResponse as R
        async def answer(method, url, data):
            q = dict(url.query)
            self.calls.append((dt_util.utcnow(), q.get("metrics", "sale")))
            if self.fail:
                return R(method, url, status=429, text="Expected available in 1500 seconds")
            p = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00"))
            t, end, frames = p(q["window_start"]), p(q["window_end"]), []
            now = dt_util.utcnow()
            if t > now and now.astimezone(TZ).hour < 14:
                return R(method, url, json={"frames": []}, headers={"Content-Type": "application/json"})
            while t < end:
                billed = t + timedelta(hours=1) <= min(end, now) - self.lag
                frames.append(hour(t, billed=billed)); t += timedelta(hours=1)
            return R(method, url, json={"frames": frames}, headers={"Content-Type": "application/json"})
        import re
        mock.get(re.compile("https://api.pstryk.pl/.*"), side_effect=answer)


async def setup(hass, freezer, mock, when, options=None, **kw):
    await hass.config.async_set_time_zone("Europe/Warsaw")
    freezer.move_to(when)
    api = Api(mock)
    for k, v in kw.items(): setattr(api, k, v)
    entry = MockConfigEntry(domain="pstryk_aio", version=7, data={"api_key": "x"}, title="Pstryk AIO", options=options or {})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return api, entry


def val(hass, eid):
    s = hass.states.get(eid); assert s, eid
    return float(s.state)


async def test_flow_december_to_january(hass, freezer, aioclient_mock):
    api, _ = await setup(hass, freezer, aioclient_mock, datetime(2026, 12, 29, 10, 20, tzinfo=TZ))
    h = 28 * 24 + 10  # rozliczone godziny; bieżąca (niepełna) pominięta
    s = hass.states.get("sensor.pstryk_aio_rachunek_z_tarcza")
    print(s.state, dict(s.attributes))
    before = h * ((.98) * 1.23 + .005 + .05)
    disc = h * (.78 * 1.23 - .61 + .00115)
    assert s.attributes["zuzycie_kwh"] == h
    assert float(s.state) == pytest.approx(before - disc, abs=.01)
    assert val(hass, "sensor.pstryk_aio_rabat_tarcza") == pytest.approx(disc, abs=.01)
    # suma pozycji = rachunek
    a = s.attributes
    assert a["energia"] + a["obsluga"] + a["dystrybucja"] + a["akcyza"] - a["rabat_tarcza"] == pytest.approx(float(s.state), abs=.03)
    # depozyt startowy = sprzedaż z listopada (720 h x 0,5)
    assert val(hass, "number.pstryk_aio_saldo_depozytu") == 360
    assert val(hass, "sensor.pstryk_aio_do_zaplaty") == pytest.approx(float(s.state) - 360, abs=.01)
    assert val(hass, "sensor.pstryk_aio_prognoza_rachunku") == pytest.approx((before - disc) * 744 / h, abs=.01)
    assert val(hass, "sensor.pstryk_aio_cena_teraz_z_tarcza") == pytest.approx(.61 + .2 * 1.23 + .005 - .00115, abs=1e-4)
    avg = hass.states.get("sensor.pstryk_aio_srednia_cena_kwh")
    assert float(avg.state) == pytest.approx((before - disc) / h, abs=1e-4)
    assert avg.attributes["bez_oplat_stalych"] == pytest.approx((before - disc) / h - .05, abs=1e-4)
    # stare encje nadal działają
    assert val(hass, "sensor.pstryk_aio_miesieczne_zuzycie_energii_kwh") > 0
    # ręczna korekta salda
    await hass.services.async_call("number", "set_value", {"entity_id": "number.pstryk_aio_saldo_depozytu", "value": 100}, blocking=True)
    await hass.async_block_till_done()
    assert val(hass, "sensor.pstryk_aio_do_zaplaty") == pytest.approx(float(s.state) - 100, abs=.01)

    # przez Nowy Rok, co 5 minut
    t = datetime(2026, 12, 29, 10, 20, tzinfo=TZ)
    end = datetime(2027, 1, 1, 6, 0, tzinfo=TZ)
    while t.astimezone(UTC) < end.astimezone(UTC):
        t = (t.astimezone(UTC) + timedelta(minutes=5)).astimezone(TZ)
        freezer.move_to(t); async_fire_time_changed(hass, t); await hass.async_block_till_done()
    # limit 3 zapytania/h na endpoint w każdym przesuwnym oknie
    ts = [c[0] for c in api.calls if c[1] != "sale"]
    ts = [x for x in ts if x > ts[0] + timedelta(minutes=5)]  # start zużywa 3 naraz
    worst = max(sum(1 for y in ts if x <= y < x + timedelta(hours=1)) for x in ts)
    print("max/h", worst); assert worst <= 3
    prev = hass.states.get("sensor.pstryk_aio_rachunek_poprzedni_miesiac")
    assert prev.attributes["miesiac"] == "2026-12" and prev.attributes["zuzycie_kwh"] == 744
    assert prev.attributes["limit"] == .61
    dec = 744 * (.98 * 1.23 + .055 - (.78 * 1.23 - .61 + .00115))
    assert float(prev.state) == pytest.approx(dec, abs=.01)
    # 100 zł zużyte w grudniu, wpada sprzedaż z grudnia 744 x 0,5
    assert val(hass, "number.pstryk_aio_saldo_depozytu") == 372
    assert hass.states.get("sensor.pstryk_aio_rabat_tarcza").attributes["limit"] == .50
    assert val(hass, "sensor.pstryk_aio_srednia_cena_tarczy") == pytest.approx(.7)

    # 429: ostatnie wartości zostają
    kept = hass.states.get("sensor.pstryk_aio_rachunek_z_tarcza").state
    api.fail = True
    for _ in range(12):
        t += timedelta(minutes=5); freezer.move_to(t); async_fire_time_changed(hass, t); await hass.async_block_till_done()
    assert hass.states.get("sensor.pstryk_aio_rachunek_z_tarcza").state == kept


async def test_live_meter(hass, freezer, aioclient_mock):
    """BleBox: trzy fazy dopisują zużycie na żywo, API potem je zastępuje bez podwajania."""
    phases = [f"sensor.blebox_l{i}" for i in (1, 2, 3)]
    unit = {"unit_of_measurement": "kWh", "device_class": "energy"}
    for e in phases: hass.states.async_set(e, "1000", unit)
    start = datetime(2026, 12, 29, 10, 0, 30, tzinfo=TZ)
    api, entry = await setup(hass, freezer, aioclient_mock, start, options={"live_energy_entities": phases})
    bill = lambda: hass.states.get("sensor.pstryk_aio_rachunek_z_tarcza")
    h = 28 * 24 + 10
    assert bill().attributes["zuzycie_kwh"] == h
    base = float(bill().state)
    async def run(minutes, step):
        nonlocal start
        for _ in range(minutes):
            start += timedelta(minutes=1); freezer.move_to(start)
            for i, e in enumerate(phases):
                run.v[i] += step; hass.states.async_set(e, str(run.v[i]), unit)
            async_fire_time_changed(hass, start); await hass.async_block_till_done()
    run.v = [1000.0] * 3
    api.fail = True
    await run(20, 0.02)  # 20 min x 3 x 0,02 = 1,2 kWh
    assert bill().attributes["zuzycie_kwh"] == pytest.approx(h + 1.2, abs=.07)
    assert bill().attributes["godziny_na_zywo"] == 1
    # przy aktywnej Tarczy każda kWh kosztuje limit + dystrybucję, nie cenę giełdową
    per_kwh = .61 + .2 * 1.23 + .005 - .00115
    got = bill().attributes["zuzycie_kwh"] - h
    assert float(bill().state) - base == pytest.approx(got * per_kwh, abs=.02)
    # licznik niedostępny i powrót nie psują sumy
    hass.states.async_set(phases[0], "unavailable")
    await run(5, 0.02)
    # API wraca: 10:00-11:00 ma w API 1 kWh, więc nadpisuje pomiar
    api.fail = False
    await run(150, 0.01)
    k = bill().attributes["zuzycie_kwh"]
    assert h + 2 <= k <= h + 2 + 60 * .03 * 1.6, k
    # zmiana opcji nie wysypuje integracji
    res = await hass.config_entries.options.async_init(entry.entry_id)
    assert res["type"] == "form"
    res = await hass.config_entries.options.async_configure(res["flow_id"], {"live_energy_entities": phases[:1]})
    assert res["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options["live_energy_entities"] == phases[:1]


async def test_deposit_survives_restart(hass, freezer, aioclient_mock):
    st = State("number.pstryk_aio_saldo_depozytu", "812.5", {"miesiac": "2026-12"})
    mock_restore_cache_with_extra_data(hass, [(st, {"native_value": 812.5, "native_min_value": 0, "native_max_value": 1e5, "native_step": .01, "native_unit_of_measurement": "PLN"})])
    await setup(hass, freezer, aioclient_mock, datetime(2026, 12, 29, 10, 20, tzinfo=TZ))
    assert val(hass, "number.pstryk_aio_saldo_depozytu") == 812.5
    assert val(hass, "sensor.pstryk_aio_do_zaplaty") == max(0, round(val(hass, "sensor.pstryk_aio_rachunek_z_tarcza") - 812.5, 2))


async def test_no_data(hass, freezer, aioclient_mock):
    await setup(hass, freezer, aioclient_mock, datetime(2026, 12, 29, 10, 20, tzinfo=TZ), fail=True)
    assert hass.states.get("sensor.pstryk_aio_rachunek_z_tarcza").state == "unknown"
