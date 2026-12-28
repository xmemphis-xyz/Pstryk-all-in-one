"""Silnik rachunku: łączy rozliczone godziny z API z lokalnym licznikiem na żywo.

API podaje koszty z opóźnieniem do ok. godziny. Lokalny licznik (np. BleBox od Pstryka)
uzupełnia ten ogon, a gdy API dogoni, jego dane zastępują szacunek.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, UnitOfEnergy
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_change
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .bill import EXCISE, ApiData, Bill, Hour, month_bill, parse_api
from .const import (
    CONF_LIVE_ENERGY,
    KEY_METER_DATA_COST,
    KEY_METER_DATA_USAGE,
    KEY_PRICING_DATA_PURCHASE_TODAY,
    KEY_PRICING_DATA_PURCHASE_TOMORROW,
)

_LOGGER = logging.getLogger(__name__)

DEFAULT_SERVICE_PRICE = 0.08
# Większy skok między odczytami to nie zużycie (np. licznik wrócił po długiej przerwie).
MAX_GAP = timedelta(minutes=30)
KEEP_LIVE = timedelta(days=2)


class BillEngine:
    """Liczy rachunek i zbiera kWh z lokalnego licznika."""

    def __init__(self, hass: HomeAssistant, coordinator: DataUpdateCoordinator, entry: ConfigEntry) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.deposit = 0.0
        self._entry = entry
        self._live: dict[datetime, Hour] = {}
        self._last: dict[str, tuple[float, datetime]] = {}
        self._listeners: set[CALLBACK_TYPE] = set()
        self._api: Optional[ApiData] = None
        self._api_source: Any = None

    @callback
    def async_start(self) -> None:
        entities = self._entry.options.get(CONF_LIVE_ENERGY) or []
        if entities:
            for entity_id in entities:
                self._read(entity_id, self.hass.states.get(entity_id))
            self._entry.async_on_unload(
                async_track_state_change_event(self.hass, entities, self._state_changed)
            )
        # Encje odświeżamy raz na minutę, żeby nie zasypywać bazy zapisami.
        self._entry.async_on_unload(async_track_time_change(self.hass, self._tick, second=1))

    @callback
    def async_add_listener(self, update: CALLBACK_TYPE) -> Callable[[], None]:
        self._listeners.add(update)
        return lambda: self._listeners.discard(update)

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    @callback
    def set_deposit(self, value: float) -> None:
        self.deposit = value
        self._notify()

    @callback
    def _tick(self, now: datetime) -> None:
        limit = dt_util.utcnow() - KEEP_LIVE
        self._live = {start: hour for start, hour in self._live.items() if start >= limit}
        # Bez licznika na żywo między odczytami API zmienia się tylko cena, o pełnej godzinie.
        if self._live or now.minute == 0:
            self._notify()

    @callback
    def _state_changed(self, event: Event) -> None:
        self._read(event.data["entity_id"], event.data["new_state"])

    @callback
    def _read(self, entity_id: str, state: Optional[State]) -> None:
        if state is None:
            return
        try:
            value = EnergyConverter.convert(
                float(state.state),
                state.attributes.get(ATTR_UNIT_OF_MEASUREMENT),
                UnitOfEnergy.KILO_WATT_HOUR,
            )
        except Exception:  # noqa: BLE001 - unknown, unavailable albo inna jednostka
            return
        now = dt_util.utcnow()
        previous = self._last.get(entity_id)
        self._last[entity_id] = (value, now)
        if previous is None or value <= previous[0] or now - previous[1] > MAX_GAP:
            return
        self._add(value - previous[0], now)

    @callback
    def _add(self, kwh: float, now: datetime) -> None:
        frame = self.price_frame(now)
        if not frame or frame.get("price_gross") is None or frame.get("price_net") is None:
            return
        service = frame.get("service_price")
        hour = self._live.setdefault(now.replace(minute=0, second=0, microsecond=0), Hour())
        hour.kwh += kwh
        hour.energy += kwh * float(frame["price_net"])
        hour.service += kwh * (DEFAULT_SERVICE_PRICE if service is None else float(service))
        hour.excise += kwh * EXCISE
        hour.total += kwh * float(frame["price_gross"])

    def price_frame(self, moment: datetime) -> Optional[dict[str, Any]]:
        """Ramka ceny zakupu dla chwili. Po północy ceny „na dziś” mogą jeszcze leżeć w „jutro”."""
        data = self.coordinator.data or {}
        for key in (KEY_PRICING_DATA_PURCHASE_TODAY, KEY_PRICING_DATA_PURCHASE_TOMORROW):
            for frame in (data.get(key) or {}).get("frames") or []:
                start = dt_util.parse_datetime(frame.get("start") or "")
                end = dt_util.parse_datetime(frame.get("end") or "")
                if start and end and start <= moment < end:
                    return frame
        return None

    def bill(self, year: int, month: int) -> Optional[Bill]:
        data = self.coordinator.data or {}
        cost = data.get(KEY_METER_DATA_COST)
        now = dt_util.utcnow()
        if self._api is None or cost is not self._api_source:
            self._api_source = cost
            self._api = parse_api(
                (data.get(KEY_METER_DATA_USAGE) or {}).get("frames") or [],
                (cost or {}).get("frames") or [],
                self.coordinator._meter_data_fetched_at or now,
            )
        return month_bill(self._api, self._live, year, month, dt_util.get_default_time_zone(), now)
