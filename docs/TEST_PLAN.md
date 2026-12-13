# Test Plan

**Release:** 0.1.4
**Baseline:** Home Assistant 2026.9 · Python 3.14.2 · pyatmo 9.9.0

## 1. Strategy

The suite is split into two tiers on a deliberate principle: **the logic where
a silent defect changes what the integration does must be verifiable without a
Home Assistant runtime.**

The two most damaging defects in this release — a truncated heating override
and destroyed camera sub-events — were both pure-logic faults sitting inside
code that needed a whole smart-home platform to exercise. Extracting that logic
into `helper.py` and `event_validation.py` was a design change made to make it
testable, not a cosmetic refactor.

| Tier | Location | Needs HA? | Runs on | Purpose |
| --- | --- | --- | --- | --- |
| 1 | `tests/unit/` | No | Python 3.11–3.14 | Control-path arithmetic, event snapshots, webhook ingress validation |
| 2 | `tests/integration/` | Yes | Python 3.14.2 + HA 2026.9 | Lifecycle, recovery, auth classification, triggers, entity behaviour |

## 2. Coverage map

| Defect | Objective | Tier | Test |
| --- | --- | --- | --- |
| C-1 | Override durations ≥ 24 h are not truncated | 1 | `test_override_duration_is_not_truncated` (7 durations), `test_override_duration_regression_against_old_behaviour` |
| C-2 | Event snapshots do not mutate source objects and are idempotent | 1 | `test_event_index_does_not_mutate_source_objects`, `test_event_index_is_idempotent_across_polls` |
| C-19 | Same-timestamp events both survive | 1 | `test_events_sharing_a_timestamp_are_both_kept` |
| C-21 | All valid coordinates normalise without raising | 1 | `test_coordinate_normalisation_never_raises` (10 coords), `test_coordinate_precision_rule_matches_upstream_intent` |
| C-8 | No inbound payload can raise | 1 | `test_adversarial_corpus_never_raises` (17 payloads) + 30 targeted cases |
| C-11 | Identifiers never reach the log | 1 | `test_summary_never_contains_identifier_values` |
| C-11 | Webhook URL never reaches the log | 2 | `test_webhook_url_is_never_logged` |
| C-4 | Unload and reload survive cleanup failure | 2 | `test_unload_survives_a_failing_dropwebhook` (3 error types), `test_reload_succeeds_while_the_backend_is_unreachable` |
| C-6 | Cloudhook failure is retried | 2 | `test_cloudhook_failure_is_inside_the_retry_envelope` |
| C-12 | Listeners and timers do not accumulate | 2 | `test_stop_listener_is_installed_only_once`, `test_pending_retry_is_cancelled_on_unload` |
| C-7 | Auth failures distinguished from transport failures | 2 | `test_auth_failures_are_classified` (6 statuses), `test_revoked_token_starts_reauth_not_a_reload_loop`, `test_reauth_is_started_only_once` |
| C-13 | Watchdog is bounded and escalates | 2 | `test_watchdog_stops_after_max_reloads`, `test_watchdog_counter_survives_reload` |
| C-10 | Update cycle tolerates concurrent subscription change | 2 | `test_update_survives_subscription_change_mid_cycle` |
| C-5 | Subtype triggers constrain identity and subtype | 2 | `test_subtype_filter_keeps_device_and_type_constraints`, `test_thermostat_subtype_trigger_matches_real_payload` |
| C-15 | Partial scopes degrade, no scopes is fatal | 2 | `test_partial_scopes_raise_a_repair_issue_but_still_set_up`, `test_token_with_no_usable_scope_is_fatal` |
| P0-1 | Package imports on the declared floor | CI | job `import-floor`, tier 2 HA matrix |
| C-16 | No assertions in production code | Static | `ruff check --select S101` |
| **E-001** | Token refresh never reloads; options change still refreshes | 2 | `test_token_refresh_does_not_reload`, `test_repeated_token_refresh_never_reloads`, `test_options_change_still_refreshes_public_weather`, `test_token_refresh_does_not_churn_public_weather` |
| **E-002** | Webhook registers during setup for a cloud subscriber | 2 | `test_webhook_registers_during_setup_with_active_cloud`, `test_registration_is_not_gated_on_loaded_state` |
| **E-003** | Nested members cannot alter parent identity | 1 | 9 tests in `test_identity_protection.py` |
| **E-004** | `False` never becomes success; `None` never becomes failure | 1 + 2 | `test_only_explicit_false_counts_as_command_failure` (6 cases) + 4 tier-2 tests |
| **E-006** | Normalised coordinates stay in range at every boundary | 1 | `test_normalised_coordinate_stays_in_range` (14 coords), `test_exact_maximum_is_nudged_inward` |
| **E-007** | Camera timeouts are absorbed on both media paths | 2 | `test_camera_snapshot_timeout_is_absorbed`, `test_camera_url_refresh_timeout_is_absorbed` |
| **E-009** | Control characters rejected before reaching logs | 1 | 8 cases + `test_rejected_event_type_cannot_reach_the_log_summary` |
| C-17 | No direct mapping index on device types | Static + review | `ruff`, manual |
| **E-010** | A rejection that cannot succeed stops the retry loop and raises a repair issue; a transient one keeps retrying | 1 + 2 | `test_deterministic_rejections_are_permanent` (4 statuses), `test_transient_statuses_keep_retrying` (8 statuses), `test_missing_status_keeps_retrying`, `test_throttling_overrides_a_permanent_looking_status`, `test_permanent_status_set_is_explicit` + `test_permanent_rejection_stops_retrying` (4 statuses), `test_transient_failure_still_retries`, `test_throttling_still_retries`, `test_successful_registration_clears_the_issue` |
| **E-011** | The shipped translation file is literal text, and matches the reviewed source | 1 | `test_shipped_translations_contain_no_unresolved_references`, `test_strings_and_translations_agree`, `test_user_facing_keys_have_text` (4 keys), `test_webhook_issue_text_carries_the_error_placeholder`, `test_push_events_option_step_is_translated` |
| **F-001** | Push events default to off, load cleanly without a webhook, and register when enabled | 1 + 2 | `test_push_events_default_to_disabled`, `test_option_key_is_stable`, `test_repair_issue_key_is_stable` + `test_default_entry_registers_no_webhook`, `test_entry_still_loads_and_polls_without_push`, `test_opted_in_entry_registers_a_webhook`, `test_disabling_push_reloads_and_drops_the_webhook`, `test_disabling_push_clears_a_previous_rejection_issue` |
| **F-001 / E-001** | The new reload path is reached by the push-event option only | 2 | `test_unrelated_option_change_does_not_reload` |
| **F-002** | The 1 h failure window is computed over the right interval, at its boundary, and survives a backwards clock step | 1 | `test_samples_outside_the_window_are_dropped`, `test_a_sample_exactly_on_the_boundary_is_kept`, `test_recovery_moves_the_ratio_down_over_time`, `test_a_backwards_clock_step_does_not_wipe_the_history`, `test_ratio_is_failures_over_total` (5 cases) |
| **F-002** | No evidence reports as unknown, never as 0% | 1 | `test_no_samples_is_unknown_not_zero` |
| **F-002** | Telemetry memory is bounded by construction | 1 | `test_sample_buffer_is_bounded`, `test_window_and_cap_are_independent` |
| **F-002** | Error classification is a closed vocabulary, total over any input | 1 | `test_statuses_classify` (11 codes), `test_unusable_status_is_unknown_not_a_crash` (8 inputs), `test_boolean_status_is_not_silently_an_http_code`, `test_every_classification_is_a_declared_option` |
| **F-002** | Recording can never raise into the poll path | 1 + 2 | `test_recording_a_failure_never_raises` (5 cases), `test_recording_a_success_never_raises` + `test_a_broken_recorder_cannot_break_the_poll` |
| **F-002 / C-11** | No webhook id can reach a telemetry state | 1 + 2 | `test_webhook_id_is_never_published_as_a_state`, `test_multiple_webhook_urls_are_all_redacted` + `test_webhook_id_never_reaches_a_telemetry_state` |
| **F-002 / E-009** | No control or invisible character can reach a telemetry state | 1 | `test_control_characters_are_stripped`, `test_invisible_format_characters_are_stripped` |
| **F-002** | No telemetry state can exceed Home Assistant's 255-character limit | 1 + 2 | `test_message_is_truncated_below_the_state_limit` + `test_no_telemetry_state_exceeds_the_state_length_limit` |
| **F-002** | **Telemetry sensors stay available while the API fails** | 2 | `test_telemetry_stays_available_while_the_api_fails`, `test_failure_ratio_reports_an_ongoing_outage` |
| **F-002** | The classification survives the round trip through the real fetch path | 2 | `test_error_type_is_classified_from_the_real_exception` (4 cases), `test_transport_errors_are_classified_as_network` |
| **F-002** | A recovered fault stays visible | 1 + 2 | `test_a_success_does_not_erase_the_last_error` + `test_last_error_survives_a_subsequent_success` |
| **F-004** | A high call budget cannot poll faster than the source changes; a low one can still poll slower | 1 | `test_floor_applies_when_the_rate_limit_would_poll_faster`, `test_a_lower_rate_limit_may_still_lengthen_the_interval`, `test_floor_is_ignored_when_the_scaled_interval_is_already_longer` |
| **F-004** | The weather floor stays strictly below the station's 300 s publish period | 1 | `test_weather_floor_is_below_the_station_publish_period`, `test_upstream_cadence_is_what_this_replaces` |
| **F-004** | A nonsensical interval factor cannot produce a runaway poll rate | 1 | `test_a_nonsensical_factor_cannot_produce_a_runaway_poll_rate` (3 cases) |
| **F-004** | The floor actually reaches the scheduler | 2 | `test_publisher_intervals_respect_the_floor`, `test_weather_is_not_polled_faster_than_the_station_publishes`, `test_total_call_rate_stays_clear_of_the_brake` |
| **F-003** | A home with no modules, or with everything disabled, is not polled | 1 + 2 | `test_a_home_with_no_modules_is_not_polled`, `test_a_home_whose_every_module_and_room_is_disabled_is_not_polled` + `test_a_home_with_no_modules_gets_no_publisher`, `test_a_home_with_every_device_disabled_gets_no_publisher` |
| **F-003** | A home with any enabled content is still polled in full | 1 + 2 | `test_one_enabled_module_keeps_the_home_polled`, `test_a_surviving_room_keeps_the_home_polled`, `test_disabling_some_rooms_does_not_drop_the_home` + `test_one_enabled_device_keeps_the_home_polled`, `test_an_equipped_home_is_still_polled` |
| **F-003** | Skipping a home never fails the load | 2 | `test_skipping_empty_homes_does_not_break_setup` |
| **Toolchain** | Every shipped `.py` file parses on a supported interpreter | Static | explicit compile gate over all files — `ruff check` alone was shown insufficient (`AUDIT_0.1.3.md` §5) |

