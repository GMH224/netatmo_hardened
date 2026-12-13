# Audit — 0.1.5

**Release:** 0.1.5 · **Date:** 2026-12-13
**Baseline:** Home Assistant **2026.12.2**, Python **3.14.6**, pyatmo **9.9.0**
**Method:** line-by-line security review of the code written for this fork,
then a test written for each finding *before* its fix (each failed against
0.1.4), then property-based fuzzing of every trust-boundary function and of
the assembled webhook path through Home Assistant's real HTTP stack.

---

## 1. Why this audit exists

The operator asked whether the code written for this fork was sound, given a
period of heightened attack activity. The previous four audits checked the
code against *our own description* of Netatmo and Home Assistant. This one
checked it against what those platforms actually do — their own test data,
their source, and operator logs — and that is where every significant
finding came from.

Two process findings frame the rest:

* **The tier 2 suite had never been executed.** Its own docstrings said so
  ("have not been executed in the authoring environment"). On first execution
  against Home Assistant 2026.12.2, 50 of 77 tests failed — almost all from
  test-harness defects (§4), but five of them were finding R-03, which the
  suite had been written to catch and never ran.
* **Tests encoded assumptions, not behaviour.** A unit test asserted that a
  payload without `event_type` is a bug. Netatmo's own activation notice has
  no `event_type`. The test passed; the feature was broken (R-01).

## 2. Findings

| ID | Severity | Area | Finding | Introduced |
| --- | --- | --- | --- | --- |
| R-01 | **High** | Webhook | Netatmo's activation and camera-reconnect notices carry no `event_type`; C-8 dropped every such payload, so the webhook was never marked active and the camera floodlight was permanently unavailable | 0.1.0 (C-8 fix) |
| R-02 | **Medium-High** | Webhook / security | No event-type validation beyond "is a string": `event_type: "None"` reached the coordinator's private activation handler; arbitrary names reached the dispatcher and the event bus. `SECURITY.md` claimed an allowlist that did not exist | upstream; mis-documented 0.1.0 |
| R-03 | **Medium** | Webhook lifecycle | Code assumed re-registering a webhook id replaces the handler; Home Assistant raises `ValueError("Handler is already defined!")`. The cloud-disconnect path scheduled an uncancellable re-registration and leaked one unload handle per disconnect | 0.1.0 (comment), upstream (timer) |
| R-04 | **Medium** | Webhook | Bodies unbounded in size and depth; everything accepted is published on the bus and written by the recorder. A 300-deep payload passes the JSON parser and breaks the recorder's encoder. Discard warnings unbounded (log flooding) | upstream |
| R-05 | **Medium** | Secrets | Error redaction recognised only `/api/webhook/`; a Home Assistant Cloud address (`hooks.nabu.casa/<token>`) passed through. Registration errors were logged and shown in a repair issue unredacted | 0.1.3 (redaction), 0.1.2 (issue) |
| R-06 | Low-Medium | Security control | The deprecated `register_webhook` action registered a webhook even with push events turned off | 0.1.2 |
| R-07 | Low | Webhook | Server-supplied `retry_after` trusted unbounded (tiny = tight loop; huge = never) | 0.1.1 |
| R-08 | Low | Compatibility | Code relied on 2026.10 OAuth-helper behaviour while declaring and testing 2026.9 | 0.1.4 |
| R-09 | Low | Privacy | Diagnostics exposed home / module / room ids, city, country, altitude, time zone and weather-area names | upstream |
| R-10 | **Medium** | Availability | One malformed stored weather area raised inside sensor-platform setup and took down **every** sensor | upstream |
| R-11 | Low | Webhook | *(fuzzing)* A nested member could set its own `event_type` past the `type` check; a member without a valid `type` re-fired the parent event | 0.1.1 (E-003) |
| R-12 | Low | Media | *(fuzzing)* Two camera events with an empty id overwrote each other; the collision suffix was itself unchecked | 0.1.0 (C-19) |
| R-13 | Low | Media | *(fuzzing)* Media identifiers `/` and `/events` raised a raw `ValueError` instead of "not found" | 0.1.0 (C-20) |
| S-01 | **Medium** | Supply chain | CI ran `hassfest@master` and `hacs/action@main` (mutable, weekly on a schedule) with default token permissions; tags not pinned; Python dependencies not hash-locked | 0.1.0 |

### R-01 — evidence

Netatmo's activation notice, as Home Assistant's own Netatmo tests define it
(`FAKE_WEBHOOK_ACTIVATION = {"push_type": "webhook_activation"}`) and as
operator debug logs show it:

```
{'user_id': '…', 'user': {'id': '…', 'email': '…'}, 'push_type': 'webhook_activation'}
```

