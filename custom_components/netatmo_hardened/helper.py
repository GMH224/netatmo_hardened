"""Helpers for the Netatmo integration.

[hardened-fork] The pure functions in this module carry no Home Assistant or
pyatmo imports so they can be unit-tested without a Home Assistant runtime
(``tests/unit/``). The control-path arithmetic and the camera event snapshot
both live here for that reason: they are the two places where a silent,
untested defect changed what the integration did rather than merely how it
logged it.
"""

from __future__ import annotations

from collections.abc import Callable, Container, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

if TYPE_CHECKING:
    from pyatmo.modules.device_types import DeviceType as NetatmoDeviceType


def device_type_to_str(device_type: NetatmoDeviceType) -> str:
    """Convert a device type to a string.

    Used to generate backwards compatible unique ids.
    """
    return f"{type(device_type).__name__}.{device_type}"


def end_timestamp_for_period(now_timestamp: float, time_period: timedelta) -> int:
    """Return the absolute end timestamp for a manual temperature override.

    Uses ``total_seconds()``. Upstream used ``timedelta.seconds``, which is the
    seconds component *after whole days have been removed* - so every override
    of 24 hours or more was silently shortened before it was sent to Netatmo:

        timedelta(days=1, hours=2).seconds       ->    7200  (2 hours)
        timedelta(days=1, hours=2).total_seconds -> 93600    (26 hours)

    The service accepted one command and the API received a different one, with
    no error anywhere. That is a control-integrity defect, not a rounding bug.

    Addresses defect C-1 (external finding NET-003).
    """
    return int(now_timestamp + time_period.total_seconds())


def _subevent_mappings(subevents: Any) -> list[dict[str, Any]]:
    """Return subevents as plain dictionaries, whatever form they arrive in.

    Tolerates both pyatmo ``Event`` objects (first pass over fresh API data)
    and dictionaries (anything already converted), because the same event set
    is processed on every poll.
    """
    if not isinstance(subevents, Iterable) or isinstance(subevents, (str, bytes)):
        return []

    converted: list[dict[str, Any]] = []
    for subevent in subevents:
        if isinstance(subevent, Mapping):
            converted.append(dict(subevent))
        elif hasattr(subevent, "__dict__"):
            converted.append(dict(vars(subevent)))
    return converted


def build_event_index(
    events: Iterable[Any],
    media_url_for: Callable[[str], str],
) -> dict[str, dict[str, Any]]:
    """Return a snapshot of camera events keyed by the event's own identifier.

    Two upstream defects are fixed here, and both were silent.

    1. Upstream took ``event.__dict__`` - the live attribute dictionary of the
       pyatmo ``Event`` - and wrote ``subevents`` and ``media_url`` straight
       back into it. That mutated library state owned by another component, and
       it was not idempotent: the first pass replaced each ``Event`` subevent
       with its ``__dict__``, and the second pass filtered on
       ``if not isinstance(event, dict)``, so on the *next* poll every subevent
       was discarded. Sub-event history disappeared after one update cycle and
       never came back. This builds a detached copy and never touches the
       source object (defect C-2, external finding NET-030).

    2. Upstream keyed the result on ``event.event_time``. Cameras legitimately
       emit several events within the same second - a person detection and a
       movement, say - and the later one silently overwrote the earlier. Keying
       on the event's own id keeps both (defect C-19, external finding NET-013).

    Event ids are returned as strings so that media-source identifiers round
    trip through a URL path without an ``int()`` conversion that could raise
    (defect C-20).
    """
    index: dict[str, dict[str, Any]] = {}

    for event in events:
        video_id = getattr(event, "video_id", None)
        if not video_id:
            continue

        data = dict(vars(event)) if hasattr(event, "__dict__") else {}
        data["subevents"] = _subevent_mappings(data.get("subevents"))
        data["media_url"] = media_url_for(video_id)

        key = getattr(event, "entity_id", None) or data.get("entity_id")
        if isinstance(key, (str, int)) and not isinstance(key, bool) and str(key):
            key = str(key)
        else:
            # No usable id: fall back to the timestamp, keeping every event.
            #
            # [hardened-fork] R-12, found by fuzzing. 0.1.4 treated an empty
            # string as an id, so two id-less events both landed on "" and the
            # second overwrote the first; and its collision suffix was not
            # itself checked, so "5-1" could still collide. Fallback keys now
            # carry an "@" - which a Netatmo id (hex) never contains, so they
            # cannot collide with a real id either - and are made unique.
            base = f"@{data.get('event_time')}"
            key, suffix = base, 0
            while key in index:
                suffix += 1
                key = f"{base}-{suffix}"
        index[key] = data

    return index


