"""Tier 2 reproductions for the 0.1.5 code review (findings R-01 to R-10).

Every test here was written *before* the corresponding fix and failed against
0.1.4, except where a docstring says it is a regression guard. That ordering
is the point: the 0.1.4 suite encoded our own assumptions about Netatmo and
Home Assistant, and passed while the code was wrong. These tests encode the
platforms' actual behaviour instead:

* Netatmo's own "webhook activated" message, which has no ``event_type``.
* Netatmo's camera-reconnect message, which has no ``event_type`` either.
* Home Assistant's ``webhook.async_register``, which raises
  ``ValueError("Handler is already defined!")`` on a duplicate id.
* Home Assistant Cloud's connect / disconnect sequence.

Requests go through Home Assistant's real HTTP stack (``/api/webhook/<id>``),
not through a direct call to the handler, so body parsing is exercised exactly
as an attacker would exercise it.

See docs/AUDIT_0.1.5.md for the review these findings come from.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pyatmo
import pytest
from homeassistant.components import cloud
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pyatmo.exceptions import ApiTooManyRequestError
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.netatmo_hardened import diagnostics
from custom_components.netatmo_hardened.const import (
    CONF_ENABLE_WEBHOOK,
    DOMAIN,
    ISSUE_WEBHOOK_REJECTED,
    NETATMO_EVENT,
)
from custom_components.netatmo_hardened.coordinator import ACCOUNT

HOME_ID = "91763b24c43d3e344f424e8b"
WEBHOOK_ID = "test-webhook-id"
WEBHOOK_PATH = f"/api/webhook/{WEBHOOK_ID}"

# Netatmo's activation notice, as Home Assistant's own Netatmo tests and
# operators' debug logs show it: no event_type, and it carries the account
# e-mail address.
ACTIVATION = {
    "user_id": "91763b24c43d3e344f424e8d",
    "user": {"id": "91763b24c43d3e344f424e8d", "email": "owner@example.com"},
    "push_type": "webhook_activation",
}


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await async_setup_component(hass, "application_credentials", {})
    entry.add_to_hass(hass)
    with patch(
        "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session"
    ) as session:
        session.return_value.async_ensure_token_valid = AsyncMock()
        session.return_value.token = entry.data["token"]
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


@pytest.fixture
async def push_entry(
    hass: HomeAssistant, mock_config_entry, mock_auth, mock_account
) -> MockConfigEntry:
    """A loaded entry with push enabled and the webhook registered locally."""
    with patch(
        "homeassistant.components.cloud.async_active_subscription",
        return_value=False,
    ):
        await _setup(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_auth.async_addwebhook.called
    return mock_config_entry


async def _post(hass_client_no_auth, body: Any) -> int:
    client = await hass_client_no_auth()
    data = body if isinstance(body, (str, bytes)) else json.dumps(body)
    response = await client.post(
        WEBHOOK_PATH, data=data, headers={"Content-Type": "application/json"}
    )
    return response.status


def _camera_event(event_type: str, **extra: Any) -> dict[str, Any]:
    return {
        "event_type": event_type,
        "push_type": f"NACamera-{event_type}",
        "home_id": HOME_ID,
        "device_id": "12:34:56:00:f1:62",
        "camera_id": "12:34:56:00:f1:62",
        **extra,
    }


# ---------------------------------------------------------------------------
# R-01 - Netatmo's own control messages carry no event_type
# ---------------------------------------------------------------------------


async def test_activation_message_marks_the_webhook_active(
    hass: HomeAssistant, push_entry, hass_client_no_auth
) -> None:
    """The genuine activation notice must reach the coordinator.

    0.1.4 dropped every payload without an ``event_type`` (C-8), which
    includes this one, so the webhook was never marked active and the camera
    floodlight - whose availability depends on that flag - stayed unavailable.
    """
    assert push_entry.runtime_data.webhook is False
    assert await _post(hass_client_no_auth, ACTIVATION) == 200
    await hass.async_block_till_done()
    assert push_entry.runtime_data.webhook is True


async def test_activation_message_is_not_republished_with_the_account_email(
    hass: HomeAssistant, push_entry, hass_client_no_auth
) -> None:
    """A control message is consumed, not broadcast.

    Upstream fired it onto the event bus as type ``"None"`` - including the
    account e-mail address, which the recorder then stored. Regression guard:
    0.1.4 also fired nothing, for the wrong reason.
    """
    events = async_capture_events(hass, NETATMO_EVENT)
    await _post(hass_client_no_auth, ACTIVATION)
    await hass.async_block_till_done()
    assert "owner@example.com" not in json.dumps([e.data for e in events])


async def test_camera_reconnect_message_forces_a_topology_refresh(
    hass: HomeAssistant, push_entry, hass_client_no_auth
) -> None:
    """``{"push_type": "NACamera-connection"}`` must still refresh the account."""
    with patch.object(push_entry.runtime_data, "async_force_update") as force:
        await _post(hass_client_no_auth, {"push_type": "NACamera-connection"})
        await hass.async_block_till_done()
    force.assert_called_once_with(ACCOUNT)


async def test_remote_deactivation_is_not_accepted(
    hass: HomeAssistant, push_entry, hass_client_no_auth
) -> None:
    """Deactivation is a local signal; a remote sender must not be able to send it."""
    await _post(hass_client_no_auth, ACTIVATION)
    await _post(hass_client_no_auth, {"push_type": "webhook_deactivation"})
    await hass.async_block_till_done()
    assert push_entry.runtime_data.webhook is True


# ---------------------------------------------------------------------------
# R-02 - event types are validated, not merely present
# ---------------------------------------------------------------------------


async def test_forged_none_event_type_cannot_reach_the_coordinator(
    hass: HomeAssistant, push_entry, hass_client_no_auth
) -> None:
    """``event_type: "None"`` is the coordinator's private signal name.

    0.1.4 accepted it as an ordinary event type, so the dispatcher routed it
    straight to the coordinator's activation handler.
    """
    await _post(
        hass_client_no_auth,
        {"event_type": "None", "push_type": "webhook_activation"},
    )
    await hass.async_block_till_done()
    assert push_entry.runtime_data.webhook is False


@pytest.mark.parametrize(
    "event_type",
    ["None", "Evil Type", "movement\nforged", "a" * 65, "signal-x", "MOVEMENT"],
)
async def test_malformed_event_types_are_not_published(
    hass: HomeAssistant, push_entry, hass_client_no_auth, event_type: str
) -> None:
    """Only snake_case names of bounded length are Netatmo event types."""
    events = async_capture_events(hass, NETATMO_EVENT)
    await _post(
        hass_client_no_auth, _camera_event("movement") | {"event_type": event_type}
    )
    await hass.async_block_till_done()
    assert not [e for e in events if e.data.get("type") == event_type]


@pytest.mark.parametrize(
    "event_type", ["smoke", "sound_test", "co_detected", "movement"]
)
async def test_real_event_types_still_reach_the_bus(
    hass: HomeAssistant, push_entry, hass_client_no_auth, event_type: str
) -> None:
    """Regression guard: validation must not become an exhaustive allowlist.

    The smoke and CO detectors send event types this integration has no
    constant for. Operators automate on them, so dropping them would silently
    disable safety alarms.
    """
    events = async_capture_events(hass, NETATMO_EVENT)
    await _post(hass_client_no_auth, _camera_event(event_type))
    await hass.async_block_till_done()
    assert [e for e in events if e.data.get("type") == event_type]


# ---------------------------------------------------------------------------
# R-03 - registration is idempotent; cloud reconnects do not leak
# ---------------------------------------------------------------------------


async def test_registering_an_already_registered_webhook_succeeds(
    hass: HomeAssistant, push_entry, mock_auth
) -> None:
    """Home Assistant refuses a duplicate webhook id; the code assumed it replaced it."""
    from custom_components.netatmo_hardened import webhook as netatmo_webhook

    calls = mock_auth.async_addwebhook.call_count
    await netatmo_webhook.async_register_webhook(hass, push_entry)
    assert mock_auth.async_addwebhook.call_count == calls + 1


async def test_cloud_reconnect_cycles_register_cleanly_and_do_not_leak(
    hass: HomeAssistant, mock_config_entry, mock_auth, mock_account, caplog
) -> None:
    """Disconnect, reconnect inside 30 s, then let the 30 s timer fire.

    0.1.4 registered on reconnect *and* again when the timer fired, which
    raised "Handler is already defined!", and every disconnect appended a
    cleanup handle to the entry that was never removed.
    """
    with (
        patch(
            "homeassistant.components.cloud.async_active_subscription",
            return_value=True,
        ),
        patch("homeassistant.components.cloud.async_is_connected", return_value=True),
        patch(
            "homeassistant.components.cloud.async_create_cloudhook",
            AsyncMock(return_value="https://hooks.example.invalid/abc"),
        ),
        patch(
            "homeassistant.components.cloud.async_listen_connection_change"
        ) as listen,
    ):
        await _setup(hass, mock_config_entry)
        manage_cloudhook = listen.call_args[0][1]

        handles_after_setup = len(mock_config_entry._on_unload)
        for _ in range(5):
            await manage_cloudhook(cloud.CloudConnectionState.CLOUD_DISCONNECTED)
            await manage_cloudhook(cloud.CloudConnectionState.CLOUD_CONNECTED)
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
            await hass.async_block_till_done()

    assert "Handler is already defined" not in caplog.text
    assert len(mock_config_entry._on_unload) == handles_after_setup


# ---------------------------------------------------------------------------
# R-04 - hostile bodies are dropped quietly and bounded
# ---------------------------------------------------------------------------


async def test_deeply_nested_body_is_dropped_without_a_traceback(
    hass: HomeAssistant, push_entry, hass_client_no_auth, caplog
) -> None:
    """Python's JSON parser raises RecursionError, not ValueError, past ~1000 levels."""
    body = '{"a":' * 100_000 + "1" + "}" * 100_000
    assert await _post(hass_client_no_auth, body) == 200
    await hass.async_block_till_done()
    assert "RecursionError" not in caplog.text
    assert "Error processing webhook" not in caplog.text


