"""Webhook tests for the E-Redes Smart Metering Plus integration."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import logging
from unittest.mock import Mock

import pytest

from custom_components.e_redes_smart_metering_plus.availability import METER_TIMEOUT
from custom_components.e_redes_smart_metering_plus.const import (
    CONF_CPES,
    CONF_WEBHOOK_AUTH_ENABLED,
    CONF_WEBHOOK_AUTH_TOKEN,
    DOMAIN,
    SENSOR_MAPPING,
    WEBHOOK_ID,
)
from custom_components.e_redes_smart_metering_plus.webhook import handle_webhook
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_call_at

from tests.ha_helpers import async_fire_time_changed

pytestmark = pytest.mark.asyncio


class DummyRequest:
    """A minimal request object exposing only an async json() method."""

    def __init__(self, payload, headers=None):
        """Initialize with a JSON payload."""
        self._payload = payload
        self.headers = headers or {}

    async def json(self):
        """Return the JSON payload."""
        return self._payload


async def test_meter_availability_times_out_and_recovers_independently(
    hass: HomeAssistant, config_entry, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    """Only accepted in-order data refreshes a meter's deadline."""
    first_cpe, second_cpe = config_entry.data[CONF_CPES][:2]
    registry = er.async_get(hass)
    problem_entity_id = registry.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{DOMAIN}_{first_cpe}_contracted_power_exceeded",
        config_entry=config_entry,
    ).entity_id
    timer_cancellations = [Mock() for _ in range(5)]
    schedule = Mock(side_effect=timer_cancellations)
    monkeypatch.setattr(
        "custom_components.e_redes_smart_metering_plus.availability.async_call_at",
        schedule,
    )
    caplog.set_level(logging.INFO)
    payload = {
        "cpe": first_cpe,
        "instantaneousActivePowerImport": 2300,
        "voltageL1": 230,
        "clock": "2026-09-04T10:00:00",
    }

    before_update = hass.loop.time()
    response = await handle_webhook(
        hass, WEBHOOK_ID, DummyRequest(payload), config_entry
    )
    assert response.status == 200
    first_expiry, first_deadline = schedule.call_args.args[1:]
    assert (
        before_update + METER_TIMEOUT
        <= first_deadline
        <= hass.loop.time() + METER_TIMEOUT
    )
    response = await handle_webhook(
        hass, WEBHOOK_ID, DummyRequest({**payload, "cpe": second_cpe}), config_entry
    )
    assert response.status == 200
    await hass.async_block_till_done()

    power_key = SENSOR_MAPPING["instantaneousActivePowerImport"].key
    first_power_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}_{first_cpe}_{power_key}"
    )
    second_power_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}_{second_cpe}_{power_key}"
    )
    usage_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}_{first_cpe}_contracted_power_usage"
    )
    voltage_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}_{first_cpe}_voltage_l1"
    )
    select_entity = config_entry.runtime_data.select_entities[first_cpe]
    await select_entity.async_select_option("4.60 kVA")
    await hass.async_block_till_done()
    assert float(hass.states.get(first_power_id).state) == 2300
    assert float(hass.states.get(usage_id).state) == 50
    assert hass.states.get(problem_entity_id).state == "off"

    first_expiry(datetime.now(UTC))
    await hass.async_block_till_done()
    assert hass.states.get(first_power_id).state == "unavailable"
    assert hass.states.get(usage_id).state == "unavailable"
    assert hass.states.get(problem_entity_id).state == "unavailable"
    assert hass.states.get(select_entity.entity_id).state == "4.60 kVA"
    assert float(hass.states.get(second_power_id).state) == 2300

    response = await handle_webhook(
        hass,
        WEBHOOK_ID,
        DummyRequest({**payload, "clock": "2026-09-04T09:59:59"}),
        config_entry,
    )
    assert response.status == 200
    response = await handle_webhook(
        hass, WEBHOOK_ID, DummyRequest({"cpe": first_cpe}), config_entry
    )
    assert response.status == 422
    assert schedule.call_count == 2
    assert hass.states.get(first_power_id).state == "unavailable"

    updated = {
        **payload,
        "instantaneousActivePowerImport": 1150,
        "clock": "2026-09-04T10:01:00",
    }
    partial = {field: value for field, value in updated.items() if field != "voltageL1"}
    response = await handle_webhook(
        hass, WEBHOOK_ID, DummyRequest(partial), config_entry
    )
    assert response.status == 200
    await hass.async_block_till_done()
    assert float(hass.states.get(first_power_id).state) == 1150
    assert hass.states.get(voltage_id).state == "unknown"
    assert hass.states.get(usage_id).state == "unknown"
    assert hass.states.get(problem_entity_id).state == "unknown"

    for batch in (updated, updated):
        response = await handle_webhook(
            hass, WEBHOOK_ID, DummyRequest(batch), config_entry
        )
        assert response.status == 200
    await hass.async_block_till_done()
    assert float(hass.states.get(first_power_id).state) == 1150
    assert float(hass.states.get(usage_id).state) == 25
    assert hass.states.get(problem_entity_id).state == "off"
    timer_cancellations[1].assert_not_called()
    timer_cancellations[2].assert_called_once()
    assert (
        caplog.messages.count(
            f"No E-REDES meter updates received for {METER_TIMEOUT} seconds"
        )
        == 1
    )
    assert caplog.messages.count("E-REDES meter updates resumed") == 1


