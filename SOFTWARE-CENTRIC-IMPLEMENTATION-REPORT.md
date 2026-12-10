# KaggleCLI-Runner — Software-Centric Implementation Report (Final)

Date: 2026-12-10. Environment: native Windows, `D:\Miniconda\envs\python_311\python.exe` (Python 3.11). No real Kaggle calls were made, no quota was consumed, no remote resources were changed, the Python environment was not modified, and nothing was committed or pushed. All results below come from runs on the final working tree.

## 0. Reconciled starting state

When this continuation began, the working tree already contained most of the P1 source changes, left by earlier helper runs that were cut off by rate limits. I re-read the source instead of trusting earlier reports. The complete suite then had **1 failure and 1 error** in retained tests, plus 8 legacy modules that the standalone guard blocks from importing:

| Finding at start | Root cause | Fix in this pass |
|---|---|---|
| `test_recovery_requires_unique_candidate_code_and_settings` FAIL | `reconcile()` re-read the mutable staging file. The fixture was written in text mode, which on Windows turned `\n` into `\r\n`, so the exact source never matched. | `reconcile()` now compares against the same hash-verified `_snapshot_bytes` that `push()` sends, and rejects unverified bytes before any HTTP call. The fixture now writes exact bytes. |
| `test_missing_package_after_send_requires_audited_resolution` ERROR | `getpass.getuser()` falls back to `import pwd` when the environment is sanitized, and `pwd` does not exist on Windows. | Added `operations.operator_identity()`, a Windows-safe lookup (`USERNAME`/`USER`/`LOGNAME`, then `GetUserNameW`). It fails closed with `OPERATOR_UNKNOWN`. |
| No regressions for P1-02 malformed shapes, P1-07 log/deadline/skip, or multi-account isolation | Missing | Added `tests/test_runner_reliability.py` (8 tests) and `tests/test_runner_accounts.py` (5 tests). |
| `src/kaggle_agent/` and legacy files still present | The removal gate had not been run | Removed after the transfer gate (§3). |

## 1. P1 / P2 resolution matrix

Test references are `file::method`. Every listed test passed in the final run (§8).