async def test_moderately_nested_payload_is_not_published(
    hass: HomeAssistant, push_entry, hass_client_no_auth
) -> None:
    """Depth the parser accepts can still break the recorder's encoder downstream."""
    nested: Any = 1
    for _ in range(300):
        nested = {"n": nested}
    events = async_capture_events(hass, NETATMO_EVENT)
    await _post(hass_client_no_auth, _camera_event("movement", extra=nested))
    await hass.async_block_till_done()
    assert not events


async def test_oversized_payload_is_not_published(
    hass: HomeAssistant, push_entry, hass_client_no_auth
) -> None:
    """Every published event is stored by the recorder; size must be bounded."""
    events = async_capture_events(hass, NETATMO_EVENT)
    await _post(hass_client_no_auth, _camera_event("movement", pad="x" * 200_000))
    await hass.async_block_till_done()
    assert not events


# ---------------------------------------------------------------------------
# R-05 - webhook credentials never reach logs or repair issues
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "leaked",
    [
        f"https://example.com/api/webhook/{WEBHOOK_ID}",
        "https://hooks.nabu.casa/gAAAAABsecretcloudhooktoken",
    ],
)
async def test_registration_errors_are_redacted(
    hass: HomeAssistant, mock_config_entry, mock_auth, mock_account, caplog, leaked
) -> None:
    secret = leaked.rsplit("/", 1)[1]
    error = pyatmo.ApiError(
        f"400 - invalid webhook url (WH006) when posting {leaked}", status=400
    )
    mock_auth.async_addwebhook = AsyncMock(side_effect=error)
    caplog.set_level(logging.DEBUG)

    with patch(
        "homeassistant.components.cloud.async_active_subscription",
        return_value=False,
    ):
        await _setup(hass, mock_config_entry)

    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_WEBHOOK_REJECTED}_{mock_config_entry.entry_id}"
    )
    assert issue is not None
    assert secret not in json.dumps(issue.translation_placeholders)
    assert secret not in caplog.text


