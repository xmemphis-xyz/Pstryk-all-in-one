"""Sensory rachunku z Tarczą Pstryk. Korzystają z danych, które koordynator już pobrał."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .bill import Bill, deposit_used, previous_month, price_with_shield
from .bill_engine import DEFAULT_SERVICE_PRICE, BillEngine
from .const import DEFAULT_NAME, DOMAIN


def device_info(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title or DEFAULT_NAME,
        manufacturer="Pstryk",
        model="AiO",
        entry_type=DeviceEntryType.SERVICE,
        configuration_url="https://app.pstryk.pl",
    )


def _breakdown(bill: Bill) -> dict[str, Any]:
    return {
        "miesiac": f"{bill.year}-{bill.month:02d}",
        "zuzycie_kwh": round(bill.kwh, 3),
        "energia": round(bill.energy_gross, 2),
        "obsluga": round(bill.service_gross, 2),
        "dystrybucja": round(bill.distribution_gross, 2),
        "akcyza": round(bill.excise, 2),
        "przed_tarcza": round(bill.total_before, 2),
        "rabat_tarcza": round(bill.shield.discount, 2),
        "tarcza_aktywna": bill.shield.active,
        "godziny_na_zywo": bill.live_hours,
        "dane_do": bill.data_until.isoformat(timespec="seconds"),
    }


def _shield_attrs(bill: Bill) -> dict[str, Any]:
    return {
        "limit": bill.shield.limit,
        "podstawa": bill.shield.basis or "brak zasad Tarczy dla tego roku",
        "tarcza_aktywna": bill.shield.active,
    }


def _round4(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value, 4)


def _average_attrs(bill: Bill) -> dict[str, Any]:
    return {
        "bez_oplat_stalych": _round4(bill.average_variable),
        "oplaty_stale": round(bill.fixed_net * 1.23, 2),
        "zuzycie_kwh": round(bill.kwh, 3),
        "tarcza_aktywna": bill.shield.active,
    }


@dataclass(frozen=True)
class BillSensorSpec:
    key: str
    name: str
    icon: str
    value: Callable[[Bill, float], Optional[float]]
    attrs: Callable[[Bill, float], dict[str, Any]] = lambda bill, deposit: {}
    previous: bool = False
    money: bool = True
    statistics: bool = False


SPECS = (
    BillSensorSpec(
        "rachunek_z_tarcza", "Rachunek z Tarczą", "mdi:receipt-text-check",
        lambda b, d: b.total, lambda b, d: _breakdown(b), statistics=True,
    ),
    BillSensorSpec(
        "rabat_tarcza", "Rabat Tarcza", "mdi:shield-check",
        lambda b, d: b.shield.discount, lambda b, d: _shield_attrs(b),
    ),
    BillSensorSpec(
        "srednia_cena_tarczy", "Średnia cena do Tarczy", "mdi:shield-half-full",
        lambda b, d: b.shield.average, lambda b, d: _shield_attrs(b), money=False,
    ),
    BillSensorSpec(
        "srednia_cena_kwh", "Średnia cena 1 kWh ze wszystkim", "mdi:cash-multiple",
        lambda b, d: b.average_all_in, lambda b, d: _average_attrs(b), money=False,
    ),
    BillSensorSpec(
        "do_zaplaty", "Do zapłaty po depozycie", "mdi:cash-check",
        lambda b, d: b.total - deposit_used(b.total, d),
        lambda b, d: {
            "depozyt_na_poczatku": round(d, 2),
            "depozyt_wykorzystany": round(deposit_used(b.total, d), 2),
        },
    ),
    BillSensorSpec(
        "prognoza_rachunku", "Prognoza rachunku", "mdi:chart-line",
        lambda b, d: b.total * b.forecast_factor,
        lambda b, d: {
            "prognoza_po_depozycie": round(
                b.total * b.forecast_factor - deposit_used(b.total * b.forecast_factor, d), 2
            ),
            "prognoza_rabatu": round(b.shield.discount * b.forecast_factor, 2),
            "prognoza_kwh": round(b.kwh * b.forecast_factor, 1),
        },
    ),
    BillSensorSpec(
        "rachunek_poprzedni_miesiac", "Rachunek poprzedni miesiąc", "mdi:receipt-text-clock",
        lambda b, d: b.total,
        lambda b, d: _breakdown(b) | _shield_attrs(b) | {
            "srednia_cena_kwh": _round4(b.average_all_in),
            "srednia_cena": _round4(b.shield.average),
        },
        previous=True,
    ),
)


class PstrykBillSensor(CoordinatorEntity, SensorEntity):
    """Kwota rachunku za miesiąc."""

    def __init__(self, engine: BillEngine, entry: ConfigEntry, spec: BillSensorSpec) -> None:
        super().__init__(engine.coordinator)
        self._engine = engine
        self._spec = spec
        self._attr_unique_id = spec.key
        self._attr_name = f"{DEFAULT_NAME} {spec.name}"
        self.entity_id = f"sensor.{DOMAIN}_{spec.key}"
        self._attr_icon = spec.icon
        self._attr_device_info = device_info(entry)
        if spec.money:
            self._attr_native_unit_of_measurement = "PLN"
            self._attr_device_class = SensorDeviceClass.MONETARY
            self._attr_suggested_display_precision = 2
            if spec.statistics:
                self._attr_state_class = SensorStateClass.TOTAL
        else:
            self._attr_native_unit_of_measurement = "PLN/kWh"
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_suggested_display_precision = 3
        self._refresh()

    def _refresh(self) -> None:
        now = dt_util.now()
        period = (now.year, now.month)
        if self._spec.previous:
            period = previous_month(*period)
        bill = self._engine.bill(*period)
        if bill is None:
            self._attr_native_value = None
            self._attr_extra_state_attributes = {}
            return
        if self._spec.statistics:
            self._attr_last_reset = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        value = self._spec.value(bill, self._engine.deposit)
        digits = 2 if self._spec.money else 4
        self._attr_native_value = None if value is None else round(value, digits)
        self._attr_extra_state_attributes = self._spec.attrs(bill, self._engine.deposit)

    @callback
    def _handle_coordinator_update(self) -> None:
        self._refresh()
        super()._handle_coordinator_update()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._engine.async_add_listener(self._handle_coordinator_update))


class PstrykShieldPriceSensor(CoordinatorEntity, SensorEntity):
    """Koszt kolejnej kWh teraz, z uwzględnieniem Tarczy."""

    _attr_icon = "mdi:shield-sun"
    _attr_native_unit_of_measurement = "PLN/kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 3

    def __init__(self, engine: BillEngine, entry: ConfigEntry) -> None:
        super().__init__(engine.coordinator)
        self._engine = engine
        self._attr_unique_id = "cena_teraz_z_tarcza"
        self._attr_name = f"{DEFAULT_NAME} Cena teraz z Tarczą"
        self.entity_id = f"sensor.{DOMAIN}_cena_teraz_z_tarcza"
        self._attr_device_info = device_info(entry)

    @property
    def native_value(self) -> Optional[float]:
        frame = self._engine.price_frame(dt_util.utcnow())
        if not frame or frame.get("price_gross") is None:
            return None
        gross = float(frame["price_gross"])
        now = dt_util.now()
        bill = self._engine.bill(now.year, now.month)
        if bill is None or not bill.shield.active or frame.get("price_net") is None:
            return round(gross, 4)
        service = frame.get("service_price")
        price = price_with_shield(
            now.year,
            gross,
            float(frame["price_net"]),
            DEFAULT_SERVICE_PRICE if service is None else float(service),
        )
        return round(gross if price is None else price, 4)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._engine.async_add_listener(self.async_write_ha_state))


def create_bill_sensors(hass: HomeAssistant, entry: ConfigEntry) -> list[SensorEntity]:
    engine: BillEngine = hass.data[DOMAIN][entry.entry_id]["bill_engine"]
    return [
        *(PstrykBillSensor(engine, entry, spec) for spec in SPECS),
        PstrykShieldPriceSensor(engine, entry),
    ]