| ID | Current source evidence | Implementation | Regression tests | Result | Remaining limitation |
|---|---|---|---|---|---|
| **P1-01** Durable account-scoped backoff | `store.py` `record_rate_limit`, `_provider_throttle`, `_check_provider` (checked in `reserve`, `claim`, `check_provider`). `kaggle.py` `_retry_seconds` handles delta and HTTP-date forms. Every generated-SDK call and signed download runs `before_call` and reports a 429 through `rate_limited`. `operations.Engine._adapter` checks before setting up the adapter. | The not-before time is persisted per account in `events`. A later, shorter reply can never shorten it (max-merge inside `BEGIN IMMEDIATE`). Capacity 429s (`CAPACITY_CPU/GPU`, `GPU_QUOTA`) do not trigger account backoff. Reported as `provider_throttle`. | `test_adapter::test_durable_account_throttle_after_auth_429` (HTTP-date, restart, other account unaffected, expiry), `::test_generic_and_capacity_backoff_on_wire`, `test_runner_accounts::test_provider_backoff_and_capacity_gate_are_account_scoped`, `test_runner_reliability::test_rate_limit_stops_pass_and_annotates_remaining` | PASS | Backoff covers the whole account, not individual RPCs. That is deliberately conservative. |
| **P1-02** Snapshot corruption / malformed responses | `store.read_snapshot` checks the hash, canonical manifest and fingerprint, and maps failures to `SNAPSHOT_CHANGED`. `_decode` maps a bad payload to `STORAGE_INTEGRITY`. `operations._refresh` now records `ValueError/TypeError/KeyError/AttributeError` as typed `INVALID_REMOTE_RESPONSE`. `cli.main` always emits the envelope (`INTERNAL_ERROR`, exit 1, no raw text). | Corruption before a claim leads to `NOT_SENT`. Corruption after a send keeps the hold, records a read error, and requires audited operator resolution. | `test_runner_operations::test_corrupt_manifest_before_claim_is_not_sent`, `::test_missing_package_after_send_requires_audited_resolution`, `test_runner_transfer::test_staged_source_and_manifest_drift_never_dispatch`, `test_runner_reliability::test_malformed_reconciliation_is_recorded_and_hold_retained` (6 malformed shapes), `::test_corrupt_ledger_payload_and_snapshot_fail_closed_with_envelope`, `::test_unexpected_exception_still_emits_json_envelope` | PASS | There is no automated ledger restore. Restore means copying back a full-root backup, as documented in `docs/maintainer-checklist.md`. |
| **P1-03** 7-process production-transport concurrency | `tests/runner_cli_http.py` replaces only `requests.adapters.HTTPAdapter.send`. The real `Adapter`, generated `KernelsApiClient`/`OAuthClient` and `_Transport` all run. | Barrier inside the mocked SaveKernel HTTP send. Distinct process IDs for the SaveKernel calls are now asserted explicitly. | `test_runner_transport_concurrency::test_seven_generated_http_saves_overlap_without_ledger_lock`, `::test_both_saturation_orders_and_once_only_replacement` | PASS | See §4. |
| **P1-04** Crash recovery and stale revisions | `settle(..., revision=)`; `_observe` ignores observations taken at an older revision; the refresh failure path uses the revision that authorized the read; `recovery_failed` is guarded by revision; `_resolve` re-checks drainage inside the write transaction; `discard_unreserved` removes orphan stages. | — | `test_runner_transfer::test_process_death_across_dispatch_checkpoints` (real process kill at reserve, claim, push and settle), `test_runner_operations::test_old_failed_read_does_not_update_new_revision`, `test_runner_reliability::test_competing_observation_wins_over_delayed_read`, `::test_orphan_stage_before_reserve_is_discarded`, `test_runner_store::test_guarded_resolution_and_live_evidence_restores_hold` | PASS | See §5. |
| **P1-05** Strict exact-version reconciliation | `kaggle.Adapter.reconcile` requires `currentVersionNumber == 1`, an exact ref, slug, and strict scalar types. Every attachment list must be present, a list, contain only strings, and match. `machineShape` is absent/empty for CPU or exact for GPU. The source must equal the verified bytes (JSON-equal for notebooks). Any requested timeout fails closed because GetKernel cannot read it back. | Now bound to the verified snapshot bytes (see §0). | `test_adapter::test_recovery_requires_unique_candidate_code_and_settings` (7 malformed and absent fields, version 2 ambiguity, wrong source, `v1` label, unverified bytes refused with no HTTP call) | PASS | Offline evidence uses the pinned `kagglesdk==0.1.38` schema, not live provider replies. |
| **P1-06** SHA-256 bound to the transmitted source | `Engine.submit` reads the snapshot once (`read_snapshot`, which verifies the hash) and passes those exact bytes as `_snapshot_bytes`. `Adapter.push` checks them again against `run['sha256']` before building `req.text`. Staging uses no-clobber `os.rename` and refuses links and reparse points. | — | `test_adapter::test_transport_sends_verified_bytes_after_snapshot_mutation` (mutating the file on disk does not change what is sent; mismatched bytes are refused with no HTTP call), `test_runner_reliability::test_corrupt_ledger_payload_and_snapshot_fail_closed_with_envelope` | PASS | Assumes a trusted local user, per the V1 design. |
| **P1-07** Retrieval and observation reliability | `kaggle.logs` distinguishes absent (`LOG_ABSENT`), malformed and empty logs. `save_log` requires a fresh destination, refuses unsafe paths, publishes atomically, and records size and SHA-256. Output is staged, paged, collision-checked and hashed. `record_artifact` merges into the current revision and is idempotent. `read_deadline` gives a 30 s total budget that also covers transport threads. Skipped rows are annotated `skipped: true` with a reason and timestamp. | — | `test_runner_reliability::test_log_absent_empty_and_destination_policy`, `::test_refresh_deadline_skips_rows_without_changing_holds`, `::test_rate_limit_stops_pass_and_annotates_remaining`, `test_adapter::test_exact_version_reads_and_output`, `::test_partial_collision_or_unsafe_download_never_published` | PASS | — |
| **P2-01** Reporting semantics | `cli.run_view` and `store.report` provide a stable bucket schema, `provider_url` vs canonical `url`, `attributed_at`, timing provenance and observation freshness. | (Previous pass) | `test_runner_cli::test_report_ref_only_and_timestamp_provenance` and the 8 other `test_runner_cli` tests | PASS | — |
| **P2-02** Storage, snapshot and locking consolidation | All paths, locks, snapshot publish/read, run directories and orphan discard now live in `Store` (`run_dir`, `sender_lock`, `create_run_dir`, `put_snapshot`, `read_snapshot`, `discard_unreserved`). `operations.py` has no file locks, SQLite or path code of its own. The per-run (not account-wide) dispatch lock is preserved. Payload invariants are validated in `_decode`/`read_snapshot`. | Verified with `rg`: there is no `filelock`/`sqlite3` use outside `store.py`. `kaggle.py` keeps its own `_no_links` only for retrieval destinations, which are outside the ledger root. | Covered by the whole suite, especially `test_runner_transfer`, `test_runner_operations` and `test_runner_reliability` | PASS | The JSON payload fields are not separate SQL constraints. They are validated through the Store API only, which is acceptable per the audit. |
| **P2-03** Packaging and documentation | `pyproject.toml`: name `kaggle-cli-runner`, single entry point `kgr`, `kagglesdk==0.1.38`, `requests>=2.32.5,<3`. Legacy package and docs removed. | — | `tools/verify_wheel.py` | PASS | See the stale launcher note in §9. |

