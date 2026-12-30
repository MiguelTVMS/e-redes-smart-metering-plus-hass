"""Verify that Home Assistant can download privacy-preserving diagnostics."""

import json

from custom_components.e_redes_smart_metering_plus.availability import METER_TIMEOUT
from custom_components.e_redes_smart_metering_plus.const import (
    CONF_CPES,
    CONF_WEBHOOK_AUTH_ENABLED,
    CONF_WEBHOOK_AUTH_TOKEN,
    DOMAIN,
    WEBHOOK_ID,
)
from custom_components.e_redes_smart_metering_plus.diagnostics import (
    async_get_config_entry_diagnostics,
)
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from tests.ha_helpers import MockConfigEntry


async def test_download_diagnostics_contains_only_delivery_metadata(
    hass: HomeAssistant, hass_client, config_entry
) -> None:
    """Keep identifiers, URLs, credentials, timestamps, and values out of the report."""
    assert await async_setup_component(hass, "diagnostics", {})
    client = await hass_client()
    cpe = config_entry.data[CONF_CPES][0]
    token = "diagnostics-test-token"
    url = "https://example.invalid/private-diagnostics-url"
    timestamp = "2026-09-04T10:00:00"
    reading = 987654.321
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            CONF_WEBHOOK_AUTH_ENABLED: True,
            CONF_WEBHOOK_AUTH_TOKEN: token,
            "private_url": url,
        },
    )
    await hass.async_block_till_done()
    config_entry.runtime_data.webhook_url = url
    response = await client.post(
        f"/api/webhook/{WEBHOOK_ID}",
        json={"cpe": cpe, "clock": timestamp, "activeEnergyImport": reading},
        headers={"Authorization": token},
    )
    assert response.status == 200
    response = await client.get(
        f"/api/diagnostics/config_entry/{config_entry.entry_id}"
    )
    assert response.status == 200
    diagnostics = await response.json()
    assert diagnostics["data"] == {
        "entry_loaded": True,
        "authorization_header_required": True,
        "configured_meter_count": len(config_entry.data[CONF_CPES]),
        "receiving_meter_count": 1,
        "measurement_timeout_seconds": METER_TIMEOUT,
        "latest_measurement_fields": ["active_energy_import"],
    }
    serialized = json.dumps(diagnostics)
    for private_value in (cpe, token, url, timestamp, str(reading)):
        assert private_value not in serialized


async def test_diagnostics_when_entry_is_unloaded(hass: HomeAssistant) -> None:
    """Report useful configuration counts before runtime data is available."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_CPES: ["TEST-METER"]})
    assert await async_get_config_entry_diagnostics(hass, entry) == {
        "entry_loaded": False,
        "authorization_header_required": False,
        "configured_meter_count": 1,
        "receiving_meter_count": 0,
        "measurement_timeout_seconds": METER_TIMEOUT,
        "latest_measurement_fields": [],
    }