## 3. Adversarial payload corpus

Applied to the ingress boundary. Expected result in every case: controlled
rejection, no exception, no partial entity mutation.

| Class | Example |
| --- | --- |
| Wrong root type | `null`, `[]`, `"x"`, `42`, `true` |
| Empty / unknown event | `{}`, `{"event_type": "bogus"}`, `{"event_type": 123}` |
| Missing mapped identifier | `{"event_type": "movement"}` |
| Wrong collection type | `{"persons": {}}`, `{"persons": "x"}` |
| Wrong member type | `{"persons": ["x"]}`, `{"persons": [null]}`, `{"persons": [123]}` |
| Unknown home | known event + random home id |
| Wrong nested type | `{"home": "not-an-object"}`, `{"subevents": "not-a-list"}` |
| Oversized collection | 5 000 members → bounded to 256; nested members published as events → bounded to 16 (0.1.5) |
| Forged internal signal (0.1.5) | `{"event_type": "None", "push_type": "webhook_activation"}` |
| Malformed event type (0.1.5) | `"Evil Type"`, `"movement\n"`, `"MOVEMENT"`, `"signal-x"`, 65+ characters |
| Remote deactivation (0.1.5) | `{"push_type": "webhook_deactivation"}` |
| Pathological body (0.1.5) | 100 000-deep nesting; 300-deep nesting; 200 KB padding; `NaN`; invalid UTF-8; truncated JSON |
| Member overriding type (0.1.5) | `{"subevents": [{"event_type": "smoke"}]}` |