## 2. Changed, added and deleted files (relative to HEAD)

**Modified:** `.gitignore`, `README.md`, `docs/capacity-observations.md`, `docs/cli-reference.md`, `docs/kaggle-behavior.md`, `docs/maintainer-checklist.md`, `pyproject.toml`, `src/kaggle_runner/cli.py` (+16/−2), `src/kaggle_runner/kaggle.py` (+175/−28), `src/kaggle_runner/operations.py` (+95/−94), `src/kaggle_runner/store.py` (+179/−31), `tests/test_adapter.py`, `tests/test_runner_cli.py`, `tests/test_runner_inputs.py`, `tests/test_runner_operations.py`.

**Added (untracked):** `docs/regression-transfer.md`, `tests/test_runner_accounts.py`, `tests/test_runner_reliability.py`, `tests/test_runner_transport_concurrency.py`, `tests/runner_cli_http.py`, `tests/test_runner_transfer.py`, `tests/test_runner_commands.py`, `tests/bench_runner_store.py`, `tools/offline_tests.py`, `tools/offline_guard.py`, `tools/verify_wheel.py`, `SOFTWARE-CENTRIC-IMPLEMENTATION-REPORT.md` (`SOFTWARE-CENTRIC-AUDIT.md` was already untracked).

**Deleted (physically removed from the working tree):**
- `src/kaggle_agent/` — all 17 tracked files (`__init__`, `account_state`, `cli`, `objective`, `harness/{__init__,cli,codex_adapter,context,contracts,controller,dispatcher,fixture,journal,policy,tools,v5,worker}`), 4,251 deleted lines.
- `AGENTS.md`, `.env.example`, `docs/architecture-v6-offline.md`, `docs/objective-v5.md`, `docs/workflow.md`.
- Legacy tests: `test_account_state.py`, `test_cancellation.py`, `test_gpu_budgets.py`, `test_objective_v5.py`, `test_objective_v5_process_lifecycle.py`, `test_v6_offline.py`, `test_windows_process_gate.py`, `test_workflow.py`.
- In `tools/offline_guard.py`: the hook that ran the removed lifecycle fixture's `sitecustomize`.

Before deleting, I confirmed that `src/kaggle_agent/` contained no untracked files, so no user data was lost. Kept: `.env` (credentials), `KaggleCLI-Runner-Design.md`, `LICENSE`, `tests/fixtures/*`, and the ignored `src/kaggle_notebook_agent.egg-info` (stale local build metadata). No `.kaggle-agent/`, `outputs/` or `logs/` runtime state existed in the repository.

## 3. Legacy regression-transfer table