# ---------------------------------------------------------------------------
# R-06 - the push opt-out cannot be bypassed by an action
# ---------------------------------------------------------------------------


async def test_register_action_respects_disabled_push(
    hass: HomeAssistant, push_disabled_config_entry, mock_auth, mock_account
) -> None:
    await _setup(hass, push_disabled_config_entry)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "register_webhook", {}, blocking=True)
    assert not mock_auth.async_addwebhook.called


# ---------------------------------------------------------------------------
# R-07 - a server-supplied backoff is bounded
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("retry_after", "lower", "upper"), [(0.001, 30, 3600), (10**9, 30, 3600)]
)
async def test_server_backoff_is_clamped(
    hass: HomeAssistant,
    mock_config_entry,
    mock_auth,
    mock_account,
    retry_after,
    lower,
    upper,
) -> None:
    # pyatmo raises ApiTooManyRequestError - the class that carries
    # ``retry_after`` - for a 429 with a Retry-After header.
    error = ApiTooManyRequestError("slow down", retry_after=retry_after, status=429)
    mock_auth.async_addwebhook = AsyncMock(side_effect=error)
    with (
        patch(
            "homeassistant.components.cloud.async_active_subscription",
            return_value=False,
        ),
        patch(
            "custom_components.netatmo_hardened.webhook.async_call_later"
        ) as call_later,
    ):
        await _setup(hass, mock_config_entry)
    delay = call_later.call_args[0][1]
    assert lower <= delay <= upper