@pytest.mark.parametrize("manual_reload", [True, False])
async def test_meter_receipt_deadline_survives_reload(
    hass: HomeAssistant,
    config_entry,
    monkeypatch: pytest.MonkeyPatch,
    manual_reload: bool,
) -> None:
    """Reloading cancels and re-arms the timer at the original deadline."""
    cpe = config_entry.data[CONF_CPES][0]
    schedule = Mock(wraps=async_call_at)
    monkeypatch.setattr(
        "custom_components.e_redes_smart_metering_plus.availability.async_call_at",
        schedule,
    )
    response = await handle_webhook(
        hass,
        WEBHOOK_ID,
        DummyRequest(
            {"cpe": cpe, "activeEnergyImport": 1000, "clock": "2026-09-04T10:00:00"}
        ),
        config_entry,
    )
    assert response.status == 200
    original_deadline = schedule.call_args.args[2]
    assert config_entry.runtime_data.meter_availability.is_available(cpe)

    await hass.async_block_till_done()
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}_{cpe}_active_energy_import"
    )
    assert entity_id is not None
    if manual_reload:
        assert await hass.config_entries.async_reload(config_entry.entry_id)
    else:
        hass.config_entries.async_update_entry(
            config_entry, data={**config_entry.data, "test": True}
        )
    await hass.async_block_till_done()

    assert float(hass.states.get(entity_id).state) == 1000
    response = await handle_webhook(
        hass,
        WEBHOOK_ID,
        DummyRequest(
            {"cpe": cpe, "activeEnergyImport": 900, "clock": "2026-09-04T09:59:59"}
        ),
        config_entry,
    )
    assert response.status == 200
    await hass.async_block_till_done()
    assert float(hass.states.get(entity_id).state) == 1000
    assert schedule.call_count == 2
    assert schedule.call_args.args[2] == original_deadline
    assert config_entry.runtime_data.meter_availability.is_available(cpe)

    async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert config_entry.runtime_data.meter_availability.is_available(cpe)

    async_fire_time_changed(
        hass, datetime.now(UTC) + timedelta(seconds=METER_TIMEOUT + 1)
    )
    await hass.async_block_till_done()
    assert not config_entry.runtime_data.meter_availability.is_available(cpe)