The complete per-method table is in `docs/regression-transfer.md`, along with a key mapping each destination code to a test. I recounted the legacy methods from the files before deleting them: **107 methods** (16 + 9 + 15 + 18 + 1 + 20 + 5 + 23), and all 107 are classified.

| Legacy file | Methods | Covered by existing Runner test | Recreated as standalone Runner test | Obsolete (product requirement removed) |
|---|---|---|---|---|
| test_account_state.py | 16 | 6 | 8 | 2 |
| test_cancellation.py | 9 | 1 | 8 | 0 |
| test_gpu_budgets.py | 15 | 2 | 9 | 4 |
| test_objective_v5.py | 18 | 6 | 5 | 7 |
| test_objective_v5_process_lifecycle.py | 1 | 0 | 1 | 0 |
| test_v6_offline.py | 20 | 6 | 7 | 7 |
| test_windows_process_gate.py | 5 | 0 | 5 | 0 |
| test_workflow.py | 23 | 13 | 7 | 3 |
| **Total** | **107** | **34** | **50** | **23** |

These counts were computed mechanically from the per-method table in `docs/regression-transfer.md`, using this rule:
- **Recreated:** at least one destination is a dedicated transfer test, in `test_runner_transfer.py` (M, G, K, N, D, H) or `test_runner_acceptance.py` (P).
- **Covered:** every destination is another standalone Runner test (`test_runner_cli/store/operations/inputs`, `test_adapter`).
- **Obsolete:** marked `—`. These are agent objectives, DoD/phase workflows, Codex reasoning adapters, approval/preview/revocation, device-hour budgets and TOML projection.

All named destination tests exist and passed in the final run.

## 4. Seven-process production-transport concurrency evidence

Test file: `tests/test_runner_transport_concurrency.py`, driven by `tests/runner_cli_http.py`. Each child is an independent Windows process running `python -m kaggle_runner`. Only `HTTPAdapter.send` is replaced; the real `Adapter`, the generated SDK client and `_Transport` all run. An audit hook in every child denies sockets and subprocesses.

| Requirement | Evidence (assertion) | Result |
|---|---|---|
| 5 CPU + 2 GPU submissions | `pools = ['cpu']*5 + ['gpu']*2`, each a separate `Popen` | PASS |
| 7 distinct run IDs | 7 distinct `run-<uuid>` slugs mapped to 7 run IDs; `{result.run_id} == set(refs)` | PASS |
| 7 distinct process IDs | `sorted(pid of SaveKernel calls) == sorted(job.pid)` (7 PIDs) | PASS |
| 7 overlapping SaveKernel requests | The barrier waits until 7 `SaveKernel-*.call` markers exist while all 7 children are still blocked inside the HTTP send. Cached `slots`/`report` then show all 7 as `DISPATCHING`. | PASS |
| Exactly one request per admitted run | `Counter(rpc) == {IntrospectToken: 9, SaveKernel: 7}`; per PID the sequence is exactly `[IntrospectToken, SaveKernel]` | PASS |
| Zero SaveKernel calls for the 6th CPU and 3rd GPU | Overflow exits with code 4 `LOCAL_CAPACITY`; the SaveKernel count stays at 7 | PASS |
| Correct production wire contract | `POST https://api.kaggle.com/v1/kernels.KernelsApiService/SaveKernel`, bearer present, retries 0, no proxies, exact `text`, `isPrivate=False`, `enableInternet=True`, GPU `NvidiaTeslaT4`, timeout and attachments | PASS |
| No SQLite transaction spanning the remote request | While all 7 are blocked in HTTP, the parent acquires `BEGIN EXCLUSIVE` on the ledger (timeout 1 s) | PASS |
| No account-wide execution lock spanning the remote request | 7 concurrent in-flight sends for one account; only the per-run `dispatch.lock` is held | PASS |
| Independent pool admission, both saturation orders | `test_both_saturation_orders_and_once_only_replacement`: GPU full then CPU, and CPU full then GPU; each denial adds 0 SaveKernel calls | PASS |
| Persistent state after restart | Every `slots`/`report --cached` check runs in a new process against the same ledger | PASS |
| Terminal release and slot reuse | A COMPLETE status from refresh frees exactly one slot in that pool; exactly one replacement is admitted, and the next attempt is denied | PASS |

