"""Privacy-preserving diagnostics for E-REDES Smart Metering Plus."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .availability import METER_TIMEOUT
from .const import CONF_CPES, CONF_WEBHOOK_AUTH_ENABLED, SENSOR_DESCRIPTIONS_BY_KEY
from .models import ERedesConfigEntry, ERedesRuntimeData


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ERedesConfigEntry
) -> dict[str, Any]:
    """Export aggregate delivery information without identifiers or readings."""
    runtime: ERedesRuntimeData | None = getattr(entry, "runtime_data", None)
    configured_cpes = set(entry.data.get(CONF_CPES, ()))
    receiving_cpes = (
        {cpe for cpe in configured_cpes if runtime.meter_availability.is_available(cpe)}
        if runtime is not None
        else set()
    )
    latest_measurement_fields = (
        {
            field
            for cpe in configured_cpes
            for field in runtime.latest_measurements.get(cpe, {})
            if field in SENSOR_DESCRIPTIONS_BY_KEY
        }
        if runtime is not None
        else set()
    )

    return {
        "entry_loaded": runtime is not None,
        "authorization_header_required": bool(
            entry.data.get(CONF_WEBHOOK_AUTH_ENABLED, False)
        ),
        "configured_meter_count": len(configured_cpes),
        "receiving_meter_count": len(receiving_cpes),
        "measurement_timeout_seconds": METER_TIMEOUT,
        "latest_measurement_fields": sorted(latest_measurement_fields),
    }
