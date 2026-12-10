# Appendix: historical regression disposition

Local assertion review against the standalone design, not a historical suite pass or a release certificate. There are 107 methods in eight files (16 + 9 + 15 + 18 + 1 + 20 + 5 + 23). Each first-column entry is the exact method name **after `test_`**. Destinations use the same abbreviation. `—` means deliberately not ported, with the reason in that row; it does not mean the old assertion ran or passed. A replacement covers the stated invariant, not the retired interface. No historical live execution is claimed.

### Named destination key (`tests/`)

| Key | File and method (prepend `test_` to the method) |
|---|---|
| M | test_runner_transfer.py / admission_matrix_overflow_and_exact_terminal_reuse |
| G | test_runner_transfer.py / capacity_feedback_isolation_and_quota_not_slots |
| K | test_runner_transfer.py / process_death_across_dispatch_checkpoints |
| N | test_runner_transfer.py / nonterminal_observations_never_cancel_or_release |
| D | test_runner_transfer.py / staged_source_and_manifest_drift_never_dispatch |
| H | test_runner_transfer.py / historical_fixture_measures_six_not_seven_running |
| P | test_runner_acceptance.py / mixed_saturation_and_restart |
| F | test_runner_inputs.py / original_snapshot_and_canonical_identity |
| I | test_runner_inputs.py / invalid_submission_inputs |
| Q | test_runner_cli.py / report_partial_and_cached_last_good |
| V | test_runner_cli.py / report_ref_only_and_timestamp_provenance |
| C | test_runner_cli.py / cached_restart_slots_and_status_by_key |
| B | test_runner_cli.py / half_open_history_and_accepted_ever_overlap |
| Z | test_runner_cli.py / submission_reason_and_exit_match_stored_receipt |
| U | test_runner_cli.py / pause_and_resume_are_pool_scoped |
| J | test_runner_operations.py / interrupted_save_and_offline_replay |
| A | test_runner_operations.py / identical_accepted_intents_and_read_failure |
| E | test_runner_store.py / limits_and_installation_identity |
| L | test_runner_store.py / long_retry_after_and_stale_observation |
| S | test_runner_store.py / replay_conflict_and_ambiguity |
| T | test_runner_store.py / new_rejection_beats_stale_success_and_terminal_permits_trial |
| X | test_runner_store.py / guarded_resolution_and_live_evidence_restores_hold |
| O | test_adapter.py / no_ambient_or_fallback |
| Y | test_adapter.py / public_gpu_notebook_bound_to_verified_token |
| W | test_adapter.py / recovery_requires_unique_candidate_code_and_settings |
| R | test_adapter.py / exact_version_reads_and_output |
| SAFE | test_adapter.py / partial_collision_or_unsafe_download_never_published |
| CLASS | test_adapter.py / classification |

### test_account_state.py

| Historical method | Destination | Assertion disposition |
|---|---|---|
| explicitly_authorized_budget_increase_preserves_quota_delta | — | No authorized cumulative hours, reset baselines or delta accounting. |
| quota_units_and_reset_timestamp_are_explicit | G | Raw optional quota is not converted to slots; Runner does not parse human CLI hours/reset timestamps. |
| unknown_inventory_does_not_count_cpu_or_t4x2_kernel_metadata_as_slots | M, G | Admission counts local intents, not devices, kernel listings or quota; no remote inventory discovery. |
| freshness_marks_old_account_observation_stale | V | Label last-known and failed-read evidence rather than a 15-minute authorization TTL. |
| authentication_failure_preserves_last_verified_quota | Q | Failed principal read retains last good run observation and holds; no persistent quota cache contract. |
| quota_api_failure_preserves_previous_observation | Q, G | Keep status and occupancy independent of failed provider reads; no legacy last-verified quota projection. |
| observed_cpu_batch_limit_is_classified_without_guessing | H, G, CLASS | Both historical strings, differing reported number, wrong resource and quota distinct from capacity. Preserve fixtures, not stdout parser. |
| local_commit_state_tracks_completion_without_changing_gpu_quota | M, G | Exact terminal releases local hold, never fabricates quota/remote limit. |
| t4x2_runs_count_as_one_session_each_in_gpu_concurrency_evidence | M, H | Two GPU requests consume two local slots; historical evidence counts runs, not devices. |
| slot_rejection_updates_scoped_capacity_and_keeps_quota_separate | G, T | Separate durable per-pool gate; quota failure and other account's completion do not grant a trial. |
| stale_commit_observation_is_not_current | V, L | Last known remains dated, stale revision cannot reverse completion. |
| rejected_attempt_is_projected_into_experiment_runtime | Z | Stored typed rejection is replayed with correct code; no experiment TOML projection. |
| experiment_projection_keeps_attempt_record_as_evidence_and_settings_hash | C, F | Durable keyed run, fingerprint independent of presentation; no generated TOML. |
| output_projection_includes_verified_artifact_and_work_duration | R, B | Exact-version hashes retained; no duration inferred from arbitrary result JSON. |
| archived_downloads_remain_verified_without_stale_local_paths | — | No archive/removal command or subsequent attestation that historical files still exist. |
| uncertain_cli_exit_zero_gpu_capacity_response_reconciles_to_rejection | H, CLASS | Error payload wins absent receipt even for transport success; no reinterpretation from process exit or invented rejection timestamp. |