The fake-adapter 7-process gate (`test_runner_acceptance::test_mixed_saturation_and_restart`) is kept as extra coverage. It is not counted as production-transport evidence.

## 5. Crash-recovery evidence

`test_runner_transfer::test_process_death_across_dispatch_checkpoints` runs a real child process. The child pauses at a committed checkpoint while holding the per-run lock, and the parent force-kills it (`Popen.kill`):

| Kill window | Phase seen while child is alive | Live lock contended (BUSY) | Phase after restart and refresh | Sends | Hold after recovery | Keyed replay |
|---|---|---|---|---|---|---|
| after `reserve` | RESERVED | yes (contender process and parent) | NOT_SENT | 0 | released | same run_id |
| after `claim` | DISPATCHING | yes | UNCERTAIN | 0 | retained | same run_id; a new equivalent intent is blocked |
| after `push` (send completed, receipt not committed) | DISPATCHING | yes | UNCERTAIN | 1 | retained | same run_id; a new equivalent intent is blocked |
| after `settle` | TRACKED | yes | TRACKED | 1 | retained | same run_id |

In every window, recovery never sends again (`provider.sends == []` after restart). Stale-revision correctness is covered separately by `test_old_failed_read_does_not_update_new_revision`, `test_competing_observation_wins_over_delayed_read` and `test_new_rejection_beats_stale_success_and_terminal_permits_trial`.

## 6. Synthetic multi-account isolation

`tests/test_runner_accounts.py` puts 4 accounts in one ledger: 1 configured production account plus 3 synthetic fixture rows, each with its own `credential_ref`.

| Property | Test | Result |
|---|---|---|
| Independent pools: 7 holds per account (28 sends), per-account `LOCAL_CAPACITY` | `test_independent_pools_and_no_cross_account_release` | PASS |
| No cross-account release: completing account A frees 7 slots in A and 0 elsewhere; A's refresh reads only A's runs | same | PASS |
| Account-scoped caller keys: the same key in A and B gives distinct runs; a replay makes no new send | `test_caller_keys_and_ownership_are_account_scoped` | PASS |
| No cross-account refresh, recovery, retrieval or claim (`OWNER_MISMATCH`/`RUN_NOT_FOUND`), and no accidental submission | same | PASS |
| Account-scoped provider backoff and capacity gates | `test_provider_backoff_and_capacity_gate_are_account_scoped` | PASS |
| Account-scoped snapshots (`runs/<account>/<run>`), refs, reports and credential references (references only, never secrets) | `test_snapshots_reports_and_credentials_are_account_scoped` | PASS |
| V1 exposes only one production account: the CLI reports one account, foreign runs are `RUN_NOT_FOUND`, and configuring a second owner gives `ACCOUNT_CONFLICT` | `test_v1_cli_exposes_only_the_first_configured_account` | PASS |

`Store.account()`/`configure()` now select `ORDER BY rowid`, so the production account is deterministic even when synthetic rows exist. No multi-account scheduler or CLI surface was added.

## 7. Scalability measurements (actual, synthetic)

Command: `$env:PYTHONPATH='src'; python tests\bench_runner_store.py` (exit 0). Latencies are reported as [p50, p95, max] in ms on a single local disk. Write latencies were measured under the benchmark's contending writers: `busy = 0`, `committed = 112` per tier.

| History rows | Ledger size | active CPU query | recent-window report | wide report | reserve | claim | settle |
|---|---|---|---|---|---|---|---|
| 1,000 | 1.4 MB | 1.67 / 2.34 / 2.34 | 3.03 / 11.65 / 11.65 | 7.25 / 11.36 / 11.36 | 11.5 / 295 / 1,624 | 9.4 / 84 / 132 | 9.2 / 118 / 339 |
| 10,000 | 11.3 MB | 2.77 / 4.83 / 4.83 | 2.19 / 2.74 / 2.74 | 63.9 / 88.0 / 88.0 | 11.4 / 121 / 972 | 9.5 / 164 / 1,178 | 9.1 / 164 / 912 |
| 100,000 | 114 MB | 1.89 / 2.57 / 2.57 | 3.62 / 5.16 / 5.16 | 796 / 1,419 / 1,419 | 11.2 / 359 / 2,487 | 8.6 / 74 / 121 | 9.3 / 67 / 94 |