def normalise_coordinate(
    value: float, limit: float, minimum_precision: int = 7
) -> float:
    """Return a coordinate the Netatmo API accepts, without leaving its domain.

    The API rejects coordinates carrying too few decimal places, so a value
    that is already exact to fewer than ``minimum_precision`` digits is nudged
    by one unit of the last place.

    Two defects are fixed here.

    ``C-21``: upstream decided whether to nudge with
    ``len(str(value).split(".")[1])``, which raises ``IndexError`` whenever
    Python renders the float in scientific notation - true for any magnitude
    below 1e-4, i.e. any location within roughly 11 metres of the equator or
    the prime meridian. The options flow crashed rather than saving the area.
    Precision is now compared numerically, with no string dependency.

    ``E-006``: the nudge was unconditionally *additive*, so an exact maximum
    boundary was pushed outside the legal range - ``90.0`` became
    ``90.0000001`` and ``180.0`` became ``180.0000001``. Home Assistant had
    already range-validated the user's input by that point, so the invalid
    value was persisted without complaint. The nudge is now applied inward
    whenever moving outward would leave ``[-limit, +limit]``.

    ``limit`` is the coordinate's legal magnitude: 90 for latitude, 180 for
    longitude. It is required rather than defaulted, so a caller cannot get
    the bound wrong by omission.
    """
    if round(value, minimum_precision - 1) != value:
        # Already carries enough precision; leave it exactly as given.
        return value

    epsilon = 10**-minimum_precision
    candidate = value + epsilon
    if abs(candidate) > limit:
        # Nudging outward would leave the legal domain; nudge inward instead.
        candidate = value - epsilon
    return candidate


# HTTP statuses for which retrying a webhook registration cannot succeed.
#
# 400 / 404 are configuration faults - Netatmo answers 400 with code WH006,
# "invalid webhook url", when the URL is not a publicly reachable HTTPS
# endpoint. 401 / 403 are authorization faults, which a webhook retry cannot
# mend either; the coordinator routes those to reauthentication separately.
PERMANENT_WEBHOOK_FAILURE_STATUSES: frozenset[int] = frozenset({400, 401, 403, 404})


def webhook_failure_is_permanent(
    status: int | None, *, throttled: bool = False
) -> bool:
    """Return whether a webhook registration failure can ever succeed on retry.

    [hardened-fork] Defect E-010, found during the 0.1.1 live soak.

    Upstream's defect was giving up on *transient* failures - a single 429 left
    the webhook unregistered until someone pressed Reload. 0.1.1 fixed that by
    retrying indefinitely. That over-corrected: a deployment with no public
    HTTPS endpoint gets ``400 - invalid webhook url (WH006)`` on every attempt,
    for ever, which is permanent useless API traffic against a rate-limited
    account plus a warning in the log every fifteen minutes.

    Both directions are wrong for the same reason: the code did not distinguish
    "this might work later" from "this cannot work until a human changes
    something". A deterministic rejection needs a repair issue, not a retry.

    ``throttled`` is passed separately because Netatmo answers 403 when rate
    limiting, which pyatmo surfaces as ``ApiThrottlingError``. That is a
    transient condition wearing a permanent-looking status, and classifying it
    on status alone would stop retrying something that would have succeeded.
    """
    if throttled:
        return False
    if status is None:
        return False
    return status in PERMANENT_WEBHOOK_FAILURE_STATUSES


# [hardened-fork] R-07. Bounds on a server-supplied backoff. Below the floor a
# misbehaving or hostile response drives a tight registration loop against a
# rate-limited account; above the ceiling a single bad header would stop
# push events for days.
RETRY_DELAY_FLOOR_SECONDS = 30
RETRY_DELAY_CEILING_SECONDS = 3600


def bounded_retry_delay(
    retry_after: Any, attempt: int, schedule: Sequence[float]
) -> float:
    """Return the delay before registration attempt ``attempt + 1``.

    A server-supplied ``retry_after`` is honoured, clamped to
    [:data:`RETRY_DELAY_FLOOR_SECONDS`, :data:`RETRY_DELAY_CEILING_SECONDS`].
    Otherwise the fixed ``schedule`` applies, its last step repeating.
    """
    if (
        isinstance(retry_after, (int, float))
        and not isinstance(retry_after, bool)
        and retry_after > 0
        and retry_after == retry_after  # NaN
    ):
        return float(
            min(
                max(retry_after, RETRY_DELAY_FLOOR_SECONDS), RETRY_DELAY_CEILING_SECONDS
            )
        )
    step = schedule[min(max(attempt, 0), len(schedule) - 1)]
    return float(step)


