"""Saldo depozytu prosumenckiego dostępne na rachunek za bieżący miesiąc."""
from __future__ import annotations

from typing import Any, Optional

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .bill import previous_month, roll_deposit
from .bill_engine import BillEngine
from .bill_sensor import device_info
from .const import DEFAULT_NAME, DOMAIN

ATTR_MONTH = "miesiac"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([PstrykDepositNumber(hass.data[DOMAIN][entry.entry_id]["bill_engine"], entry)])


class PstrykDepositNumber(CoordinatorEntity, RestoreNumber):
    """Saldo na początku bieżącego miesiąca.

    API nie podaje salda, więc start to wartość sprzedaży z poprzedniego miesiąca,
    a użytkownik może wpisać kwotę z aplikacji Pstryk. Na przełomie miesiąca saldo
    przelicza się samo: minus rachunek, plus sprzedaż.
    """

    _attr_icon = "mdi:piggy-bank-outline"
    _attr_native_unit_of_measurement = "PLN"
    _attr_native_min_value = 0
    _attr_native_max_value = 100000
    _attr_native_step = 0.01
    _attr_mode = NumberMode.BOX
    _attr_should_poll = False

    def __init__(self, engine: BillEngine, entry: ConfigEntry) -> None:
        super().__init__(engine.coordinator)
        self._engine = engine
        self._month: Optional[tuple[int, int]] = None
        self._attr_unique_id = "saldo_depozytu"
        self._attr_name = f"{DEFAULT_NAME} Saldo depozytu"
        self.entity_id = f"number.{DOMAIN}_saldo_depozytu"
        self._attr_device_info = device_info(entry)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {ATTR_MONTH: f"{self._month[0]}-{self._month[1]:02d}" if self._month else None}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        data = await self.async_get_last_number_data()
        state = await self.async_get_last_state()
        if data and data.native_value is not None and state and state.attributes.get(ATTR_MONTH):
            year, month = str(state.attributes[ATTR_MONTH]).split("-")
            self._attr_native_value = data.native_value
            self._month = (int(year), int(month))
        self._roll()
        self._publish()

    @callback
    def _roll(self) -> None:
        now = dt_util.now()
        current = (now.year, now.month)
        if self._month == current:
            return
        last = previous_month(*current)
        bill = self._engine.bill(*last)
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if bill is None or (bill.data_until < month_start and now.day < 3):
            return  # brak danych albo ostatnie godziny miesiąca jeszcze nierozliczone
        if self._month == last and self._attr_native_value is not None:
            balance = roll_deposit(self._attr_native_value, bill)
        else:
            balance = bill.sold_value
        self._attr_native_value = round(balance, 2)
        self._month = current

    @callback
    def _publish(self) -> None:
        self._engine.set_deposit(self._attr_native_value or 0.0)

    @callback
    def _handle_coordinator_update(self) -> None:
        self._roll()
        self._publish()
        super()._handle_coordinator_update()

    async def async_set_native_value(self, value: float) -> None:
        now = dt_util.now()
        self._attr_native_value = value
        self._month = (now.year, now.month)
        self._publish()
        self.async_write_ha_state()