Query plans, measured with `EXPLAIN`: the active query uses index `active`, recent history uses `history`, and pool filtering uses `pool_history`. Active-run and recent-window reads stay flat as history grows.

Two things scale less well:
- The **unbounded wide report** grows linearly (about 0.8–1.4 s at 100k rows) because it aggregates counts over every matching row.
- **Write tails** (p95/max up to about 2.5 s) come from contention with `synchronous=FULL` and stay within the 4 s busy timeout. No BUSY errors occurred.

As an architectural expectation, not something measured here: sharding by `account_id` matches the existing indexes, so per-account costs should not depend on other accounts' history.

## 8. Full offline acceptance

Command (repository root):

```
& 'D:\Miniconda\envs\python_311\python.exe' tools\offline_tests.py
```

`tools/offline_tests.py` copies `src/kaggle_runner`, `tests` and the fixtures into a disposable temporary repository with a private HOME, LOCALAPPDATA and TEMP. It installs `offline_guard.py` as `sitecustomize`, which denies sockets and allows only guarded Python child processes. It also installs a standalone import blocker that makes any `kaggle_agent` import fail. Before running tests it probes that socket creation is denied in both the parent and a child.

| Metric | Value |
|---|---|
| Discovery | `python -m unittest discover -s tests -v` (all `test_*.py`) |
| Tests run | **58** |
| Passed | **58** |
| Failures | 0 |
| Errors | 0 |
| Skips | 0 (the Windows-only kill test ran) |
| unittest duration | 85.928 s |
| Runner wall time | 87.078 s (outer 87.8 s) |
| Exit code | **0** |

The suite contains, by module: `test_adapter` 12, `test_runner_acceptance` 1, `test_runner_accounts` 5, `test_runner_cli` 9, `test_runner_commands` 1, `test_runner_inputs` 3, `test_runner_operations` 5, `test_runner_reliability` 8, `test_runner_store` 6, `test_runner_transfer` 6, `test_runner_transport_concurrency` 2.

The retained suite does not import `kaggle_agent`: any such import raises `ModuleNotFoundError` under the guard, and none was raised. It also needs no historical runtime state, since every ledger is a temporary directory and the only repository inputs are the three sanitized fixtures.

Supporting commands:
- `python tools\verify_wheel.py` exited 0. It built `kaggle_cli_runner-0.1.0-py3-none-any.whl` offline in a temporary directory. The wheel contains exactly 8 modules, all under `kaggle_runner/`. Requirements are `['kagglesdk==0.1.38', 'requests<3,>=2.32.5']`, and the only console script is `kgr`, which lists the 12 commands.
- `python tests\bench_runner_store.py` exited 0 (§7).

## 9. Final repository tree (actual)

Excludes `.git`, `.pytest_cache`, `__pycache__`, and the ignored stale `src/kaggle_notebook_agent.egg-info`.

```
.env                                   (credentials; ignored, preserved, not read)
.gitignore
KaggleCLI-Runner-Design.md
LICENSE
pyproject.toml
README.md
SOFTWARE-CENTRIC-AUDIT.md
SOFTWARE-CENTRIC-IMPLEMENTATION-REPORT.md
docs/capacity-observations.md
docs/cli-reference.md
docs/kaggle-behavior.md
docs/maintainer-checklist.md
docs/regression-transfer.md
src/kaggle_runner/__init__.py
src/kaggle_runner/__main__.py
src/kaggle_runner/cli.py
src/kaggle_runner/errors.py
src/kaggle_runner/inputs.py
src/kaggle_runner/kaggle.py
src/kaggle_runner/operations.py
src/kaggle_runner/store.py
tests/bench_runner_store.py
tests/fixtures/kaggle_cpu_commit_limit_stdout.txt
tests/fixtures/kaggle_gpu_commit_limit_stdout.txt
tests/fixtures/mixed_capacity_test_a_partial.json
tests/runner_cli_fake.py
tests/runner_cli_http.py
tests/test_adapter.py
tests/test_runner_acceptance.py
tests/test_runner_accounts.py
tests/test_runner_cli.py
tests/test_runner_commands.py
tests/test_runner_inputs.py
tests/test_runner_operations.py
tests/test_runner_reliability.py
tests/test_runner_store.py
tests/test_runner_transfer.py
tests/test_runner_transport_concurrency.py
tools/offline_guard.py
tools/offline_tests.py
tools/verify_wheel.py
```

