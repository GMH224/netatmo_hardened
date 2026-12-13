"""Netatmo webhook registration, recovery and event ingress.

[hardened-fork] This module owns the integration's only externally reachable
surface. Three classes of defect were fixed here; see ``docs/DEFECT_REGISTER.md``
for the full traceability matrix.

* Ingress validation (C-8, C-9, C-18). Every inbound payload is normalised by
  :mod:`.event_validation` before anything downstream sees it.
* Registration recovery (C-6). The retry envelope now covers the *whole*
  registration transaction, including cloudhook creation, not just the final
  API call.
* Lifecycle (C-4, C-12). Exactly one shutdown listener and at most one pending
  retry exist per config entry, and cleanup tolerates transport failures.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any

import aiohttp
import pyatmo
from aiohttp.web import Request
from homeassistant.components import cloud
from homeassistant.components.webhook import (
    async_generate_url as webhook_generate_url,
)
from homeassistant.components.webhook import (
    async_register as webhook_register,
)
from homeassistant.components.webhook import (
    async_unregister as webhook_unregister,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_DEVICE_ID,
    ATTR_ID,
    ATTR_NAME,
    ATTR_PERSONS,
    CONF_WEBHOOK_ID,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from pyatmo.exceptions import ApiTooManyRequestError

from . import event_validation as validate
from .const import (
    ACCEPTED_CONTROL_PUSH_TYPES,
    ATTR_EVENT_TYPE,
    ATTR_FACE_URL,
    ATTR_HOME_ID,
    ATTR_IS_KNOWN,
    CONF_CLOUDHOOK_URL,
    DEFAULT_PERSON,
    DOMAIN,
    EVENT_ID_MAP,
    EVENT_TYPE_OUTDOOR,
    EVENT_TYPE_THERM_MODE,
    ISSUE_WEBHOOK_REJECTED,
    NETATMO_EVENT,
    SIGNAL_WEBHOOK_CONTROL,
    WEBHOOK_DEACTIVATION,
    WEBHOOK_PUSH_TYPE,
)
from .coordinator import NetatmoConfigEntry, NetatmoDataHandler
from .helper import bounded_retry_delay, webhook_failure_is_permanent
from .telemetry import redact_error_message

_LOGGER = logging.getLogger(__name__)

# Event types that are dispatched in their own right *and* may carry nested
# sub-events.
#
# [hardened-fork] Upstream mapped both of these to the empty string, so the
# nested loop read ``data.get("", [])`` and was unconditionally empty. The
# outdoor camera's animal / human / vehicle device triggers are only ever
# delivered as sub-events of an ``outdoor`` event, which meant those three
# documented triggers could never fire at all. ``therm_mode`` genuinely has no
# sub-events, so it is dispatched without a nested walk (defect C-18).
PARENT_EVENT_TYPES = (EVENT_TYPE_OUTDOOR, EVENT_TYPE_THERM_MODE)
SUBEVENT_COLLECTION = {EVENT_TYPE_OUTDOOR: "subevents"}

# [hardened-fork] Registration retry schedule. Upstream gave up permanently
# after a single ApiError - a transient network blip or a 429 required a manual
# "Reload" to recover. We retry with backoff and keep retrying indefinitely at
# the final interval, so the webhook self-heals without the user intervening.
WEBHOOK_RETRY_DELAYS = [30, 120, 600, 900]

# Delay before re-registering after a Home Assistant Cloud disconnect.
CLOUD_REREGISTER_DELAY = 30

# Length limit for a webhook error quoted in a log line or repair issue.
MAX_LOGGED_ERROR_LENGTH = 500

# Failures that justify another attempt. Upstream caught only ``pyatmo.ApiError``
# and ``TimeoutError``, and only around the final API call, so a transport-level
# failure or a cloudhook outage escaped the recovery path entirely (defect C-6).
RECOVERABLE_ERRORS: tuple[type[Exception], ...] = (
    pyatmo.ApiError,
    TimeoutError,
    aiohttp.ClientError,
    cloud.CloudNotAvailable,
)


async def async_handle_webhook(
    hass: HomeAssistant, webhook_id: str, request: Request
) -> None:
    """Handle an inbound Netatmo webhook callback.

    This runs on attacker-reachable input. Nothing below may raise on a
    malformed body: the contract is "drop the event, log once, return".
    """
    entry = next(
        (
            entry
            for entry in hass.config_entries.async_loaded_entries(DOMAIN)
            if entry.data.get(CONF_WEBHOOK_ID) == webhook_id
        ),
        None,
    )
    if entry is None:
        return
    data_handler = entry.runtime_data

    # [hardened-fork] R-04. The body is decoded here, under explicit bounds,
    # rather than by ``request.json()``: a declared length over the limit is
    # refused before reading, and the decoder never raises (see
    # validate.parse_body). Home Assistant Cloud delivers cloudhooks as a
    # MockRequest, which offers ``text()`` but not every StreamReader method,
    # so nothing beyond ``content_length`` and ``text()`` is relied on.
    declared = getattr(request, "content_length", None)
    if isinstance(declared, int) and declared > validate.MAX_BODY_CHARACTERS * 4:
        _discard(data_handler, "body too large")
        return
    try:
        text = await request.text()
    except ValueError, aiohttp.ClientError:
        # UnicodeDecodeError is a ValueError.
        _discard(data_handler, "body is not text")
        return

    data, reason = validate.parse_body(text)
    if data is None:
        _discard(data_handler, reason or "unreadable")
        return

    # [hardened-fork] R-01. Netatmo's own control messages - "webhook
    # activated", "camera reconnected" - carry no event_type. 0.1.4 dropped
    # them with every other type-less payload, so the webhook was never
    # marked active. They go to the coordinator on a signal of their own,
    # with nothing but the push type: the activation notice carries the
    # account e-mail address, which upstream republished on the event bus.
    if (
        push_type := validate.control_message(data, ACCEPTED_CONTROL_PUSH_TYPES)
    ) is not None:
        _LOGGER.debug("Netatmo webhook control message: %s", push_type)
        async_dispatcher_send(
            hass,
            SIGNAL_WEBHOOK_CONTROL,
            {"type": None, "data": {WEBHOOK_PUSH_TYPE: push_type}},
        )
        return

    event_name = validate.event_type(data, ATTR_EVENT_TYPE)
    if event_name is None:
        # Upstream defaulted this to the string "None", which collided with the
        # coordinator's own activation signal and reached a bare
        # ``event["data"]["push_type"]`` lookup (defect C-8). Since 0.1.5 the
        # type must also be well-formed (R-02), so "None" itself is refused.
        _LOGGER.debug("Discarding Netatmo webhook event without a valid type")
        return

    _LOGGER.debug("Netatmo webhook: %s", validate.redacted_summary(data, event_name))

    if event_name in PARENT_EVENT_TYPES:
        async_send_event(data_handler, event_name, data)

        collection_key = SUBEVENT_COLLECTION.get(event_name)
        if collection_key is not None:
            for subevent in validate.mapping_members(
                data.get(collection_key), limit=validate.MAX_FANOUT
            ):
                # Identity comes from the parent envelope only; see
                # validate.merge_subevent for why (defect E-003).
                async_evaluate_event(
                    data_handler,
                    validate.merge_subevent(data, subevent, collection_key),
                )
        return

    async_evaluate_event(data_handler, data)


def _discard(data_handler: NetatmoDataHandler, reason: str) -> None:
    """Log a discarded webhook body: once as a warning per reason, then quietly.

    [hardened-fork] R-04. Whoever holds the webhook id can send malformed
    bodies at any rate. A warning per request would let them fill the log and
    bury everything else in it; no warning at all would hide the attempt from
    the operator. The first occurrence of each reason is a warning, repeats
    are debug, and the set resets with the integration.
    """
    if reason in data_handler.webhook_discards_logged:
        _LOGGER.debug("Discarding Netatmo webhook: %s", reason)
        return
    data_handler.webhook_discards_logged.add(reason)
    _LOGGER.warning(
        "Discarding Netatmo webhook: %s (further occurrences are logged at "
        "debug level)",
        reason,
    )


def async_evaluate_event(
    data_handler: NetatmoDataHandler, event_data: dict[str, Any]
) -> None:
    """Evaluate a single validated event from the webhook."""
    event_name = validate.event_type(event_data, ATTR_EVENT_TYPE)
    if event_name is None:
        return

    if event_name != "person":
        async_send_event(data_handler, event_name, event_data)
        return

    # Person events fan out to one dispatch per recognised person. Upstream
    # iterated ``event_data.get(ATTR_PERSONS, {})`` - note the mapping default,
    # which yields *keys* when a dict arrives - and then indexed
    # ``data_handler.persons[event_data[ATTR_HOME_ID]]`` without checking that
    # the home was known (defect C-8, external finding SEC-003).
    if not validate.is_known_home(event_data, ATTR_HOME_ID, data_handler.persons):
        _LOGGER.debug("Discarding person event for an unknown home")
        return

    home_persons = data_handler.persons[event_data[ATTR_HOME_ID]]

    for person in validate.mapping_members(
        event_data.get(ATTR_PERSONS), limit=validate.MAX_FANOUT
    ):
        person_id = validate.identifier(person, ATTR_ID)
        if person_id is None:
            # [hardened-fork] A person event without a person is not a person
            # event. Validating the id and then dispatching anyway neutralised
            # the check: the resulting Home Assistant event still carried a
            # real event type and device id, so an automation keyed on those
            # rather than on the person would fire on malformed data
            # (defect E-005).
            _LOGGER.debug("Discarding person event member without an id")
            continue

        person_event_data = dict(event_data)
        person_event_data[ATTR_ID] = person_id
        person_event_data[ATTR_NAME] = home_persons.get(person_id, DEFAULT_PERSON)
        person_event_data[ATTR_IS_KNOWN] = person.get(ATTR_IS_KNOWN)
        person_event_data[ATTR_FACE_URL] = person.get(ATTR_FACE_URL)

        async_send_event(data_handler, event_name, person_event_data)


def async_send_event(
    data_handler: NetatmoDataHandler, event_name: str, data: dict[str, Any]
) -> None:
    """Dispatch a validated event to entities and onto the Home Assistant bus."""
    hass = data_handler.hass
    _LOGGER.debug("Dispatching %s", validate.redacted_summary(data, event_name))

    async_dispatcher_send(
        hass,
        f"signal-{DOMAIN}-webhook-{event_name}",
        {"type": event_name, "data": data},
    )

    event_data: dict[str, Any] = {"type": event_name, "data": data}

    netatmo_id = validate.device_id_for_event(data, event_name, EVENT_ID_MAP)
    if netatmo_id is not None:
        event_data[ATTR_DEVICE_ID] = data_handler.device_ids.get(netatmo_id)

    hass.bus.async_fire(event_type=NETATMO_EVENT, event_data=event_data)


async def async_cloudhook_generate_url(
    hass: HomeAssistant, entry: NetatmoConfigEntry
) -> str:
    """Generate the full URL for a webhook_id."""
    if CONF_CLOUDHOOK_URL not in entry.data:
        webhook_url = await cloud.async_create_cloudhook(
            hass, entry.data[CONF_WEBHOOK_ID]
        )
        data = {**entry.data, CONF_CLOUDHOOK_URL: webhook_url}
        hass.config_entries.async_update_entry(entry, data=data)
        return webhook_url
    return str(entry.data[CONF_CLOUDHOOK_URL])


async def async_unregister_webhook(
    hass: HomeAssistant, entry: NetatmoConfigEntry
) -> None:
    """Unregister the webhook locally and from the Netatmo backend.

    Cleanup is best-effort and must never raise: this runs from config entry
    unload, and an exception here aborts the unload, which in turn makes every
    subsequent reload fail - including the coordinator's own stale-data
    watchdog, which fires for exactly the network conditions that cause it
    (defect C-4).
    """
    if CONF_WEBHOOK_ID not in entry.data:
        return

    _LOGGER.debug("Unregistering Netatmo webhook")
    async_cancel_webhook_retry(entry)

    async_dispatcher_send(
        hass,
        SIGNAL_WEBHOOK_CONTROL,
        {"type": None, "data": {WEBHOOK_PUSH_TYPE: WEBHOOK_DEACTIVATION}},
    )
    webhook_unregister(hass, entry.data[CONF_WEBHOOK_ID])

    try:
        await entry.runtime_data.auth.async_dropwebhook()
    except RECOVERABLE_ERRORS as err:
        # The remote registration may survive; Netatmo replaces it on the next
        # successful addwebhook, so a failure here is recorded and tolerated.
        _LOGGER.debug(
            "Could not drop the Netatmo webhook: %s", redacted_error(err, entry)
        )


def async_cancel_webhook_retry(entry: NetatmoConfigEntry) -> None:
    """Cancel any pending registration retry for this entry."""
    data_handler = entry.runtime_data
    if data_handler.webhook_retry_cancel is not None:
        data_handler.webhook_retry_cancel()
        data_handler.webhook_retry_cancel = None


async def async_register_webhook(
    hass: HomeAssistant, entry: NetatmoConfigEntry, _retry: int = 0
) -> None:
    """Register the webhook with the Netatmo backend, retrying on failure.

    The entire transaction is inside the retry envelope - webhook id creation,
    cloudhook URL generation, local registration and the backend call. Upstream
    retried only the last of those, so a transient cloudhook failure bypassed
    the recovery this fork exists to provide (defect C-6).
    """
    # [hardened-fork] Deliberately NOT gated on ConfigEntryState.LOADED.
    #
    # 0.1.0 had such a guard here, which broke the only startup path that
    # registers a webhook for a Home Assistant Cloud subscriber:
    # async_setup_entry() awaits this function directly, and at that moment the
    # entry is still SETUP_IN_PROGRESS, so the guard returned before
    # registering anything. manage_cloudhook only fires on a *change* of cloud
    # connection state, so a subscriber whose cloud stayed connected never got
    # a webhook at all for the lifetime of that runtime - silently, which is
    # the exact failure this fork exists to prevent (defect E-002).
    #
    # The lifecycle protection that actually matters lives elsewhere and is
    # unaffected: the scheduled retry checks LOADED before re-entering (a retry
    # firing later genuinely must not act on a dead entry), and unload cancels
    # any pending retry outright.
    data_handler = entry.runtime_data
    async_cancel_webhook_retry(entry)

    if CONF_WEBHOOK_ID not in entry.data:
        data = {**entry.data, CONF_WEBHOOK_ID: secrets.token_hex()}
        hass.config_entries.async_update_entry(entry, data=data)

    webhook_id = entry.data[CONF_WEBHOOK_ID]
    registered_locally = False

    try:
        if cloud.async_active_subscription(hass):
            webhook_url = await async_cloudhook_generate_url(hass, entry)
        else:
            webhook_url = webhook_generate_url(hass, webhook_id)

        if entry.data[
            "auth_implementation"
        ] == cloud.DOMAIN and not webhook_url.startswith("https://"):
            _LOGGER.warning(
                "Webhook not registered - https and port 443 are required "
                "to register the webhook"
            )
            return

        # [hardened-fork] R-03. Home Assistant does NOT replace a handler on
        # re-registration: ``webhook.async_register`` raises
        # ``ValueError("Handler is already defined!")`` for an id it already
        # has. 0.1.4 assumed the opposite, so every second registration - a
        # cloud reconnect, the deprecated register action, a retry after a
        # partial success - raised. Unregistering first is a no-op when the
        # id is absent, which makes registration idempotent.
        webhook_unregister(hass, webhook_id)
        webhook_register(hass, DOMAIN, "Netatmo", webhook_id, async_handle_webhook)
        registered_locally = True

        await data_handler.auth.async_addwebhook(webhook_url)

    except RECOVERABLE_ERRORS as err:
        if registered_locally:
            webhook_unregister(hass, webhook_id)

        # [hardened-fork] Not every failure is worth another attempt (E-010).
        #
        # Netatmo answers `400 - invalid webhook url (WH006)` when the URL is
        # not a publicly reachable HTTPS endpoint on port 443. That is a
        # property of the deployment, not a passing condition: retrying it
        # every fifteen minutes for ever is useless API traffic against a
        # rate-limited account and a warning in the log for ever. Tell the
        # operator what to change and stop.
        throttled = isinstance(err, (pyatmo.ApiThrottlingError, ApiTooManyRequestError))
        if webhook_failure_is_permanent(
            getattr(err, "status", None), throttled=throttled
        ):
            # [hardened-fork] R-05. Errors here quote the URL being registered,
            # which contains the webhook id - a bearer credential.
            safe_error = redacted_error(err, entry)
            _LOGGER.error(
                "Netatmo rejected the webhook registration and retrying cannot "
                "help: %s. Push events are unavailable until this is resolved; "
                "polling is unaffected",
                safe_error,
            )
            ir.async_create_issue(
                hass,
                DOMAIN,
                f"{ISSUE_WEBHOOK_REJECTED}_{entry.entry_id}",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_WEBHOOK_REJECTED,
                translation_placeholders={"error": safe_error},
            )
            return

        delay = _retry_delay(err, _retry)
        _LOGGER.warning(
            "Netatmo webhook registration failed (%s). Retrying in %s seconds "
            "(attempt %s)",
            redacted_error(err, entry),
            delay,
            _retry + 1,
        )
        async_schedule_registration(hass, entry, delay, attempt=_retry + 1)
        return

    # [hardened-fork] The webhook URL contains the webhook id, which Home
    # Assistant documents as equivalent to a password. Upstream logged the full
    # URL at debug level, putting a bearer credential into log files, backups
    # and bug reports (defect C-11, external finding SEC-001).
    _LOGGER.debug("Netatmo webhook registered (id=<redacted>)")
    ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_WEBHOOK_REJECTED}_{entry.entry_id}")

    async_install_stop_listener(hass, entry)


def _retry_delay(err: Exception, attempt: int) -> float:
    """Return the delay before the next attempt, honouring server backoff.

    [hardened-fork] R-07. A server-supplied ``retry_after`` is clamped; 0.1.4
    trusted it as given, so a tiny value meant a tight loop and a huge one
    meant push events never came back.
    """
    return bounded_retry_delay(
        getattr(err, "retry_after", None), attempt, WEBHOOK_RETRY_DELAYS
    )


def redacted_error(err: Any, entry: NetatmoConfigEntry) -> str:
    """Return ``err`` as text safe to log or show, with webhook secrets removed."""
    return redact_error_message(
        err,
        MAX_LOGGED_ERROR_LENGTH,
        secrets=(
            entry.data.get(CONF_WEBHOOK_ID),
            entry.data.get(CONF_CLOUDHOOK_URL),
        ),
    )


def async_schedule_registration(
    hass: HomeAssistant, entry: NetatmoConfigEntry, delay: float, attempt: int = 0
) -> None:
    """Register the webhook after ``delay`` seconds, replacing any pending attempt.

    Exactly one pending registration exists per entry, in
    ``webhook_retry_cancel``. Upstream pushed every cancel handle onto
    ``entry.async_on_unload``, which never prunes, so an entry that retried
    for days accumulated thousands of them (C-12). 0.1.4 fixed that for
    retries but not for the cloud-disconnect path in ``__init__.py``, which
    still appended one handle per disconnect and never cancelled the timer on
    reconnect (R-03). Both paths now share this slot: a reconnect, a manual
    registration and unload all cancel it through ``async_register_webhook``
    / ``async_unregister_webhook``.
    """
    data_handler = entry.runtime_data
    async_cancel_webhook_retry(entry)

    async def _register(_now: Any = None) -> None:
        data_handler.webhook_retry_cancel = None
        if entry.state is not ConfigEntryState.LOADED:
            return
        await async_register_webhook(hass, entry, _retry=attempt)

    data_handler.webhook_retry_cancel = async_call_later(hass, delay, _register)


def async_install_stop_listener(hass: HomeAssistant, entry: NetatmoConfigEntry) -> None:
    """Install the shutdown unregister hook exactly once per config entry.

    Upstream added a fresh ``EVENT_HOMEASSISTANT_STOP`` listener on every
    successful registration. ``manage_cloudhook`` re-registers on each cloud
    reconnect, so a long-lived instance accumulated one listener per reconnect
    and fired that many duplicate ``async_dropwebhook()`` calls at shutdown
    (defect C-12).
    """
    data_handler = entry.runtime_data
    if data_handler.webhook_stop_listener is not None:
        return

    async def _handle_stop(_: Event) -> None:
        await async_unregister_webhook(hass, entry)

    data_handler.webhook_stop_listener = hass.bus.async_listen_once(
        EVENT_HOMEASSISTANT_STOP, _handle_stop
    )


def async_remove_stop_listener(entry: NetatmoConfigEntry) -> None:
    """Remove the shutdown hook, if one is installed."""
    data_handler = entry.runtime_data
    if data_handler.webhook_stop_listener is not None:
        data_handler.webhook_stop_listener()
        data_handler.webhook_stop_listener = None
