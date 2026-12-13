"""Tier 1 property-based fuzzing of every pure trust-boundary function.

Each test states a property that must hold for *every* input, and Hypothesis
searches for a counterexample. The properties are the contracts the module
docstrings promise - "never raises", "never echoes a secret", "never lets a
nested member change identity" - written so that a machine checks them rather
than a reviewer reading them.

Runs on any Python 3.14 interpreter with pytest and Hypothesis; it is skipped
if Hypothesis is absent so tier 1 still runs with pytest alone.

Search depth is set by the Hypothesis profile (see tests/unit/conftest.py):
``ci`` (default, a few hundred examples per property, seconds) on every push,
``long`` (tens of thousands) on the weekly schedule::

    HYPOTHESIS_PROFILE=long pytest tests/unit/test_fuzz.py
"""

from __future__ import annotations

import json
import math
import string
from types import SimpleNamespace
from typing import Any

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import assume, given  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

pytestmark = pytest.mark.tier1

# --------------------------------------------------------------------------
# Strategies
# --------------------------------------------------------------------------

json_scalars = (
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=40)
)

json_values = st.recursive(
    json_scalars,
    lambda children: (
        st.lists(children, max_size=6)
        | st.dictionaries(st.text(max_size=12), children, max_size=6)
    ),
    max_leaves=40,
)

json_objects = st.dictionaries(st.text(max_size=12), json_values, max_size=8)

# Anything at all, including types JSON cannot produce.
anything = json_values | st.binary(max_size=20) | st.sets(st.integers(), max_size=3)

IDENTITY_FIELDS = (
    "home_id",
    "device_id",
    "camera_id",
    "room_id",
    "module_id",
    "user_id",
)

# Plausible Netatmo-shaped payloads, mixed with junk, so the search spends
# time near the paths that matter rather than only in random noise.
netatmo_ids = st.text(alphabet=string.hexdigits + ":", min_size=1, max_size=24)
event_types = st.sampled_from(
    [
        "movement",
        "person",
        "outdoor",
        "human",
        "animal",
        "vehicle",
        "smoke",
        "set_point",
        "therm_mode",
        "None",
        "",
        "Evil Type",
        "light_mode",
        "x" * 70,
    ]
) | st.text(max_size=20)

netatmo_payloads = st.fixed_dictionaries(
    {},
    optional={
        "event_type": event_types | json_values,
        "push_type": st.text(max_size=30) | json_values,
        "home_id": netatmo_ids | json_values,
        "device_id": netatmo_ids | json_values,
        "camera_id": netatmo_ids | json_values,
        "persons": st.lists(json_objects | json_values, max_size=5) | json_values,
        "subevents": st.lists(
            st.fixed_dictionaries(
                {},
                optional={
                    "type": event_types | json_values,
                    "home_id": netatmo_ids | json_values,
                    "device_id": netatmo_ids | json_values,
                },
            )
            | json_values,
            max_size=5,
        )
        | json_values,
    },
)

secret_tokens = st.text(
    alphabet=string.ascii_letters + string.digits, min_size=12, max_size=40
)
url_safe = string.ascii_letters + string.digits + "-._~/%=&+"


# --------------------------------------------------------------------------
# event_validation - the webhook ingress boundary
# --------------------------------------------------------------------------


@given(st.text(max_size=2000) | anything)
def test_parse_body_never_raises_and_bounds_what_it_accepts(validate, text):
    payload, reason = validate.parse_body(text)
    assert (payload is None) != (reason is None)
    if payload is not None:
        assert isinstance(payload, dict)
        assert validate.within_depth(payload)
        assert len(text) <= validate.MAX_BODY_CHARACTERS


@given(st.integers(min_value=0, max_value=20_000), st.sampled_from("[{"))
def test_parse_body_survives_pathological_nesting(validate, depth, opener):
    closer = "]" if opener == "[" else "}"
    inner = "1" if opener == "[" else ""
    body = (
        (opener if opener == "[" else '{"a":') * depth + (inner or "1") + closer * depth
    )
    payload, _ = validate.parse_body(body)
    if payload is not None:
        assert validate.within_depth(payload)


@given(json_objects)
def test_parse_body_round_trips_every_acceptable_object(validate, obj):
    text = json.dumps(obj)
    assume(len(text) <= validate.MAX_BODY_CHARACTERS)
    payload, _ = validate.parse_body(text)
    if validate.within_depth(obj):
        assert payload == obj
    else:
        assert payload is None


@given(st.sampled_from(["NaN", "Infinity", "-Infinity"]))
def test_parse_body_refuses_non_standard_constants(validate, constant):
    assert validate.parse_body(f'{{"a": {constant}}}')[0] is None


