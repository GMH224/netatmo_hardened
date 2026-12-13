# Release Record — 0.1.5

| Field | Value |
| --- | --- |
| **Version** | 0.1.5 |
| **Date** | 2026-12-13 |
| **Type** | Corrective and security — review of the fork's own code; minimum platform raised |
| **Domain** | `netatmo_hardened` |
| **Platform baseline** | Home Assistant **2026.12** · Python 3.14.2 · pyatmo 9.9.0 (unchanged) |
| **Predecessor** | 0.1.4 (2026-09-22) |
| **Status** | Released; tier 1 and tier 2 green on Home Assistant 2026.12.2; one deferral recorded (§6) |

---

## 1. Why this release exists

The operator asked, after a period of heightened attack activity, whether the
code written for this fork was sound. The review is in
[`AUDIT_0.1.5.md`](AUDIT_0.1.5.md). It found thirteen code defects (R-01 –
R-13) and one supply-chain exposure (S-01), and that the integration test
suite had never been executed.

## 2. Scope

| Class | Count | IDs |
| --- | --- | --- |
| Defects fixed — review | 10 | R-01 – R-10 |
| Defects fixed — found by fuzzing | 3 | R-11 – R-13 |
| Supply-chain hardening | 1 | S-01 |
| Test-harness defects fixed | 6 | audit §4 |
| Statements corrected | 5 | audit §3 |
| Deferred with reasoning | 5 | audit §6 |
| Platform baseline changes | 1 | Home Assistant 2026.9 → 2026.12 |

## 3. Behaviour an operator will notice

| Change | Effect |
| --- | --- |
| Activation notice accepted (R-01) | With push events on, camera floodlights become available and diagnostics report the webhook as registered |
| Event-type rule (R-02) | Events whose type is not lower-case snake_case are no longer published on `netatmo_hardened_event`. No genuine Netatmo type is affected |
| Sub-events (R-11) | A camera sub-event without a valid `type` no longer re-fires the parent `outdoor` event |
| Activation not republished | No `netatmo_hardened_event` of type `"None"` (it carried the account e-mail) |
| `register_webhook` action (R-06) | Fails with an explanation when push events are off |
| Diagnostics (R-09) | Ids appear as `id-1`, `id-2`, …; location details redacted |
| Weather areas (R-10) | A malformed stored area is skipped with a warning naming it |

## 4. Acceptance

| Criterion | Result |
| --- | --- |
| Every finding has a test that failed against 0.1.4 | 20 of 27 reproduction cases failed against 0.1.4; the other 7 are regression guards (`tests/integration/test_review_0_1_5.py`) |
| Tier 1 (268 tests, incl. 23 fuzz properties) | Pass, in an environment built only from `requirements/tier1.txt` |
| Tier 1 fuzzing, long profile (20,000 examples per property) | See §5 |
| Tier 2 (110 tests) on Home Assistant 2026.12.2 | 109 pass, 1 skipped (pre-existing: fixture account has no weather publisher), in an environment built only from `requirements/tier2.txt` |
| End-to-end webhook fuzzing | 6,000 randomised bodies over seeds 1–3: no error logged, no identity forged, every published event recorder-serialisable |
| No deprecation warning from this integration on 2026.12.2 | None observed |
| `ruff check`, `ruff format --check`, compile gate | Pass |
| No real account identifier in the tree | Leak check in `confidential.md` §4: clean |

## 5. Verification record

Long-profile tier 1 fuzzing (`HYPOTHESIS_PROFILE=long`, 20,000 examples per
property) is recorded in [`VERIFICATION_REPORT.md`](VERIFICATION_REPORT.md)
§0.1.5. CI repeats it weekly.

## 6. Deviations and deferrals

Netatmo's `X-Netatmo-secret` signature is not verified yet: the documentation
page could not be read during the review, and checking an unverified header
risks rejecting every genuine event. This is the remaining webhook risk
(`SECURITY.md`, residual risk) and the first item for 0.1.6. The other
deferrals are listed in the audit, §6.

## 7. Upgrade

Home Assistant 2026.12 or later is required. No configuration change is
needed. See [`MIGRATION.md`](MIGRATION.md) if an automation listens for
`netatmo_hardened_event` with a type outside lower-case snake_case.