### test_cancellation.py

| Historical method | Destination | Assertion disposition |
|---|---|---|
| queued_intent_transitions_to_running_without_claiming_cancellation | N | Queue then running stays held; no cancel sent. |
| queued_exact_target_persists_intent_but_refuses_unknown_session_id | N | No cancellation entry point or guessed session ID; exact status stays held. |
| running_race_prevents_cancellation_request | N | Observe running, no request, no release. |
| owner_mismatch_is_rejected_before_remote_status_or_cancel | G, O | Wrong owner rejected on refresh; wrong bearer principal stops workload. |
| ui_target_confirmation_must_match_kernel_and_version | R, X | No UI cancel confirmation; exact version reads and guarded operator disposition instead. |
| ambiguous_prior_request_is_never_repeated | J, N | No cancel retry path; uncertain save never repeated. |
| official_sdk_cancel_requires_verified_exact_target_and_terminal_ack | N | Contrary legacy behavior excluded: an ACK alone does **not** release in Runner. |
| queue_to_running_race_remains_uncertain_and_keeps_budget_reserved | N | Nonterminal evidence retains one GPU hold, not device-hours. |
| sdk_failure_after_dispatch_is_uncertain_and_reservation_is_retained | K, J | Ambiguous save retains slot, no automatic replay; cancel transport retired. |

### test_gpu_budgets.py

| Historical method | Destination | Assertion disposition |
|---|---|---|
| gpu_reservation_lock_waits_through_contention | P, K | Transactional admission and nonblocking live-sender exclusion replace retrying the old budget byte lock. |
| task_authorization_is_named_monotonic_and_survives_quota_reset | — | No task authorizations, named device-hour ledger or reset handling. |
| experiment_and_task_budgets_block_multiple_concurrent_reservations | P, M | No oversubscription of real local slots; device-hour budgets not ported. |
| terminal_settlement_and_rejection_release_are_idempotent | M, G | Repeated terminal read releases once, rejected run takes no slot. |
| failed_terminal_execution_is_conservatively_settled_once | M | ERROR releases one GPU slot, never estimates charge. |
| corrected_attempts_keep_cumulative_experiment_and_task_budget_history | — | No corrected-science attempts or cumulative device-hour allocation. |
| quota_failure_and_stale_quota_prevent_gpu_authorization | G, M | Deliberately inverted: no mandatory quota reads on submit. |
| cpu_budget_decision_is_not_applicable | M | Independent CPU slots, no GPU-hour charge model. |
| missing_experiment_and_task_authorization_is_denied | — | No experiment/task authorization mechanism. |
| gpu_submission_reserves_before_remote_push_and_ambiguous_retry_stays_reserved | P, K, J | Hold exists before send; possible send survives restart, matching new intent blocked. |
| experiment_toml_validates_gpu_budget_and_visibility | I, Y | Validate execution options, serialize fixed public settings; no TOML, queue retry policy or budget floats. |
| public_visibility_is_requested_but_not_claimed_as_remote_confirmed | Y | Inspect actual outgoing request, not proof of provider-effective settings. |
| gpu_budget_runtime_projection_keeps_settings_hash_and_valid_toml | — | Runtime TOML and device-hour projections retired. |
| mixed_capacity_is_recorded_only_for_intersecting_cpu_and_gpu_intervals | H | Nonempty strict overlap of measured intervals, not acceptance overlap; Runner does not maintain a maximum-hardware counter. |
| live_test_a_fixture_proves_five_cpu_plus_one_gpu_only | H | Static evidence: 5+1 with a seventh queued and excluded; not new live evidence. |

### test_objective_v5.py