Structural checks:
- `Test-Path src\kaggle_agent` returns False.
- `rg "kaggle_agent|kaggle-agent|kaggle_notebook|objective_v5"` over `src tests tools README.md docs pyproject.toml` matches only two places, both intentional: the guard's import blocker and the historical method names in `docs/regression-transfer.md`.
- Production code has no references to removed modules.
- `.gitignore` still protects `.env`, `.env.*`, `kaggle.json`, `/.kaggle-agent/`, `/outputs/` and `/logs/`.

**New distribution versus stale environment state.** The new wheel exposes only `kgr`. A read-only inspection of the existing `python_311` environment, which I did not modify, found leftovers from earlier installs: `Scripts\kaggle-agent.exe` and `Scripts\kaggle-notebook.exe`, plus dist-info records for `kaggle-notebook-agent 0.1.0` (one in site-packages, one editable egg-info under `src/`) and `kaggle-runner 0.1.0`. These come from the old installation, not from the new distribution. The two legacy launchers will now fail because their package is gone. Removing them requires `pip uninstall kaggle-notebook-agent kaggle-runner` followed by installing `kaggle-cli-runner`, which changes the environment and therefore needs your authorization.

## 10. Remaining blockers and limitations

1. **No live verification (not authorized).** Real Kaggle acceptance has not been observed for: concurrent hardware overlap of 5 CPU + 2 GPU, provider `Retry-After` behavior, the GetKernel attachment and readback schema, and signed-URL output. All evidence is offline, against pinned `kagglesdk==0.1.38`.
2. **Stale launchers in the installed environment** (§9). Cleaning them up needs your approval.
3. **Wide unbounded reports** take about 1.4 s at 100k rows. Bounded and recent-window reports stay flat.
4. **Restore procedure** is a documented manual full-root copy. There is no automated restore command, by design.
5. Nothing is committed, as instructed. The deletions and additions exist only in the working tree.

## 11. Final decisions

| Acceptance category | Decision | Basis |
|---|---|---|
| P1-01 Durable account-scoped backoff | **GO** | §1, tests pass |
| P1-02 Corruption / malformed recovery | **GO** | §1, 6 tests pass |
| P1-03 7-process production-transport concurrency | **GO** (offline) | §4, every requirement asserted |
| P1-04 Crash recovery / stale revisions | **GO** | §5, real process kill at 4 checkpoints |
| P1-05 Exact-version reconciliation | **GO** (offline schema) | §1 |
| P1-06 SHA-256 bound to transmitted bytes | **GO** | §1 |
| P1-07 Retrieval / observation reliability | **GO** | §1 |
| P2-01 Reporting semantics | **GO** | §1 |
| P2-02 Storage / snapshot / lock consolidation | **GO** | §1 |
| P2-03 Packaging and documentation | **GO** | wheel verified, docs standalone |
| Resource contract (5 CPU / 2 GPU, independent pools, transactional, persistent) | **GO** | §4, §6, `test_runner_transfer` |
| Legacy regression transfer gate | **GO** | §3: 107/107 classified, all destination tests pass |
| Physical legacy removal | **GO** | §2, §9 |
| Synthetic multi-account scalability | **GO** | §6, 5 tests; §7 measurements |
| Full offline acceptance | **GO** | §8: 58/58, exit 0 |
| Installed-environment cleanliness | **CONDITIONAL GO** | Stale `kaggle-agent`/`kaggle-notebook` launchers remain; removing them needs authorization to modify the environment |
| Live production readiness | **CONDITIONAL GO** | Offline evidence complete; live Kaggle confirmation not authorized |