def _reference_depth(value: Any) -> int:
    if isinstance(value, dict):
        return 1 + max((_reference_depth(v) for v in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((_reference_depth(v) for v in value), default=0)
    return 0


@given(json_values, st.integers(min_value=1, max_value=12))
def test_within_depth_agrees_with_a_recursive_reference(validate, value, limit):
    assert validate.within_depth(value, limit) == (_reference_depth(value) <= limit)


@given(
    st.dictionaries(st.text(max_size=12), anything, max_size=6), st.text(max_size=12)
)
def test_event_type_is_always_well_formed_or_absent(validate, data, key):
    result = validate.event_type(data, key)
    assert result is None or validate.EVENT_TYPE_PATTERN.fullmatch(result)
    assert result != "None"


@given(
    st.dictionaries(st.text(max_size=12), anything, max_size=6), st.text(max_size=12)
)
def test_identifier_never_returns_a_control_character_or_an_oversized_value(
    validate, data, key
):
    result = validate.identifier(data, key)
    if result is not None:
        assert 0 < len(result) <= validate.MAX_IDENTIFIER_LENGTH
        assert not set(result) & validate.CONTROL_CHARACTERS


@given(anything, st.integers(min_value=0, max_value=300))
def test_mapping_members_is_bounded_and_homogeneous(validate, value, limit):
    members = validate.mapping_members(value, limit)
    assert len(members) <= limit
    assert all(isinstance(m, dict) for m in members)


@given(netatmo_payloads, st.frozensets(st.text(max_size=25), max_size=4))
def test_control_message_never_overrides_an_event(validate, data, accepted):
    result = validate.control_message(data, accepted)
    if "event_type" in data:
        assert result is None
    if result is not None:
        assert result in accepted


@given(netatmo_payloads, json_objects, st.sampled_from(["subevents", "persons"]))
def test_merge_subevent_never_lets_a_member_change_identity(
    validate, parent, subevent, collection_key
):
    merged = validate.merge_subevent(parent, subevent, collection_key)
    for key in IDENTITY_FIELDS:
        if key in parent:
            assert merged[key] == parent[key]
        else:
            assert key not in merged
    assert collection_key not in merged
    # The merged type comes from the member's own `type` or not at all.
    if "event_type" in merged:
        assert merged["event_type"] == validate.event_type(subevent, "type")


@given(
    st.dictionaries(
        st.sampled_from(["home_id", "camera_id", "device_id", "room_id", "other"]),
        secret_tokens,
        max_size=5,
    ),
    st.text(max_size=20) | st.none(),
)
def test_redacted_summary_never_contains_an_identifier_value(validate, data, name):
    # The event name is printed by design; only identifier values are secret.
    assume(not any(value in (name or "") for value in data.values()))
    summary = validate.redacted_summary(data, name)
    for key, value in data.items():
        if key != "other":
            assert value not in summary


# --------------------------------------------------------------------------
# telemetry - redaction and recording, which run on the poll path
# --------------------------------------------------------------------------


class _Unprintable:
    def __str__(self) -> str:
        raise RuntimeError("cannot render")


@given(anything | st.just(_Unprintable()), st.integers(min_value=2, max_value=600))
def test_redaction_is_total_bounded_and_printable(telemetry, message, limit):
    text = telemetry.redact_error_message(message, limit)
    assert isinstance(text, str)
    assert len(text) <= limit
    assert all(ch == " " or ch.isprintable() for ch in text)


@given(
    st.text(max_size=40),
    st.sampled_from(["http", "https", "HTTPS"]),
    st.from_regex(r"[a-z][a-z0-9-]{0,15}(\.[a-z]{2,6}){1,2}", fullmatch=True),
    st.text(alphabet=url_safe, max_size=20),
    secret_tokens,
    st.text(alphabet=url_safe, max_size=10),
    st.text(max_size=40),
)
def test_no_secret_in_a_non_netatmo_url_survives(
    telemetry, prefix, scheme, host, before, secret, after, suffix
):
    assume(not host.endswith(("netatmo.com", "netatmo.net")))
    assume(secret not in prefix and secret not in suffix and secret not in host)
    message = f"{prefix}{scheme}://{host}/{before}{secret}{after}{suffix}"
    assert secret not in telemetry.redact_error_message(message, 10_000)


@given(st.text(max_size=200), secret_tokens)
def test_a_declared_secret_never_survives(telemetry, text, secret):
    message = f"{text}{secret}{text}"
    assert secret not in telemetry.redact_error_message(
        message, 10_000, secrets=[secret]
    )


@given(anything)
def test_classify_status_is_total(telemetry, status):
    assert telemetry.classify_status(status) in telemetry.ERROR_TYPES


timestamps = st.floats(allow_nan=True, allow_infinity=True) | st.integers()
operations = st.lists(
    st.tuples(st.booleans(), timestamps, anything | timestamps, anything),
    max_size=40,
)


@given(operations, timestamps)
def test_telemetry_recording_is_total_and_consistent(telemetry, ops, now):
    recorder = telemetry.ApiTelemetry(window_seconds=3600, max_samples=16)
    for ok, at, latency, message in ops:
        if ok:
            recorder.record_success(at, latency)
        else:
            recorder.record_failure(at, "server", message, latency)
    snap = recorder.snapshot(now)
    assert snap.total_failures <= snap.total_polls == len(ops)
    assert snap.sample_count <= 16
    assert snap.failure_ratio is None or 0.0 <= snap.failure_ratio <= 1.0
    assert snap.latency_seconds is None or snap.latency_seconds >= 0


# --------------------------------------------------------------------------
# helper - retry bounds, diagnostics pseudonyms, stored options, events
# --------------------------------------------------------------------------


@given(
    anything | st.floats(allow_nan=True, allow_infinity=True),
    st.integers(min_value=-5, max_value=50),
)
def test_retry_delay_is_always_bounded(helper, retry_after, attempt):
    schedule = [30, 120, 600, 900]
    delay = helper.bounded_retry_delay(retry_after, attempt, schedule)
    assert math.isfinite(delay)
    assert (
        helper.RETRY_DELAY_FLOOR_SECONDS <= delay <= helper.RETRY_DELAY_CEILING_SECONDS
    )


id_keyed = st.recursive(
    st.dictionaries(
        st.sampled_from(["id", "home_id", "bridge", "module_ids", "name", "type"]),
        netatmo_ids | st.lists(netatmo_ids, max_size=3) | json_scalars,
        max_size=5,
    ),
    lambda children: st.dictionaries(
        st.sampled_from(["homes", "modules", "rooms", "x"]),
        st.lists(children, max_size=3) | children,
        max_size=3,
    ),
    max_leaves=12,
)


def _id_values(data: Any, keys: frozenset[str]) -> set[str]:
    found: set[str] = set()
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, value in item.items():
                if key in keys:
                    values = value if isinstance(value, list) else [value]
                    found.update(v for v in values if isinstance(v, str) and v)
                stack.append(value)
        elif isinstance(item, list):
            stack.extend(item)
    return found


def _strings(data: Any) -> list[str]:
    out: list[str] = []
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            out.extend(k for k in item if isinstance(k, str))
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, str):
            out.append(item)
    return out


@given(id_keyed)
def test_pseudonymisation_removes_every_identifier(helper, data):
    originals = _id_values(data, helper.IDENTIFIER_KEYS)
    result = helper.pseudonymise_identifiers(data)
    assert not originals & set(_strings(result))


@given(id_keyed)
def test_pseudonymisation_preserves_equality(helper, data):
    """Two positions hold the same id before if and only if they do after."""
    result = helper.pseudonymise_identifiers(data)
    before, after = _strings(data), _strings(result)
    assert len(before) == len(after)
    pairs = list(zip(before, after, strict=True))
    for b1, a1 in pairs:
        for b2, a2 in pairs:
            assert (b1 == b2) == (a1 == a2)


@given(st.dictionaries(st.text(max_size=10), anything, max_size=5) | anything)
def test_areas_from_options_never_raises_and_accounts_for_every_area(helper, raw):
    areas, skipped = helper.areas_from_options(raw)
    if isinstance(raw, dict):
        assert len(areas) + len(skipped) == len(raw)
    for area in areas:
        assert isinstance(area.area_name, str)
        assert isinstance(area.show_on_map, bool)
        for value in (area.lat_ne, area.lon_ne, area.lat_sw, area.lon_sw):
            assert isinstance(value, (int, float)) and not isinstance(value, bool)


@given(
    st.floats(min_value=-90, max_value=90, allow_nan=False),
    st.integers(min_value=1, max_value=10),
)
def test_normalised_latitude_stays_in_range(helper, value, precision):
    result = helper.normalise_coordinate(value, 90, precision)
    assert -90 <= result <= 90


@given(
    st.floats(min_value=-180, max_value=180, allow_nan=False),
    st.integers(min_value=1, max_value=10),
)
def test_normalised_longitude_stays_in_range(helper, value, precision):
    result = helper.normalise_coordinate(value, 180, precision)
    assert -180 <= result <= 180


camera_events = st.lists(
    st.builds(
        SimpleNamespace,
        video_id=st.none() | st.text(max_size=8),
        entity_id=st.none() | st.text(max_size=6),
        event_time=st.none() | st.integers(min_value=0, max_value=5),
        subevents=anything,
    ),
    max_size=12,
)


@given(camera_events)
def test_event_index_never_loses_an_event(helper, events):
    """Every event with media is kept; one Netatmo id is one event."""
    index = helper.build_event_index(events, lambda video: f"vod/{video}")
    with_media = [e for e in events if e.video_id]
    ids = {e.entity_id for e in with_media if e.entity_id}
    id_less = [e for e in with_media if not e.entity_id]
    assert len(index) == len(ids) + len(id_less)
    assert all(isinstance(key, str) for key in index)
