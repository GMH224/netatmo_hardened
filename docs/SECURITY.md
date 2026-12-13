# Security Policy

**Release:** 0.1.5 · Revised after the 0.1.5 review ([`AUDIT_0.1.5.md`](AUDIT_0.1.5.md)), which found that this document claimed an event-type allowlist the code did not have (R-02). Every control below is now covered by a test that failed before its fix, and the webhook boundary is fuzzed on every push. The push-event option (F-001) only decides whether the webhook ingress boundary is wired up at all; disabling push removes an ingress surface, and since 0.1.5 no action can re-open it (R-06).

## Reporting a vulnerability

Report suspected vulnerabilities privately through the repository's GitHub
Security Advisories, not as a public issue. Include the Home Assistant version,
the integration version, and a minimal reproduction where possible.

## Trust boundaries

This integration has three boundaries where data crosses from a less trusted
domain into Home Assistant state.

### 1. The webhook endpoint — the primary boundary

Home Assistant authenticates webhook routes on **possession of the webhook id
alone**; the platform documents that id as equivalent to a password. There is
no signature, nonce or replay protection in Netatmo's webhook protocol, so
anyone who learns the id can post arbitrary payloads to it.

**Controls:**

| Control | Implementation |
| --- | --- |
| Id entropy | `secrets.token_hex()` — 128 bits; blind guessing is impractical |
| Id confidentiality | The webhook URL is **never logged** (C-11); every webhook error is redacted before it reaches a log line, a repair issue or an entity state — including Home Assistant Cloud addresses and any value known to be secret (R-05) |
| Body bounds | ≤ 64 KiB, ≤ 10 levels deep, decoded by a parser that never raises; `NaN`/`Infinity` refused (R-04) |
| Payload shape | Root must be a JSON object; non-objects dropped |
| Event-type rule | Must match `[a-z][a-z0-9_]{0,63}` — a *shape* rule, deliberately not an exhaustive list: the smoke and CO detectors send types this integration has no constant for, and an allowlist would silently drop safety alarms. Nothing matching it can name an internal signal (R-02) |
| Control messages | Netatmo's type-less notices (webhook activated, camera reconnected) are recognised only with **no** `event_type` and an accepted push type, and reach the coordinator on a signal no payload can name, carrying only the push type. Deactivation is never accepted remotely (R-01) |
| Field validation | Identifiers type- and length-checked, control characters rejected, before use as dict keys |
| Home identity | Events naming an unknown home are dropped |
| Identity of nested members | Home, device, camera, room, module and user ids come from the parent envelope only; a member names its type with `type` and nothing else (E-003, R-11) |
| Fan-out bounds | At most 16 nested members per request become events (`MAX_FANOUT`); 256 for other collections |
| Log hygiene | Payloads never logged in full; shape summary only. Each discard reason is a warning once per runtime, then debug, so a sender cannot flood the log (R-04) |

**Residual risk, stated explicitly.** Possession of the webhook id still allows
an attacker to inject *well-formed* Netatmo events, which Home Assistant
automations will act on. Validation cannot fix this. Netatmo is understood to
sign each delivery (an `X-Netatmo-secret` HMAC of the body with the app's
client secret); verifying it would close this gap, and is deferred until the
header is confirmed on a live delivery (`AUDIT_0.1.5.md` §6). Until then, treat
the webhook id as a credential: do not paste logs containing it into issues,
and rotate the config entry if you believe it has been exposed.

### 2. The Netatmo API

Responses are consumed through pyatmo. The integration does not construct URLs
from user input. Media URLs originate from Netatmo and are passed to the media
player; a compromised upstream could in principle return a hostile URL, which
is noted as an unverified risk rather than claimed as safe.

### 3. OAuth credentials

Tokens are held by Home Assistant's OAuth2 helper and never logged. Diagnostics
redact `access_token`, `refresh_token`, `webhook_id`, `cloudhook_url`,
coordinates, and since 0.1.5 every location and account detail (city, country,
altitude, time zone, e-mail, weather-area names). Home, module, room and person
ids are replaced by stable pseudonyms (`id-1`, `id-2`, …), so a report still
shows which module is bridged by which station without revealing either (R-09).
Since 0.1.0 a 401/403 starts a reauthentication flow rather than
being retried indefinitely (defect C-7).

## Security-relevant fixes in 0.1.0

| Defect | Issue |
| --- | --- |
| C-11 | Full webhook URL — a bearer credential — written to debug logs |
| C-11 | Complete webhook payloads logged, including identity metadata and signed face/snapshot URLs |
| C-8 | Malformed payloads raised unhandled exceptions inside the event loop |
| C-9 | Entity handlers re-parsed unvalidated payloads |
| C-15 | Partially authorized tokens accepted silently |

## Non-goals

This integration talks to a vendor cloud over the public internet. It is not
suitable as a safety-instrumented function, and no claim of IEC 62443, 61511 or
61508 conformance is made anywhere in this repository. The documentation set
follows ICS-style change-control and traceability practice; that is a
development-quality claim, not a certification.

## Build and release supply chain (0.1.5)

The repository's own automation is a trust boundary too: a workflow runs
third-party code with this repository's token.

| Control | Implementation |
| --- | --- |
| Token scope | `permissions: contents: read` on every workflow |
| Third-party actions | Pinned to full commit SHAs, never a branch or tag; Dependabot proposes updates as reviewable pull requests |
| Checkout | `persist-credentials: false`, so the token is not left in `.git/config` for later steps |
| Python dependencies | Installed from hash-locked files (`requirements/*.txt`, `pip --require-hashes`) |
| Releases | GitHub's own source archive; no build step, no uploaded asset |