# ---------------------------------------------------------------------------
# Diagnostics pseudonymisation (0.1.5, finding R-09)
# ---------------------------------------------------------------------------

# Keys whose values identify a Netatmo home, device, room, module or person.
IDENTIFIER_KEYS = frozenset(
    {
        "id",
        "home_id",
        "device_id",
        "module_id",
        "room_id",
        "camera_id",
        "station_id",
        "user_id",
        "person_id",
        "bridge",
        "main_device",
        "module_ids",
        "modules_bridged",
    }
)


def pseudonymise_identifiers(data: Any, keys: frozenset[str] = IDENTIFIER_KEYS) -> Any:
    """Replace every Netatmo identifier in ``data`` with a stable pseudonym.

    [hardened-fork] R-09. Diagnostics are made to be pasted into public bug
    reports, and Home Assistant's own redaction only blanks whole keys. Home,
    module and room ids then leaked - the same data removed from this
    repository's own tests in October 2026.

    Blanking ids would make a report useless, because a bug is usually about
    *which* module is bridged by *which* station. So each distinct id becomes
    ``id-1``, ``id-2``... consistently across the whole document: relations
    survive, values do not.

    Two passes. The first collects every value stored under an identifier
    key; the second replaces that value wherever it appears - as a value under
    any key, inside a list, or as a mapping key. The input is the account's
    API response, which is a few levels deep; it is copied, never mutated.
    """
    originals: dict[str, None] = {}  # ordered set

    def _note(value: Any) -> None:
        if isinstance(value, str) and value:
            originals.setdefault(value, None)

    stack: list[Any] = [data]
    while stack:
        current = stack.pop()
        if isinstance(current, Mapping):
            for key, value in current.items():
                if key in keys:
                    if isinstance(value, list):
                        for item in value:
                            _note(item)
                    else:
                        _note(value)
                stack.append(value)
        elif isinstance(current, list):
            stack.extend(current)

    # A pseudonym must never coincide with an original id, or the replacement
    # would be ambiguous - and an original that happened to read "id-2" would
    # survive in the output disguised as a pseudonym.
    found: dict[str, str] = {}
    counter = 0
    for original in originals:
        counter += 1
        while f"id-{counter}" in originals:
            counter += 1
        found[original] = f"id-{counter}"

    def _swap(value: Any) -> Any:
        return found.get(value, value) if isinstance(value, str) else value

    def _rebuild(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {_swap(k): _rebuild(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_rebuild(item) for item in value]
        return _swap(value)

    return _rebuild(data)


def command_failed(result: Any) -> bool:
    """Return whether a pyatmo control call reported failure.

    [hardened-fork] pyatmo's control methods - ``async_on``, ``async_off``,
    ``async_open``, ``async_close``, ``async_set_state``, ``async_monitoring_on``
    and others - are annotated ``-> bool`` and answer ``False`` when the
    Netatmo API rejects the request. They do **not** raise for an
    application-level rejection: ``Home.async_set_state`` returns ``False``
    when the response body carries errors, and otherwise returns
    ``status == "ok"``.

    Awaiting such a call therefore means "the request completed", not "the
    device did what you asked". Every entity in this integration used to
    publish optimistic state immediately after the await, so a rejected
    command still showed as ON, OPEN or CLOSED in Home Assistant, and any
    automation watching that state ran on a transition that never happened on
    the device (defect E-004).

    Only an explicit ``False`` counts as failure. Methods that return ``None``
    give no success indication, and this must not invent one for them.
    """
    return result is False


@dataclass
class NetatmoArea:
    """Class for keeping track of an area."""

    area_name: str
    lat_ne: float
    lon_ne: float
    lat_sw: float
    lon_sw: float
    mode: str
    show_on_map: bool
    uuid: UUID = field(default_factory=uuid4)


_AREA_FIELD_TYPES: dict[str, tuple[type, ...]] = {
    "area_name": (str,),
    "lat_ne": (int, float),
    "lon_ne": (int, float),
    "lat_sw": (int, float),
    "lon_sw": (int, float),
    "mode": (str,),
    "show_on_map": (bool,),
}


def _has_type(value: Any, kinds: tuple[type, ...]) -> bool:
    """``isinstance``, except that a bool is not accepted as a number."""
    if isinstance(value, bool) and bool not in kinds:
        return False
    return isinstance(value, kinds)


def areas_from_options(raw_areas: Any) -> tuple[list[NetatmoArea], list[str]]:
    """Build the configured public weather areas, skipping malformed ones.

    Returns ``(areas, skipped_names)``.

    [hardened-fork] R-10. The sensor platform built every area with
    ``NetatmoArea(**stored)``. One stored area missing a field raised
    ``TypeError`` inside platform setup, which took down *every* sensor of the
    integration - the indoor climate and weather station included - over a
    public-weather option. A malformed area is now skipped and named, and the
    rest of the platform loads.
    """
    if not isinstance(raw_areas, Mapping):
        return [], []
    areas: list[NetatmoArea] = []
    skipped: list[str] = []
    for name, stored in raw_areas.items():
        if not isinstance(stored, Mapping) or not all(
            _has_type(stored.get(key), kinds)
            for key, kinds in _AREA_FIELD_TYPES.items()
        ):
            skipped.append(str(name))
            continue
        try:
            areas.append(NetatmoArea(**stored))
        except TypeError, ValueError:
            skipped.append(str(name))
    return areas, skipped


# ---------------------------------------------------------------------------
# Poll scheduling (0.1.4, features F-003 and F-004)
# ---------------------------------------------------------------------------


def effective_poll_interval(
    base_interval: int, interval_factor: int, minimum_interval: int
) -> int:
    """Return how often a publisher should actually be polled, in seconds.

    [hardened-fork] Defect F-004.

    Upstream derives the interval from the **rate limit**: an application with
    its own credentials gets 400 calls/hour instead of 150, so the base
    interval is divided by seven. Nothing in that calculation refers to how
    often the data changes.

    The result is that a Netatmo weather station - every module of which
    publishes to the cloud once every five minutes, indoor and outdoor alike -
    was polled every 85 seconds, and a home with no modules in it at all was
    polled every 42. Roughly eighteen calls for every actual measurement.

    Oversampling is not merely wasteful. The rate-limit brake in
    ``async_update`` pushes *every* publisher's next scan back by 60 s on each
    tick that the hourly call count exceeds the limit - and the ticks are 60 s
    apart, so once tripped it advances the schedule exactly as fast as wall
    time and polling does not slow down, it stops. Spending the budget on
    redundant reads of one publisher is what starves the others.

    This applies a floor: the rate-limit arithmetic may lengthen an interval
    but may never shorten it below the point where the source has nothing new
    to give. ``max()`` rather than a replacement, because a *lower* rate limit
    (Home Assistant Cloud) must still be honoured.
    """
    if interval_factor < 1:
        # A factor below one would multiply rather than divide. Treat it as
        # "no scaling" rather than raising, because this is called during
        # setup and a scheduling helper must not be able to fail a load.
        interval_factor = 1
    scaled = int(base_interval / interval_factor)
    return max(scaled, minimum_interval)


def home_is_pollable(
    module_ids: Iterable[str],
    room_ids: Iterable[str],
    disabled_ids: Container[str],
) -> bool:
    """Return whether a home has anything left worth fetching status for.

    [hardened-fork] Defect F-003.

    Two situations produce a home that is polled for ever and can never
    contribute a single entity:

    1. **A home with no modules.** A Netatmo account commonly carries homes
       created by the app - a holiday address, a home set up and never
       equipped - which hold rooms but no hardware. Upstream subscribed a
       status publisher for each one regardless.
    2. **A home whose every module and room the operator has disabled.**
       Disabling a device in Home Assistant stops its entities updating, but
       it does not stop the API call: ``async_update_status`` fetches the
       whole home, so disabling the contents changed nothing about the
       traffic. Only disabling the *home itself* did, because that id reaches
       pyatmo's ``disabled_homes_ids`` denylist - and an operator who disables
       every room in a home has expressed the same intent.

    A home with no rooms **and** no modules is not pollable. A home with rooms
    but no modules is not pollable either: a room reports nothing on its own,
    its entities come from the modules assigned to it.

    Note what this cannot do. A home where *some* rooms are disabled is still
    polled, because the API has no per-room fetch - ``async_update_status``
    returns the entire home or nothing. Disabling one room of three saves no
    traffic, and this function does not pretend otherwise.
    """
    modules = [module_id for module_id in module_ids]
    if not modules:
        return False

    if any(module_id not in disabled_ids for module_id in modules):
        return True

    # Every module is disabled. The home is still worth polling only if some
    # room survives that the operator has not also disabled - a room can carry
    # entities of its own (a thermostat setpoint lives on the room, not on the
    # valve module).
    return any(room_id not in disabled_ids for room_id in room_ids)