@pytest.mark.parametrize(
    "payload",
    [
        {
            "cpe": "1234567890",
            "instantaneousActivePowerImport": 1200,
            "clock": "2025-08-11T12:00:00",
        },
        {
            "cpe": "ABCDEF",
            "activeEnergyImport": 5250,
        },
        {
            "cpe": "TEST123",
            "activeEnergyExport": 3140,
        },
    ],
)
async def test_webhook_creates_and_updates_sensors(
    hass: HomeAssistant, config_entry, payload: dict
) -> None:
    """Posting webhook data should create entities and update their state."""

    resp = await handle_webhook(hass, WEBHOOK_ID, DummyRequest(payload), config_entry)
    assert resp.status == 200
    assert resp.text == "OK"

    await hass.async_block_till_done()

    # Validate that the corresponding entity exists and has expected state
    entity_registry = er.async_get(hass)

    # Determine which field maps to a sensor key
    first_field = next(k for k in payload if k != "cpe" and k in SENSOR_MAPPING)
    sensor_key = SENSOR_MAPPING[first_field].key

    unique_id = f"{DOMAIN}_{payload['cpe']}_{sensor_key}"
    entity_entry = entity_registry.async_get_entity_id("sensor", DOMAIN, unique_id)
    assert entity_entry is not None, "Sensor entity should be created in registry"

    state = hass.states.get(entity_entry)
    assert state is not None
    assert state.state not in (None, "unknown", "unavailable")

    # Numeric conversion in HA stores as string state; compare as float
    expected = payload[first_field]
    assert pytest.approx(float(state.state)) == float(expected)

    # Attributes
    assert state.attributes.get("cpe") == payload["cpe"]


async def test_webhook_missing_cpe_returns_400(
    hass: HomeAssistant, config_entry
) -> None:
    """Webhook should respond 400 when 'cpe' is missing."""

    resp = await handle_webhook(
        hass,
        WEBHOOK_ID,
        DummyRequest({"instantaneousActivePowerImport": 100}),
        config_entry,
    )
    assert resp.status == 400
    assert resp.text == "Missing 'cpe' field"


async def test_webhook_authentication_rejects_missing_or_wrong_header(
    hass: HomeAssistant, config_entry
) -> None:
    """Enabled authentication rejects requests without the configured token."""
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            CONF_WEBHOOK_AUTH_ENABLED: True,
            CONF_WEBHOOK_AUTH_TOKEN: "expected-token",
        },
    )

    payload = {"cpe": "ABCDEF", "activeEnergyImport": 1000}
    missing = await handle_webhook(
        hass, WEBHOOK_ID, DummyRequest(payload), config_entry
    )
    wrong = await handle_webhook(
        hass,
        WEBHOOK_ID,
        DummyRequest(payload, {"Authorization": "wrong-token"}),
        config_entry,
    )

    assert missing.status == 401
    assert wrong.status == 401
    assert missing.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "authorization",
    ["expected-token", "Bearer expected-token", "bearer expected-token"],
)
async def test_webhook_authentication_accepts_raw_or_bearer_token(
    hass: HomeAssistant, config_entry, authorization: str
) -> None:
    """The configured token supports the likely E-REDES header formats."""
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            CONF_WEBHOOK_AUTH_ENABLED: True,
            CONF_WEBHOOK_AUTH_TOKEN: "expected-token",
        },
    )

    response = await handle_webhook(
        hass,
        WEBHOOK_ID,
        DummyRequest(
            {"cpe": "ABCDEF", "activeEnergyImport": 1000},
            {"Authorization": authorization},
        ),
        config_entry,
    )

    assert response.status == 200


async def test_webhook_authentication_rejects_non_ascii_token_safely(
    hass: HomeAssistant, config_entry
) -> None:
    """A legacy non-ASCII token fails closed instead of returning HTTP 500."""
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            CONF_WEBHOOK_AUTH_ENABLED: True,
            CONF_WEBHOOK_AUTH_TOKEN: "inválido",
        },
    )

    response = await handle_webhook(
        hass,
        WEBHOOK_ID,
        DummyRequest(
            {"cpe": "ABCDEF", "activeEnergyImport": 1000},
            {"Authorization": "inválido"},
        ),
        config_entry,
    )

    assert response.status == 401


async def test_webhook_invalid_json_returns_400(
    hass: HomeAssistant, config_entry
) -> None:
    """Webhook should respond 400 on invalid JSON body."""

    class BadRequest:
        """A request object that raises JSON decode error."""

        async def json(self):
            """Raise JSON decode error."""
            raise json.JSONDecodeError("bad", "{}", 0)

    resp = await handle_webhook(hass, WEBHOOK_ID, BadRequest(), config_entry)
    assert resp.status == 400
    assert resp.text == "Invalid JSON"