### 3a. Property-based and end-to-end fuzzing (0.1.5)

The corpus above is fixed. Since 0.1.5 it is complemented by search:

* `tests/unit/test_fuzz.py` — 23 Hypothesis properties over every pure
  trust-boundary function (`event_validation`, `telemetry`, `helper`).
* `tests/integration/test_fuzz_webhook.py` — seeded random bodies through
  `/api/webhook/<id>` on a real Home Assistant, plus a property over media
  identifiers. A failure prints `FUZZ_SEED` and the iteration for replay.

| Run | Hypothesis examples per property | Webhook bodies |
| --- | ---: | ---: |
| Every push (`HYPOTHESIS_PROFILE=ci`) | 300 | 300 |
| Weekly schedule (`HYPOTHESIS_PROFILE=long`) | 20 000 | 20 000 |

The corpus originates from the supplied external audit's appendix C.5, which
was the strongest part of that report and is adopted here substantially intact.

## 4. Objectives not yet covered

Recorded so the gap is visible rather than implied. These correspond to the
external audit's NET-031 through NET-033, which were reclassified from
"defects" to test objectives because no code fault was demonstrated.

| Objective | Status |
| --- | --- |
| Event replay and out-of-order delivery determinism | Not covered — 0.2.0 |
| Sustained event-flood behaviour and event-loop latency | Not covered — needs a live harness |
| Listener/timer growth over days of real reconnect cycles | Structural test only |
| Late async completion after unload mutating a new runtime | Partially covered (C-12); no generation token |
| Full HTTP status matrix (400/409/502/503/504, TLS, DNS) | Partially covered (401/403/429/500); webhook-registration classification now covers 400/401/403/404/408/409/425/429/500/502/503/504 at tier 1 |
| Push-event path with a real public HTTPS endpoint | Not covered — the soak environment has none, so F-001's enabled branch is CI-only |
| Non-English translation files | Not covered — only `en.json` ships. A future locale must expand its own references (E-011) |
| A failure ratio observed going non-zero and back on real hardware | **Not covered.** Every F-002 failure path is exercised by fixtures only; the operator's environment has been healthy throughout. An untested indicator reading "healthy" is the same hazard as no indicator |
| A latency baseline for a real Netatmo poll | Not covered — no measurement exists, so there is no basis yet for a threshold an operator could alert on |
| The observed rate of change of **home status** | **Not covered.** `MIN_INTERVALS[HOME]` is the one floor derived from judgement rather than measurement (F-004) |
| The rate-limit brake's freeze behaviour | **Not covered — known defect, deferred.** Exceeding the hourly budget advances `next_scan` as fast as wall time, stopping polling for up to an hour rather than slowing it. See `AUDIT_0.1.4.md` §6 |
| `EVENT` publisher scheduling | **Not covered — upstream quirk.** `HOME` and `EVENT` share a signal name, so `subscribe()` returns early and `async_update_events` is never scheduled. Needs camera hardware to verify. See `AUDIT_0.1.4.md` §5 |
| Netatmo's station publish period, from the vendor | Taken from the operator and community sources; the dev portal did not render through the available tooling. The floor sits below the stated period, so a longer true period leaves the fix correct |
| Live cooling-mode payloads from real hardware | Not covered — C-14 built on the pyatmo data model |

## 5. Entry and exit criteria

**Entry:** `ruff check` and `ruff format --check` pass; the package imports on
the declared floor.

**Exit for a release:**

1. Tier 1 green on all four Python versions.
2. Tier 2 green on both HA versions in the matrix.
3. `hassfest` and HACS validation green.
4. `docs/VERIFICATION_REPORT.md` updated with the actual results.
5. Every P0 and every C-defect rated High has an executed test.

> **Neither 0.1.0 nor 0.1.1 meets exit criterion 2**, for the same reason. In
> 0.1.0 that was an accepted procedural deviation; after the external audit it
> is understood as causal — E-001 and E-002 are precisely what tier 2
> exercises. See `AUDIT_0.1.1.md` §6.
>
> **0.1.0 did not meet exit criterion 2.** It was tagged with tier 2 authored
> but unexecuted, for the reason given in `VERIFICATION_REPORT.md` §4.1. This
> is a recorded, accepted deviation — not an omission — and 0.2.0 is blocked on
> clearing it.