and the camera-reconnect notice: `{"push_type": "NACamera-connection"}`.
Upstream defaulted the missing type to the string `"None"` *deliberately*, to
reach the coordinator. The C-8 docstring called this a "collision"; it was the
mechanism. Fix: such payloads are recognised as **control messages** only when
they have no `event_type` at all and name an accepted push type
(`webhook_activation`, camera connection). They reach the coordinator on a
dedicated signal, carrying only the push type — the account e-mail address
that upstream republished on the event bus is no longer forwarded.
Deactivation is not accepted remotely.

### R-02 — why a shape rule and not an allowlist

The smoke and CO detectors send event types (`smoke`, `sound_test`,
`co_detected`, …) that this integration has no constant for, and operators
automate on them. An exact allowlist would have silently disabled safety
alarms. Event types must now match `[a-z][a-z0-9_]{0,63}`: every type Netatmo
is known to send fits, and nothing that could name an internal signal does
(`None`, hyphens, whitespace, upper case).

### R-03 — evidence

`homeassistant/components/webhook/__init__.py`:
`if webhook_id in handlers: raise ValueError("Handler is already defined!")`.
`async_unregister` is a no-op for an unknown id, so unregister-then-register
is idempotent. The cloud re-registration now shares the entry's single retry
slot, which a reconnect, a manual registration and unload all cancel.

## 3. Corrections to earlier statements

| Earlier statement | Correction |
| --- | --- |
| Review (pre-fix): "a deeply nested JSON body raises `RecursionError` past the handler" | **True for Python's `json`, false in Home Assistant.** Home Assistant parses `request.json()` with orjson, which rejects depth > 1024 with a clean `ValueError`. 0.1.5 now decodes the body itself (to bound it), so it catches `RecursionError` too. The guard test is kept |
| `SECURITY.md` (0.1.0–0.1.4): "Unknown or absent event types dropped" | False; see R-02 |
| `AUDIT_0.1.3.md` §5: ruff "corrupted" `except (A, B):` into "the Python 2 form" | `except A, B:` is valid Python 3.14 (PEP 758). It only failed on the 3.11–3.13 CI jobs, which never matched the supported platform and are removed |
| `webhook.py` (0.1.0–0.1.4): "Re-registering the same id replaces the handler" | False; see R-03 |
| `COMPATIBILITY.md`, `README.md`: "CI tests 2026.9.0 and 2026.9.3" | The tier 2 suite could not have passed as written (§4) |

## 4. Test-harness defects found by first execution

| Defect | Effect | Fix |
| --- | --- | --- |
| No HTTPS external URL configured | Every registration test exercised the "HTTPS required" refusal instead of registration | `external_https_url` fixture |
| OAuth implementation `cloud` unresolvable in tests | Since 2026.12 setup fails as an auth error before any behaviour runs | `mock_oauth_implementation` fixture |
| `register_public_weather_area` mocked as a no-op | Public sensors raised `KeyError` in their constructor | Mock now behaves as pyatmo |
| Weather areas given as `{}` | A shape the options flow can never produce | Realistic area |
| Retry count assumed setup never registered | True only because setup silently failed to | Count relative to setup |
| Harness 0.13.375 targets HA 2026.10.4 | Cannot load on 2026.12 (`httpx` alias order; a moved helper) | `tests/integration/run_tier2.py` launcher |

## 5. Fuzzing

* **Tier 1** — 23 Hypothesis properties over `event_validation`, `telemetry`
  and `helper`: totality (never raises), bounds, round-tripping, "no secret
  survives redaction", "no nested member changes identity", "pseudonyms
  preserve equality", "no event is lost". 300 examples each per push; 20,000
  each on the weekly schedule.
* **Tier 2** — seeded random bodies (valid Netatmo shapes, hostile members,
  deep and oversized bodies, binary, truncated JSON) through
  `/api/webhook/<id>`: always 200, nothing logged at ERROR, every published
  event well-formed and recorder-serialisable, identity never forged, the
  active flag only set by a genuine activation notice. Self-checks that both
  outcomes (published and rejected) occurred. 300 bodies per push, 20,000
  weekly; 6,000 bodies over three seeds at release.
* Fuzzing found R-11, R-12, R-13 and two over-narrow cases in the new URL
  redaction (a scheme glued to preceding text; a query string directly after
  the host), fixed before release.

## 6. Deferred, with reasoning

| Item | Why deferred |
| --- | --- |
| Verify Netatmo's `X-Netatmo-secret` HMAC signature | The strongest fix for the residual risk in `SECURITY.md`, but Netatmo's current documentation page could not be read during this audit; implementing a check against an unverified header risks rejecting every genuine event. Next release, after confirming the header on a live delivery |
| Per-source rate limit on webhook events | Bounded per request (size, depth, fan-out ≤ 16), not per second. Signature verification removes the need |
| `PARALLEL_UPDATES = 1` on command platforms | Behavioural trade-off (scenes slower); needs an operator test |
| Strict typing (mypy) | Tracked in `quality_scale.yaml`; no defect found that typing would have caught first |
| 2026.10–2026.12 deprecation sweep | Not repeated; the evidence for 2026.12 is the full suite passing on 2026.12.2 with no deprecation warnings from this integration |
