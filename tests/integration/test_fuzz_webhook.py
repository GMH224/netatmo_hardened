"""Tier 2 fuzzing through Home Assistant's real HTTP stack.

Tier 1 fuzzes the validation functions in isolation. This file fuzzes the
*assembled* path an attacker actually reaches - aiohttp, Home Assistant's
webhook view, the handler, the dispatcher, the coordinator and the event bus -
with randomised bodies, and checks the end-to-end contract:

* every request is answered 200 and nothing is logged at ERROR or above,
* every event published on the bus has a well-formed type and is
  serialisable by the recorder's encoder,
* a nested member never changes the home or device an event is attributed to,
* the "webhook active" flag only changes on Netatmo's genuine activation
  notice.

The generator is a seeded ``random.Random`` rather than Hypothesis: Home
Assistant's fixtures are per test function, which Hypothesis cannot reuse
across examples. A failure prints its seed and iteration so it can be
replayed exactly::

    FUZZ_SEED=1234 FUZZ_ITERATIONS=5000 python tests/integration/run_tier2.py \\
        test_fuzz_webhook.py
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import string
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.json import json_bytes
from homeassistant.setup import async_setup_component
from hypothesis import given
from hypothesis import strategies as st
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.netatmo_hardened.const import NETATMO_EVENT
from custom_components.netatmo_hardened.media_source import (
    Unresolvable,
    async_parse_identifier,
)

HOME_ID = "91763b24c43d3e344f424e8b"
WEBHOOK_PATH = "/api/webhook/test-webhook-id"
EVENT_TYPE = re.compile(r"[a-z][a-z0-9_]{0,63}")

SEED = int(os.environ.get("FUZZ_SEED", random.SystemRandom().randrange(2**32)))
ITERATIONS = int(os.environ.get("FUZZ_ITERATIONS", "300"))

TYPES = [
    "movement",
    "person",
    "outdoor",
    "human",
    "animal",
    "vehicle",
    "smoke",
    "sound_test",
    "set_point",
    "therm_mode",
    "cancel_set_point",
    "schedule",
    "light_mode",
    "on",
    "off",
    "connection",
    "None",
    "",
    "Evil Type",
    "movement\n",
    "x" * 80,
    "signal-x",
]
PUSH_TYPES = [
    "webhook_activation",
    "webhook_deactivation",
    "NACamera-connection",
    "NOC-connection",
    "NACamera-movement",
    "NOC-human",
    "display_change",
    "",
]


# Line separator, right-to-left override, NUL and ESC: characters that forge
# or garble log lines and terminals.
_HOSTILE = "".join(map(chr, (0x2028, 0x202E, 0x00, 0x1B)))


class _Fuzzer:
    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)  # noqa: S311 - reproducible fuzzing, not crypto

    def scalar(self) -> Any:
        r = self.rng
        return r.choice(
            [
                None,
                True,
                False,
                r.randint(-(2**63), 2**63),
                r.random() * 1e6,
                "",
                "x" * r.randint(0, 300),
                "".join(
                    r.choice(string.printable + _HOSTILE)
                    for _ in range(r.randint(0, 40))
                ),
                HOME_ID,
                "12:34:56:00:f1:62",
                "70:ee:50:00:00:10",
            ]
        )

    def value(self, depth: int = 0) -> Any:
        r = self.rng
        if depth > r.choice([2, 4, 6, 14]) or r.random() < 0.4:
            return self.scalar()
        if r.random() < 0.5:
            return [self.value(depth + 1) for _ in range(r.randint(0, 4))]
        return {
            r.choice(
                ["a", "id", "type", "home_id", "device_id", "persons"]
            ): self.value(depth + 1)
            for _ in range(r.randint(0, 4))
        }

    def member(self) -> Any:
        r = self.rng
        if r.random() < 0.2:
            return self.value()
        member: dict[str, Any] = {}
        if r.random() < 0.8:
            member["type"] = r.choice(TYPES)
        for key in (
            "home_id",
            "device_id",
            "camera_id",
            "event_type",
            "id",
            "is_known",
        ):
            if r.random() < 0.3:
                member[key] = r.choice([self.scalar(), "INJECTED-ID", r.choice(TYPES)])
        return member

    def payload(self) -> dict[str, Any]:
        r = self.rng
        data: dict[str, Any] = {}
        if r.random() < 0.85:
            data["event_type"] = r.choice(TYPES) if r.random() < 0.9 else self.value()
        if r.random() < 0.85:
            data["push_type"] = r.choice(PUSH_TYPES)
        for key in ("home_id", "device_id", "camera_id"):
            if r.random() < 0.8:
                data[key] = HOME_ID if key == "home_id" else "12:34:56:00:f1:62"
        if r.random() < 0.4:
            data[r.choice(["persons", "subevents"])] = (
                [self.member() for _ in range(r.randint(0, 30))]
                if r.random() < 0.9
                else self.value()
            )
        for _ in range(r.randint(0, 3)):
            data[r.choice(["snapshot", "extra", "user", "message"])] = self.value()
        return data

    def body(self) -> str | bytes:
        r = self.rng
        roll = r.random()
        if roll < 0.70:
            return json.dumps(self.payload())
        if roll < 0.75:
            return '{"a":' * r.randint(500, 60_000) + "1" + "}" * r.randint(0, 60_000)
        if roll < 0.80:
            return json.dumps(
                {"event_type": "movement", "pad": "x" * r.randint(60_000, 300_000)}
            )
        if roll < 0.85:
            return bytes(r.randrange(256) for _ in range(r.randint(0, 200)))
        if roll < 0.90:
            return r.choice(
                ['{"a": NaN}', "[]", "null", '"s"', "1", "", "{", '{"event_type":']
            )
        return json.dumps(self.payload())[: r.randint(0, 200)]


async def test_webhook_survives_randomised_bodies(
    hass: HomeAssistant,
    mock_config_entry,
    mock_auth,
    mock_account,
    hass_client_no_auth,
    caplog,
) -> None:
    assert await async_setup_component(hass, "application_credentials", {})
    mock_config_entry.add_to_hass(hass)
    with (
        patch(
            "homeassistant.components.cloud.async_active_subscription",
            return_value=False,
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session"
        ) as session,
    ):
        session.return_value.async_ensure_token_valid = AsyncMock()
        session.return_value.token = mock_config_entry.data["token"]
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    handler = mock_config_entry.runtime_data
    client = await hass_client_no_auth()
    fuzz = _Fuzzer(SEED)
    events = async_capture_events(hass, NETATMO_EVENT)
    caplog.set_level(logging.WARNING)
    published = rejected = 0

    for iteration in range(ITERATIONS):
        where = f"FUZZ_SEED={SEED} iteration {iteration}"
        body = fuzz.body()
        was_active = handler.webhook
        events.clear()

        response = await client.post(
            WEBHOOK_PATH, data=body, headers={"Content-Type": "application/json"}
        )
        await hass.async_block_till_done()
        published += len(events)
        rejected += 0 if events else 1

        assert response.status == 200, where
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert not errors, f"{where}: {errors[0].getMessage()[:300]}"

        sent = json.loads(body) if isinstance(body, str) and _is_json(body) else None
        for event in events:
            kind = event.data.get("type")
            assert isinstance(kind, str) and EVENT_TYPE.fullmatch(kind), where
            json_bytes(event.data)  # the recorder's encoder must accept it
            if isinstance(sent, dict):
                data = event.data["data"]
                for key in ("home_id", "device_id", "camera_id"):
                    if key in data:
                        assert data[key] == sent.get(key), f"{where}: {key} forged"

        if handler.webhook != was_active:
            assert (
                isinstance(sent, dict) and sent.get("push_type") == "webhook_activation"
            )
            assert "event_type" not in sent, where

    # The run must have exercised both outcomes, or it proved nothing: a
    # handler that dropped everything would pass every assertion above.
    if ITERATIONS >= 100:
        assert published > 0, f"FUZZ_SEED={SEED}: no event was ever published"
        assert rejected > 0, f"FUZZ_SEED={SEED}: no body was ever rejected"


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError, RecursionError:
        return False
    return True


# ---------------------------------------------------------------------------
# Media source identifiers arrive from the frontend and from stored URLs
# ---------------------------------------------------------------------------


class _Item:
    def __init__(self, identifier: Any) -> None:
        self.identifier = identifier


@given(st.text(max_size=80) | st.none())
def test_media_identifier_parsing_is_total(identifier) -> None:
    try:
        source, camera_id, event_id = async_parse_identifier(_Item(identifier))
    except Unresolvable:
        return
    assert isinstance(source, str) and isinstance(camera_id, str)
    assert event_id is None or (isinstance(event_id, str) and event_id)


@pytest.mark.parametrize(
    "identifier", ["events//x", "events/cam/", "/events", "events/a/b/c"]
)
def test_media_identifier_edge_cases(identifier) -> None:
    try:
        async_parse_identifier(_Item(identifier))
    except Unresolvable:
        pass
