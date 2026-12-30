"""Track whether each meter is still delivering measurements."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import logging

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_at

from .const import DOMAIN

# Allow for delivery interruptions between E-REDES and Home Assistant.
METER_TIMEOUT = 5 * 60
_LOGGER = logging.getLogger(__name__)


def meter_availability_signal(cpe: str) -> str:
    """Return the signal for a change in a meter's availability."""
    return f"{DOMAIN}_{cpe}_availability"


class MeterAvailability:
    """Keep receipt deadlines and their timers scoped to the config entry."""

    def __init__(self) -> None:
        """Start with no measurements received."""
        self._deadlines: dict[str, float] = {}
        self._offline: set[str] = set()
        self._timers: dict[str, Callable[[], None]] = {}
        self._running = False

    def is_available(self, cpe: str) -> bool:
        """Return whether the meter is delivering measurements."""
        return cpe in self._deadlines

    @callback
    def async_start(self, hass: HomeAssistant, allowed_cpes: frozenset[str]) -> None:
        """Resume deadlines after a reload and discard meters no longer configured."""
        self._running = True
        self._offline.intersection_update(allowed_cpes)
        for cpe, deadline in tuple(self._deadlines.items()):
            if cpe in allowed_cpes:
                self._async_schedule(hass, cpe, deadline)
            else:
                self.async_forget(cpe)

    @callback
    def async_stop(self) -> None:
        """Cancel timers while preserving receipt deadlines for a reload."""
        self._running = False
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()

    @callback
    def async_forget(self, cpe: str) -> None:
        """Remove receipt tracking for a reset or removed meter."""
        if cancel := self._timers.pop(cpe, None):
            cancel()
        self._deadlines.pop(cpe, None)
        self._offline.discard(cpe)

    @callback
    def async_record_update(self, hass: HomeAssistant, cpe: str) -> None:
        """Refresh the receipt deadline for an accepted measurement batch."""
        if not self._running:
            return

        was_available = self.is_available(cpe)
        if cancel := self._timers.pop(cpe, None):
            cancel()
        deadline = hass.loop.time() + METER_TIMEOUT
        self._deadlines[cpe] = deadline
        self._async_schedule(hass, cpe, deadline)

        if cpe in self._offline:
            self._offline.remove(cpe)
            _LOGGER.info("E-REDES meter updates resumed")
        if not was_available:
            async_dispatcher_send(hass, meter_availability_signal(cpe))

    @callback
    def _async_schedule(self, hass: HomeAssistant, cpe: str, deadline: float) -> None:
        """Mark this meter unavailable when its receipt deadline passes."""

        @callback
        def expire(_now: datetime) -> None:
            self._timers.pop(cpe)
            self._deadlines.pop(cpe)
            self._offline.add(cpe)
            _LOGGER.info(
                "No E-REDES meter updates received for %s seconds", METER_TIMEOUT
            )
            async_dispatcher_send(hass, meter_availability_signal(cpe))

        self._timers[cpe] = async_call_at(hass, expire, deadline)
