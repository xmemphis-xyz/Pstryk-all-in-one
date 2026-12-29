"""Rachunek miesięczny z Tarczą Pstryk - czyste obliczenia, bez zależności od HA.

Zasady Tarczy (regulaminy na pstryk.pl/regulaminy):
* 2025-2026: (energia + opłata za obsługę) brutto / kWh <= 0,61 zł (2025: 0,62 zł)
* 2027:      sama energia netto / kWh <= 0,50 zł
Limit dotyczy średniej ważonej zużyciem z całego miesiąca, nie pojedynczych godzin,
i nie obejmuje dystrybucji.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from typing import Any, Iterable, Mapping, Optional

VAT = 0.23
EXCISE = 0.005  # zł/kWh
BASIS_GROSS_WITH_SERVICE = "energia + obsługa (brutto)"
BASIS_NET_ENERGY = "sama energia (netto)"

# rok -> (limit zł/kWh, podstawa). Nowy rok = jedna nowa linia.
SHIELD_RULES: dict[int, tuple[float, str]] = {
    2025: (0.62, BASIS_GROSS_WITH_SERVICE),
    2026: (0.61, BASIS_GROSS_WITH_SERVICE),
    2027: (0.50, BASIS_NET_ENERGY),
}


@dataclass(frozen=True)
class Shield:
    """Wynik Tarczy dla miesiąca."""

    discount: float  # rabat brutto, zł
    average: Optional[float]  # średnia w podstawie danego roku, zł/kWh
    limit: Optional[float]
    basis: Optional[str]

    @property
    def active(self) -> bool:
        return self.discount > 0


@dataclass(frozen=True)
class Bill:
    """Rachunek za jeden miesiąc kalendarzowy (kwoty brutto, zł)."""

    year: int
    month: int
    kwh: float
    energy_net: float
    service_net: float
    excise: float
    total_before: float
    sold_value: float
    shield: Shield
    data_until: datetime
    live_hours: int = 0
    fixed_net: float = 0.0  # dystrybucja stała i opłata mocowa

    @property
    def total(self) -> float:
        return self.total_before - self.shield.discount

    @property
    def average_all_in(self) -> Optional[float]:
        """Średni koszt 1 kWh ze wszystkimi opłatami, po rabacie Tarczy."""
        return self.total / self.kwh if self.kwh > 0 else None

    @property
    def average_variable(self) -> Optional[float]:
        """Jak wyżej, ale bez opłat stałych, które płaci się niezależnie od zużycia."""
        if self.kwh <= 0:
            return None
        return (self.total - self.fixed_net * (1 + VAT)) / self.kwh

    @property
    def energy_gross(self) -> float:
        return self.energy_net * (1 + VAT)

    @property
    def service_gross(self) -> float:
        return self.service_net * (1 + VAT)

    @property
    def distribution_gross(self) -> float:
        """Reszta rachunku: dystrybucja zmienna i stała oraz opłata mocowa."""
        return self.total_before - self.energy_gross - self.service_gross - self.excise

    @property
    def forecast_factor(self) -> float:
        """Ile razy cały miesiąc jest dłuższy od okresu, za który są dane."""
        tz = self.data_until.tzinfo
        start = datetime(self.year, self.month, 1, tzinfo=tz)
        days = calendar.monthrange(self.year, self.month)[1]
        elapsed = (self.data_until.replace(tzinfo=None) - start.replace(tzinfo=None)).total_seconds()
        return max(days * 86400 / elapsed, 1.0) if elapsed > 0 else 1.0


def shield_discount(year: int, kwh: float, energy_net: float, service_net: float) -> Shield:
    """Rabat Tarczy (brutto) za miesiąc."""
    rule = SHIELD_RULES.get(year)
    if rule is None:
        return Shield(0.0, None, None, None)
    limit, basis = rule
    if kwh <= 0:
        return Shield(0.0, None, limit, basis)
    if basis == BASIS_GROSS_WITH_SERVICE:
        cost = (energy_net + service_net) * (1 + VAT)
        over = cost - limit * kwh
        # Faktury za 10 i 11.2026: do rabatu dochodzi VAT od akcyzy.
        discount = over + EXCISE * kwh * VAT if over > 0 else 0.0
    else:
        cost = energy_net
        discount = max(cost - limit * kwh, 0.0) * (1 + VAT)
    return Shield(discount, cost / kwh, limit, basis)


def price_with_shield(
    year: int, price_gross: float, energy_net: float, service_net: float
) -> Optional[float]:
    """Koszt kolejnej kWh w tej godzinie, gdy miesiąc jest ponad limitem Tarczy.

    Ponad limitem godzinowa cena giełdowa przestaje mieć znaczenie: zostaje limit,
    dystrybucja i akcyza.
    """
    rule = SHIELD_RULES.get(year)
    if rule is None:
        return None
    limit, basis = rule
    if basis == BASIS_GROSS_WITH_SERVICE:
        return price_gross - (energy_net + service_net) * (1 + VAT) + limit - EXCISE * VAT
    return price_gross - energy_net * (1 + VAT) + limit * (1 + VAT)


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse(value: Any) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


@dataclass
class Hour:
    """Zużycie i koszt jednej godziny. Koszty netto poza `total`, który jest brutto."""

    kwh: float = 0.0
    energy: float = 0.0
    service: float = 0.0
    excise: float = 0.0
    total: float = 0.0
    fixed: float = 0.0


@dataclass(frozen=True)
class ApiData:
    """Rozliczone godziny z API oraz wartość sprzedaży każdej godziny."""

    billed: Mapping[datetime, Hour]
    sold: Mapping[datetime, float]
    fetched_at: datetime


def parse_api(
    usage_frames: Iterable[Mapping[str, Any]],
    cost_frames: Iterable[Mapping[str, Any]],
    fetched_at: datetime,
) -> ApiData:
    """Odczytaj ramki godzinowe. Godziny bez kosztu lub bez jego rozbicia są pomijane."""
    kwh_by_start = {
        _parse(f.get("start")): _num(f.get("fae_usage")) or 0.0 for f in usage_frames or ()
    }
    billed: dict[datetime, Hour] = {}
    sold: dict[datetime, float] = {}
    for frame in cost_frames or ():
        start = _parse(frame.get("start"))
        if start is None:
            continue
        sold[start] = _num(frame.get("energy_sold_value")) or 0.0
        cost, energy = _num(frame.get("fae_cost")), _num(frame.get("energy_cost_net"))
        used = kwh_by_start.get(start, 0.0)
        if cost is None or energy is None or (cost == 0 and used > 0) or not (cost or used):
            continue
        billed[start] = Hour(
            used, energy, _num(frame.get("service_cost_net")) or 0.0,
            _num(frame.get("excise")) or 0.0, cost,
            (_num(frame.get("fix_dist_cost_net")) or 0.0) + (_num(frame.get("power_fee_cost_net")) or 0.0),
        )
    return ApiData(billed, sold, fetched_at)


def month_bill(
    api: ApiData, live: Mapping[datetime, Hour], year: int, month: int, tz: tzinfo, now: datetime
) -> Optional[Bill]:
    """Rachunek miesiąca: godziny z API, a najświeższe z lokalnego licznika.

    Godzinę zakończoną co najmniej 15 min przed pobraniem danych bierzemy z API.
    Młodszą z tego źródła, które widziało więcej kWh.
    """
    def in_month(start: datetime) -> bool:
        local = start.astimezone(tz)
        return (local.year, local.month) == (year, month)

    one_hour = timedelta(hours=1)
    chosen = {start: hour for start, hour in api.billed.items() if in_month(start)}
    live_hours = 0
    for start, hour in live.items():
        if not in_month(start) or hour.kwh <= 0:
            continue
        known = chosen.get(start)
        final = start + one_hour <= api.fetched_at - timedelta(minutes=15)
        if known is None or (not final and hour.kwh > known.kwh):
            chosen[start] = hour
            live_hours += 1
    if not chosen:
        return None

    kwh, energy, service, excise, total, fixed = (
        sum(getattr(h, name) for h in chosen.values())
        for name in ("kwh", "energy", "service", "excise", "total", "fixed")
    )
    last = max(chosen)
    until = min(last + one_hour, now if last in live else max(api.fetched_at, last))
    return Bill(
        year, month, kwh, energy, service, excise, total,
        sum(value for start, value in api.sold.items() if in_month(start)),
        shield_discount(year, kwh, energy, service), until.astimezone(tz), live_hours, fixed,
    )


def previous_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def deposit_used(total: float, balance: float) -> float:
    """Ile depozytu pokryje rachunek."""
    return min(max(total, 0.0), max(balance, 0.0))


def roll_deposit(balance: float, bill: Bill) -> float:
    """Saldo po rozliczeniu miesiąca: minus rachunek, plus wartość sprzedaży."""
    return balance - deposit_used(bill.total, balance) + bill.sold_value