| Historical method | Destination | Assertion disposition |
|---|---|---|
| dry_run_and_resume | — | No objective register/plan step or preview side effect. |
| invalid_inventory | — | No experiment inventory. |
| first_registration_rejects_unreconciled_latest_legacy_notebook | — | No migration/adoption of historical runs. |
| no_silent_removal | — | No objective scope revisions. |
| source_drift | D, F | Hash and check the staged input; editing original after submit does not invalidate recorded run. |
| pending_and_authorization_revision | — | No objective approval revisions. |
| queued_not_started | N, V | Queued stays held; unavailable execution endpoints not inferred. |
| running_survives_failure | B | Execution failure does not erase accepted-ever; no phase-one milestone. |
| unknown_submission_allows_independent_work | J, G | Only unresolved equivalent intent blocked; independent scopes admitted. |
| stale_action | L | Stale observation ignored by revision; no planner action IDs. |
| execute_delegates_current_binding_to_runner_preparation | — | No agent bindings or deferred preparation. |
| completed_attempt_retrieves_outputs_without_resubmitting | R | Read-only exact-version log/output transport, not an automatic collect action. |
| interrupted_submission_is_manual_reconciliation_only | K, J | Recovery reads, never pushes again. |
| confirmed_queue_cancellation_uses_bounded_retry_without_science_repair | N | No automated queue retry; acknowledge is nonterminal. |
| complete_without_running_or_validation | B | Report observed completion without inferred start/duration; no validation/DoD claim. |
| wrong_version | R, W | Use explicit version labels, reject ambiguous candidate; not a scientific milestone. |
| full_inventory_and_hash_verification | R, SAFE | Verify retrieved bytes and exact target. No re-attestation after user edits results, no criteria inventory. |
| legacy_guard | — | No separate managed and unmanaged objective CLIs to arbitrate. |

### test_objective_v5_process_lifecycle.py

| Historical method | Destination | Assertion disposition |
|---|---|---|
| two_condition_objective_resumes_across_processes_and_reaches_both_dods | K, J, B | Kill/reopen real ledger; unresolved outcome not resent, exact receipt recovery, acceptance survives terminal failure. Retire two-condition repair, revised science and both DoDs. |

### test_v6_offline.py

| Historical method | Destination | Assertion disposition |
|---|---|---|
| end_to_end_restart_two_conditions | K, P | Independent processes observe persisted runs; no two-condition controller or reasoning-call counter. |
| queue_reservation_and_no_extra_reasoning | N, C | Queue holds capacity across cached inspection, never starts a reasoning process. |
| crash_after_push | K | Kill after synthetic acceptance before receipt commit; original send remains unique. |
| uncertain_before_submit_no_blind_retry | K | Orphan preclaim becomes NOT_SENT; postclaim is uncertain even if simulated peer saw zero sends. |
| no_approval_and_expiry | — | Agent approval and expiry retired. |
| readonly | C | Cached inspection needs no adapter; not a byte-identical controller-journal assertion. |
| pause_and_resume | U | Explicit pool fence, not an objective pause. |
| missing_state | E | Mismatched installation identity blocks opening; absence of all copies cannot establish loss. |
| tampered_artifact_after_completion | R | Hash evidence at download only; no ongoing scientific validation of user-edited artifacts. |
| malformed_result_bounded | — | No model-result queue or retry attempts. |
| stale_result_rejected | L | Stale operational evidence ignored; no model binding hashes. |
| wrong_protocol_even_with_matching_hash | — | No user workload result protocol or attestation. |
| lock_exclusion | K | Exclude a second lock holder and live recovery, not all independent sends. |
| adapters_fail_closed | — | No Codex adapter; credential failure independently covered by O. |
| scoped_read | SAFE, R | Reject path traversal, publish complete hashed output only; no agent export API. |
| revoke | — | No agent approval revocation. |
| worker_restart | K | No worker process; foreground sender death and restart covered instead. |
| budget_exhaustion_blocks_submission | M | Local slot oversubscription blocked before push, not settled device-hour budget. |
| reasoning_result_persisted_restart | — | No reasoning job, LLM dispatch or validation hash. |
| preview_binding | — | No signed preview/objective approval. |

### test_windows_process_gate.py

| Historical method | Destination | Assertion disposition |
|---|---|---|
| objective_lock_waits_beyond_ten_seconds_without_deadlock | K | Design does not wait on global objective lock. Independent contender sees BUSY, recovery does not steal send. |
| terminated_owner_releases_lock_and_waiter_resumes | K | Parent forcibly terminates child then acquires same OS lock; checks persisted phases. |
| interrupted_waiter_does_not_poison_lock_and_fresh_waiter_resumes | K | Kill process after actual nonblocking contention, prove surviving owner still excludes and later releases. No unbounded waiting contract. |
| two_processes_cannot_prepare_the_same_kernel | K, S | Generated per-intent slugs, keyed reservation uniqueness and live sender guard; old shared user slug is not supported. |
| concurrent_gpu_submissions_reserve_atomically_without_overspend | P, M | Seven independent simultaneous local holds and overflow denial; no serialized GPU-hour ledger. |