# ---------------------------------------------------------------------------
# R-09 - diagnostics do not expose identifiers or location
# ---------------------------------------------------------------------------


async def test_diagnostics_pseudonymise_identifiers_and_hide_location(
    hass: HomeAssistant, push_entry, mock_account
) -> None:
    station = "70:ee:50:00:00:10"
    mock_account.raw_data = {
        "homes": [
            {
                "id": HOME_ID,
                "city": "Sometown",
                "country": "XX",
                "altitude": 432,
                "timezone": "Europe/Zurich",
                "place": {"city": "Sometown", "location": [8.1, 47.2]},
                "modules": [
                    {"id": station, "type": "NAMain"},
                    {"id": "02:00:00:00:00:11", "bridge": station},
                ],
                "rooms": [{"id": "1000000001", "module_ids": [station]}],
            }
        ]
    }
    result = await diagnostics.async_get_config_entry_diagnostics(hass, push_entry)
    text = json.dumps(result)

    for value in (
        HOME_ID,
        station,
        "02:00:00:00:00:11",
        "1000000001",
        "Sometown",
        "432",
        "Europe/Zurich",
    ):
        assert value not in text, value

    home = result["data"][ACCOUNT]["homes"][0]
    module_ids = [m["id"] for m in home["modules"]]
    # Pseudonyms are stable, so relationships survive: the second module's
    # bridge is still visibly the first module.
    assert home["modules"][1]["bridge"] == module_ids[0]
    assert home["rooms"][0]["module_ids"] == [module_ids[0]]
    assert module_ids[0] != module_ids[1]


# ---------------------------------------------------------------------------
# R-10 - one malformed stored weather area cannot take down every sensor
# ---------------------------------------------------------------------------


async def test_malformed_weather_area_is_skipped(
    hass: HomeAssistant, mock_auth, mock_account, caplog
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        title="Netatmo",
        options={CONF_ENABLE_WEBHOOK: False, "weather_areas": {"Broken": {}}},
        data={
            "auth_implementation": "cloud",
            "token": {
                "access_token": "a",
                "refresh_token": "r",
                "expires_at": 9_999_999_999,
                "scope": ["read_station"],
            },
        },
    )
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert "Failed to set up the netatmo_hardened sensor platform" not in caplog.text
    assert hass.states.async_entity_ids("sensor"), "no sensor survived"