async def test_webhook_ignores_unknown_fields(
    hass: HomeAssistant, config_entry
) -> None:
    """Unknown fields in payload should be ignored and not create entities."""

    payload = {"cpe": "XYZ", "foo": 1, "bar": 2}

    resp = await handle_webhook(hass, WEBHOOK_ID, DummyRequest(payload), config_entry)
    assert resp.status == 422

    # Ensure no entities were created for unknown fields
    entity_registry = er.async_get(hass)
    for key in ("foo", "bar"):
        unique_id = f"{DOMAIN}_{payload['cpe']}_{key}"
        ent_id = entity_registry.async_get_entity_id("sensor", DOMAIN, unique_id)
        assert ent_id is None


async def test_webhook_rejects_unconfigured_cpe(
    hass: HomeAssistant, config_entry
) -> None:
    """A valid payload cannot create devices for an unconfigured CPE."""
    response = await handle_webhook(
        hass,
        WEBHOOK_ID,
        DummyRequest({"cpe": "NOT_ALLOWED", "instantaneousActivePowerImport": 100}),
        config_entry,
    )

    assert response.status == 403


async def test_payload_changes_keep_supported_values(
    hass: HomeAssistant,
    config_entry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Schema changes warn but valid values in partial payloads are retained."""
    first = {
        "cpe": "ABCDEF",
        "LocalTimestamp": "2026-08-31 10:00:00",
        "activeEnergyImport": 1000,
        "futureField": "future",
    }
    second = {
        "cpe": "ABCDEF",
        "LocalTimestamp": "2026-08-31 10:00:05",
        "activeEnergyImport": 1001,
        "voltageL1": "invalid",
    }

    with caplog.at_level(logging.DEBUG):
        assert (
            await handle_webhook(hass, WEBHOOK_ID, DummyRequest(first), config_entry)
        ).status == 200
        assert (
            await handle_webhook(hass, WEBHOOK_ID, DummyRequest(second), config_entry)
        ).status == 200
    await hass.async_block_till_done()

    assert "First webhook payload after startup for CPE ABCDEF" in caplog.text
    assert "contains unsupported fields: futureField" in caplog.text
    assert "Webhook payload fields changed for CPE ABCDEF" in caplog.text
    assert "Ignored invalid value for payload field voltageL1" in caplog.text

    entity_registry = er.async_get(hass)
    entity_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}_ABCDEF_active_energy_import"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert float(state.state) == 1001


async def test_current_three_phase_payload_fields(
    hass: HomeAssistant, config_entry
) -> None:
    """Current E-REDES three-phase fields create their available sensors."""
    payload = {
        "cpe": "TEST123",
        "LocalTimestamp": "2026-08-31 10:00:00",
        "voltageL2": 231.2,
        "instantaneousActivePowerImportL2": 420,
    }

    response = await handle_webhook(
        hass, WEBHOOK_ID, DummyRequest(payload), config_entry
    )
    assert response.status == 200
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    assert entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}_TEST123_voltage_l2"
    )
    assert entity_registry.async_get_entity_id(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_TEST123_instantaneous_active_power_import_l2",
    )


async def test_existing_device_gets_companion_entities(
    hass: HomeAssistant, config_entry
) -> None:
    """Existing devices receive configuration and problem entities on update."""
    cpe = "ABCDEF"
    dr.async_get(hass).async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, cpe)},
    )

    response = await handle_webhook(
        hass,
        WEBHOOK_ID,
        DummyRequest({"cpe": cpe, "activeEnergyImport": 1000}),
        config_entry,
    )
    assert response.status == 200
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    assert entity_registry.async_get_entity_id(
        "select", DOMAIN, f"{DOMAIN}_{cpe}_contracted_power"
    )
    for sensor_key in (
        "contracted_power_usage_warning",
        "contracted_power_usage_critical",
        "contracted_power_exceeded",
    ):
        assert entity_registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{DOMAIN}_{cpe}_{sensor_key}"
        )