### test_workflow.py

| Historical method | Destination | Assertion disposition |
|---|---|---|
| windows_kernel_lock_waits_through_contention | K | Real Windows process/lock instead of simulated EACCES retry count. |
| crlf_runtime_projection_is_idempotent_and_keeps_settings_digest | F | Preserve CRLF source bytes and canonical settings; no TOML editing. |
| prepare_preserves_input_and_records_private_cpu_metadata | F, Y | Preserve original bytes and attachment arrays; explicitly replace private/offline defaults with fixed public/internet. |
| prepare_rejects_same_kernel_collision_until_prior_attempt_is_resolved | S, J | Scope conflicts to key/uncertain fingerprint, not a reusable kernel name. |
| terminal_kernel_collision_cannot_create_a_new_experiment_identity | A | Unique run/slug on new accepted unkeyed intent; no experiment identity. |
| submit_rejects_notebook_drift_before_push | D | Changed staged source rejected before push; same byte check for either kind. |
| experiment_settings_drift_is_rejected_before_submission | D | Changed staged manifest rejected before push. |
| relocated_config_keeps_legacy_budget_identity_and_attempt_history | F, C | Fingerprint ignores input path; durable runs/keys, not experiment budget migration. |
| ambiguous_push_is_persisted_and_cannot_be_repeated | J, K | Persist uncertainty, admit no equivalent blind resend. |
| confirmed_push_pins_version_for_followup | R, W | Explicit receipt/version lookup and exact-version follow-up. |
| diagnostics_redact_common_secret_fields | Y, SAFE | No raw provider error bodies or signed URLs in those receipts/errors; standalone sentinel check listed below. |
| interrupted_submitting_state_can_be_reconciled_but_not_retried | K, J | Postclaim crash retains hold, exact recovery can settle without new dispatch. |
| output_is_version_scoped_and_hashed | R | Assert v3 request body, exact downloaded bytes and digest. |
| full_kaggle_urls_resolve_to_cli_resource_references | I | Runner rejects full URLs; do not silently normalize/accept pins. |
| queued_attempt_times_out_without_satisfying_execution_establishment | N, V | Queue age does not release or count as running; no queue timeout workflow. |
| remote_status_normalization_preserves_distinct_kaggle_terminal_states | N, M | QUEUED/RUNNING/cancel signals/unknown nonterminal; COMPLETE/ERROR release. |
| phase_two_requires_complete_status_inspected_logs_outputs_and_environment | — | No scientific inspection, validation or phase two. |
| unrelated_execution_artifact_does_not_establish_phase_one | B, W | No start inferred from arbitrary output; match original run for reconciliation, no phase one. |
| exit_zero_upstream_error_is_not_log_evidence | R | Successful exact-version log read only; absent/malformed-log test is a separate retrieval gate. |
| remote_complete_without_inspection_is_not_phase_two_complete | — | Completion is provider observation, not scientific success. |
| corrected_attempt_resolves_failure_without_erasing_history | B | Keep failed and completed runs in history; no correction or repair graph. |
| progress_aggregates_all_listed_experiments_and_blocks_on_missing_work | — | No multi-condition objective or inventory completeness report. |
| dotenv_token_is_passed_only_in_environment_and_redacted | O, Y, SAFE | No dotenv or subprocess token argument. Verify explicit credential, preserve bound bearer, suppress signed response details. |

### Gate scope and limits

The added tests use real temporary SQLite ledgers, real native locks, synthetic provider replies and (for H only) the three sanitized tracked evidence fixtures. K synchronizes on a checkpoint written **after** a committed reserve/claim, a fake send, or a committed receipt and before the owner releases its lock. It forcibly kills both a contending process and the owner. It distinguishes zero observed sends before claim from a possible send after claim; neither elapsed time nor a missing reply proves nonacceptance.

P is adapter-boundary concurrency. Production-transport concurrency (real `Adapter` + generated SDK client, mocked `HTTPAdapter.send` barrier inside SaveKernel, seven processes) is covered by `test_runner_transport_concurrency.py`. Kaggle hardware overlap remains unverified offline. The legacy test files listed here were physically removed after this inventory; the names above are historical references only. Historical stdout parsing, reported quota-hours aggregation, automatic cancellation, experiment projection and result attestation are not product requirements. Gaps in production transport/retrieval evidence and unsupported live behavior must not be filled by counting out-of-scope methods as independent coverage.
