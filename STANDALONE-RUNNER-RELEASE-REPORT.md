# Standalone Runner Release Report — `kaggle-cli-runner` 1.0.0

Date: 2026-12-10 (UTC). Account: `hoanggvo`, Runner account ID `383776e4-5517-4499-9121-02e578dccd43`. Every value below comes from a command or artifact actually produced in this assignment; sanitized evidence is retained outside the repository in `D:\Programming\Python\kgr-validation\evidence\` (`p4_*`, `stress\`, `reuse\`, `quota\`, `final\`).

## A. Executive summary

The standalone `kgr` Runner is installed, passes the full offline suite (72 tests) and wheel verification, and executed real public, internet-enabled CPU and T4×2 GPU workloads end to end: submission, exact-version attribution, terminal reconciliation, slot release, slot reuse, logs and output retrieval, with dataset and model attachments verified inside the GPU kernel.

Live validation exposed four provider wire-contract defects (path-form `ref`, omitted empty repeated fields, CPU `machineShape: "None"`, model framework case) and one SDK defect (corrupted quota durations). All were fixed with offline regressions. The GPU quota lifecycle was incomplete (pass-through read only) and is now implemented (Section N).

Remaining gates: one stress GPU and one stress CPU were not dispatched because Kaggle returned HTTP 429 to one SaveKernel and the Runner correctly held all sends for the persisted backoff. Consequently, seven-way remote execution was **not** observed (five-way verified), and the live overflow probe was not possible.

**Superseded by Section O (final release verification):** three quota-recovery defects found offline were fixed in follow-up commit `f9de3bf`. The final release candidate is `f9de3bf`, and the recommendation for `1.0.0` is **GO**. The tag has not been created.

## B. Environment and installation

| Item | Value |
|---|---|
| Interpreter | `D:\Miniconda\envs\python_311\python.exe`, Python 3.11.14 (Anaconda, MSC v.1929 64-bit) |
| Runtime dependencies | `kagglesdk 0.1.38`, `requests 2.32.5` (unrelated, retained: `kaggle 2.2.5`, `kagglehub 1.0.1`) |
| Removed | `kaggle-runner` (unrelated older project at `D:\Programming\Python\kaggle-runner` that owned `kgr.exe` and `kaggle_runner`; removed after operator selection `uninstall_other`); stale `src/kaggle_notebook_agent.egg-info` which made `kaggle-notebook-agent` appear installed |
| Installed | `kaggle-cli-runner 1.0.0`, editable at `D:\Programming\Python\KaggleCLI-Runner` (`pip install --no-deps --no-build-isolation -e .`) |
| Entry points | `Get-Command kgr -All` → only `D:\Miniconda\envs\python_311\Scripts\kgr.exe`; `python -m kaggle_runner --help` and `kgr --help` list the same 12 commands; no `kaggle-agent.exe`/`kaggle-notebook.exe`; `kaggle_agent` not importable; official `kaggle.exe` retained |
| `pip check` | `No broken requirements found.` |

## C. Final offline acceptance

| Command | Result |
|---|---|
| `& $py tools\offline_tests.py` (disposable checkout, network denied incl. subprocesses) | discovered 72, passed 72, failures 0, errors 0, skips 0, wall 153.1 s, exit 0 |
| `& $py -m unittest discover -s tests -p "test_*.py"` (in place) | Ran 72, OK, 192.3 s, exit 0 |
| `& $py tools\verify_wheel.py` | `kaggle_cli_runner-1.0.0-py3-none-any.whl`, 8 modules, requirements `kagglesdk==0.1.38`, `requests<3,>=2.32.5`, exit 0 |

The suite grew from 58 (previous baseline) to 72: 2 live-wire receipt/recovery regressions in `tests/test_adapter.py`, 12 GPU quota tests in `tests/test_runner_quota.py`, and an extended assertion in `tests/test_runner_transfer.py`.

## D. Live smoke validation

Both runs requested `--timeout-seconds 300`, public visibility and internet.

| | CPU smoke | GPU smoke |
|---|---|---|
| Run ID | `13c74053-4ddd-4b8c-bc2d-61665b47d95a` | `cc729e36-be77-45f7-a3ca-99640fe6fd34` |
| Reference / version | `hoanggvo/run-13c740534ddd4b8cbc2d61665b47d95a` v1 | `hoanggvo/run-cc729e36be7745f7a3ca99640fe6fd34` v1 |
| URL | https://www.kaggle.com/code/hoanggvo/run-13c740534ddd4b8cbc2d61665b47d95a | https://www.kaggle.com/code/hoanggvo/run-cc729e36be7745f7a3ca99640fe6fd34 |
| Dispatched | 08:13:39.800Z | 08:13:43.419Z |
| Submit outcome | `UNCERTAIN_RECEIPT` (exit 6) — defect 1 below | same |
| Attribution | `recover` via `GetKernel` v1 exact match, 08:28:05Z | 08:28:09Z |
| Requested compute | CPU | `NvidiaTeslaT4`, notebook |
| Observed hardware | CPU | 2 × Tesla T4 (in-kernel `torch.cuda`) |
| Attachments | none | `uciml/iris` (Iris.csv sha256 `600ac44f…`), `yasserh/titanic-dataset` (sha256 `7d118fef…`), `google/mobilenet-v2/tensorFlow2/035-128-classification/2` and `…/035-128-feature-vector/2` (saved_model loaded, `serving_default`) — all `ok: true` |
| Execution (in-kernel UTC) | 08:13:47.727Z – 08:14:13.601Z | 08:14:04.795Z – 08:14:52.687Z |
| Artifact | `validation_kgr1210-smoke-cpu.json` sha256 `9a0d0aa2…d09f4d` | `validation_kgr1210-smoke-gpu.json` sha256 `a558f5da…3baf75`; internet probe HTTP 200 |
| Terminal | `COMPLETE`, logs and output retrieved | `COMPLETE`, logs and output retrieved |

Live defects discovered here (all fixed, regression-tested, no resubmission — both runs were recovered from the original sends):
1. `SaveKernel` returns `ref: "/code/OWNER/SLUG"`; the classifier expected `OWNER/SLUG` → `UNCERTAIN_RECEIPT`. Fix: `kaggle.py` `_classify` strips the `/code/` prefix.
2. `GetKernel` omits empty repeated fields instead of `[]`. 3. CPU kernels report `machineShape: "None"`. 4. Model framework case is normalized (`tensorFlow2` → `TensorFlow2`). 5. `GetKernel` does not expose `sessionTimeoutSeconds`; attribution now rests on unique slug, version 1, identical source and readable settings, and the timeout is documented as an unverified request setting. Fixes in `reconcile()`; tests `test_recovery_accepts_live_getkernel_shapes`, `test_save_receipt_path_form_ref`.

## E. Live stress validation

Seven independent production-CLI processes (`stress_child.py`, which only timestamps `_Transport._call`; requests were not modified, retried or serialized) were launched at 08:30:21.805Z against the same ledger. All requested 300 s timeouts; workloads run ~100 s with 10 s heartbeats.

| Proc | PID | Run ID | Compute | SaveKernel HTTP interval (UTC 08:30) | Outcome / acceptance | Ref | Execution interval (in-kernel) | Terminal | Artifact sha256 |
|---|---|---|---|---|---|---|---|---|---|
| cpu01 | 21096 | `1741febb-3684-40ad-931b-f1037b43a4c9` | CPU | 24.727–26.385 | accepted 26.398Z | `run-1741febb…` v1 | 08:30:32.827–08:32:13.624 | COMPLETE | `7e4ca976…` |
| cpu02 | 21192 | `f943b164-ea7e-48f8-813a-d59f6b6d8232` | CPU | 24.716–26.236 | accepted 26.238Z | `run-f943b164…` v1 | 08:30:31.916–08:32:12.702 | COMPLETE | `ddcbcf2a…` |
| cpu03 | 22388 | — | CPU | none sent | refused locally `RATE_LIMIT` (exit 7) at preflight: account backoff from gpu01 | — | — | — | — |
| cpu04 | 10376 | `35242e53-606d-436a-abdc-beb2d49efbf9` | CPU | 24.675–26.293 | accepted 26.297Z | `run-35242e53…` v1 | 08:30:32.455–08:32:13.314 | COMPLETE | `3d278dca…` |
| cpu05 | 16592 | `e2ed559c-0992-4b93-ba5f-f9a2e4a8e094` | CPU | 24.820–26.448 | accepted 26.452Z | `run-e2ed559c…` v1 | 08:30:33.128–08:32:14.014 | COMPLETE | `9d41a319…` |
| gpu01 | 16560 | `c263c860-1406-4914-ba2e-64ffb053bb7b` | GPU | 24.868–25.198 | HTTP 429 → `REJECTED RATE_LIMIT`, hold released, backoff to 08:30:30.173Z | — | — | REJECTED | — |
| gpu02 | 17644 | `2ca32d6e-46c5-4fa6-8108-cd67e579f02c` | GPU T4×2 | 24.763–27.716 | accepted 27.733Z | `run-2ca32d6e…` v1 | 08:30:43.908–08:32:30.644 (2 × Tesla T4) | COMPLETE | `6b15a83e…` |

Queue observations: none attributable. No status read occurred between acceptance and 08:35:39Z, when all five were already `COMPLETE`. In-kernel start times show CPU runs starting 5–7 s and gpu02 16 s after acceptance. Logs and outputs were downloaded by exact version for all five.

Restart persistence (new process, 08:31:56Z, cached `slots`, `list`, `report`): same account ID; the same eight run IDs; holds CPU 4/5 occupied, GPU 1/2 occupied; no new submission or remote call.

Slot reuse (after terminal release to 0/0): two concurrent processes at 08:55:02Z; `reuse_cpu.py` → `60e78fb3-0255-4a4d-bd22-d630baa67d8c` (SaveKernel 08:55:02.844–04.331), `reuse_gpu.ipynb` → `87fd48d2-fc9d-4c87-8e51-9edfabb1b7a2` (SaveKernel 08:55:02.829–05.241), both new slugs, v1, `COMPLETE`. Executions 08:55:11.548–08:55:42.148 (CPU) and 08:55:19.354–08:56:06.825 (GPU, 2 × Tesla T4). Artifacts `592c260c…`, `c93cdd49…`. Deviation: these two submissions omitted `--key` and `--timeout-seconds 300`. No timeout was sent, so Kaggle's default session limit applied (see Section O.3; the earlier wording "workloads' default timeout" was inaccurate).

## F. Resource accounting (local ledger snapshots)

| Point | Time (UTC) | CPU held/limit | GPU held/limit | Source |
|---|---|---|---|---|
| Before smoke | 08:09:13 | 0/5 | 0/2 | `p4_baseline_slots_cached_json.json` |
| After smoke submission | 08:13:46 | 1 (UNCERTAIN) | 1 (UNCERTAIN) | submit envelopes (no separate slots snapshot) |
| After smoke completion | 08:28:10 | 0/5 | 0/2 | `p4_slots_after_recover.json` |
| Before stress | 08:28:39 | 0/5 | 0/2 | `p4_report_after.json` |
| During stress | 08:31:56 | 4/5 (occupied 4) | 1/2 (occupied 1) | `stress\restart_slots_cached_json.json` |
| After terminal reconciliation | 08:51:38 | 0/5 | 0/2 | `stress\terminal_report.json` |
| After slot reuse completion | 09:00:20 | 0/5 | 0/2 | `reuse\after_refresh.json` |
| Final closeout | 09:05:14 | 0/5 | 0/2 | `final\closeout_report_cached.json`: 10 runs, 9 accepted & completed, 1 rejected, 0 uncertain/active |

## G. Concurrency measurements

| Measurement | Value | Evidence |
|---|---|---|
| Peak simultaneous local holds | 6 (4 CPU + 2 GPU, DISPATCHING 08:30:24.868–25.198) | `dispatched_at` and receipt times; 4 CPU + 1 GPU held at 08:31:56 |
| Peak overlapping outbound SaveKernel requests | 6, common window 08:30:24.868–25.198 (0.330 s) | max start (gpu01) to min end (gpu01) of the six RPC intervals |
| Accepted workloads (stress) | 5 of 7 (4 CPU, 1 GPU) | exact v1 receipts |
| Observed running | 5 (in-kernel execution artifacts) | — |
| Max verified simultaneous remote execution | **5-way**: 4 CPU + 1 GPU, 08:30:43.908 – 08:32:12.702 (88.79 s) | latest start gpu02 43.908, earliest end cpu02 12.702 |
| Verified simultaneous CPU / GPU | 4 / 1 | same |

Timestamps are each kernel's own UTC clock; Kaggle hosts were not cross-synchronized, so overlap edges carry clock uncertainty, but the 88 s overlap far exceeds plausible skew. Seven-way execution is **not** verified: two workloads were never accepted.

## H. Provider behavior and limitations (measured this assignment)

- Capacity: no capacity (`Maximum batch … session count`) response was observed; historical 5 CPU / 2 GPU limits remain in `docs/kaggle-behavior.md`.
- Rate limit: one HTTP 429 on a SaveKernel during a burst of six. The Runner persisted an account backoff observed 08:30:25.173Z with `not_before` 08:30:30.173Z (a 5 s provider delay). The concurrent cpu03 was refused locally with zero sends. No retry occurred.
- Authentication: bearer introspection succeeded for every process; principal matched.
- Accelerator: every GPU run received 2 × Tesla T4 (`NvidiaTeslaT4`).
- Attachments: dataset paths under `/kaggle/input/datasets/OWNER/SLUG/`, model paths lowercase framework; `GetKernel` normalizes framework case.
- Version-specific retrieval: logs and outputs downloaded for exact v1 of all 9 accepted runs; SHA-256 recorded.
- Queueing: no queue delay observed in this assignment.
- Recovery: `GetKernel` lacks the requested session timeout (see D.5).
- Quota: see Section N.

## I. Resource consumption

| | CPU | GPU |
|---|---|---|
| Outbound SaveKernel attempts (authorized) | 6 (7) — smoke 1, stress 4, reuse 1 | 4 (4) — smoke 1, stress 2, reuse 1 |
| Accepted | 6 | 3 |
| Requested timeout bound | 5 × 300 s + 1 unbounded by request (reuse) | 2 × 300 s + 1 unbounded by request (reuse) |
| Actual in-kernel execution | all ≤ 101 s | all ≤ 108 s |

GPU quota `timeUsed` (account-wide, not attributable per run): ≈98 824.27 s before smoke and ≈98 891.42 s after smoke (pre-fix values reconstructed from the SDK-corrupted strings `12424.269.0s`/`12491.419.0s` modulo 86 400 s); 99 017.006 s after stress (raw wire, 08:33:32Z); 99 083.97 s after reuse (09:00:56Z). Total allowed 108 000 s; remaining 8 916.03 s; provider refresh `2026-12-12T00:00:00Z`. No queued, uncertain or unresolved workload remains.

## J. Final software changes (this assignment)

- `src/kaggle_runner/kaggle.py`: path-form `ref`; live `GetKernel` shapes in `reconcile()`; `Adapter.quota()` now returns `parse_quota()` of the raw wire body (`_duration`, `_timestamp`).
- `src/kaggle_runner/store.py`: GPU quota snapshot (`_gpu_quota`, `gpu_quota`, `record_quota`, `check_gpu_quota`, `quota_lock`, `QUOTA_FRESH_SECONDS`); GPU quota gate inside `reserve()`; `GPU_QUOTA_EXHAUSTED` event on a SaveKernel quota refusal in `settle()`; `gpu_quota` in every slots/report payload; `filelock(seconds=)`.
- `src/kaggle_runner/operations.py`: single-flight `Engine.quota()`; `_gpu_quota_gate()` and pre-network gate in `submit()`.
- `src/kaggle_runner/cli.py`: `slots --quota` records then reports; `gpu_quota` in JSON accounts view; `quota_line()` human rendering.
- Tests: `tests/test_runner_quota.py` (new, 12), `tests/test_adapter.py` (+2), `tests/test_runner_transfer.py` (quota gate assertion).
- Docs: `docs/cli-reference.md` (GPU quota section), `README.md`, `docs/kaggle-behavior.md` (live quota contract).
- Packaging: version `1.0.0`.
- Also in this commit (previous assignment, previously uncommitted): removal of `src/kaggle_agent/`, legacy tests and agent docs; P1 corrections; `tools/` offline harness. Diff: 45 tracked files changed, plus new tests/tools/reports.

## K. Final repository structure

```text
.gitignore  LICENSE  pyproject.toml  README.md
KaggleCLI-Runner-Design.md  SOFTWARE-CENTRIC-AUDIT.md  SOFTWARE-CENTRIC-IMPLEMENTATION-REPORT.md  STANDALONE-RUNNER-RELEASE-REPORT.md
docs/  capacity-observations.md  cli-reference.md  kaggle-behavior.md  maintainer-checklist.md  regression-transfer.md
src/kaggle_runner/  __init__.py  __main__.py  cli.py  errors.py  inputs.py  kaggle.py  operations.py  store.py
tests/  bench_runner_store.py  runner_cli_fake.py  runner_cli_http.py  test_adapter.py  test_runner_acceptance.py
        test_runner_accounts.py  test_runner_cli.py  test_runner_commands.py  test_runner_inputs.py  test_runner_operations.py
        test_runner_quota.py  test_runner_reliability.py  test_runner_store.py  test_runner_transfer.py
        test_runner_transport_concurrency.py  fixtures/ (3 sanitized provider fixtures)
tools/  offline_guard.py  offline_tests.py  verify_wheel.py
```

`src/kaggle_agent/` is absent; no harness, objective, DoD or Codex/Cursor production integration remains. `tools/offline_guard.py` mentions `kaggle_agent` only to forbid importing it. Historical audit documents are retained as history. `.gitignore` still excludes `.env`, `kaggle.json`, runtime output and build products; `.env` is ignored and unstaged; the production ledger lives under `%LOCALAPPDATA%` outside the repository.

## L. Remaining limitations

1. Seven-way remote execution not observed (5-way verified); budget exhausted for GPU, no further wave authorized.
2. Live overflow probe (`LOCAL_CAPACITY` with zero sends) not performed: pools never reached 5/5 + 2/2 live. Offline seven-process production-transport acceptance remains the authoritative test.
3. Provider HTTP 429 on one of six simultaneous SaveKernel calls: concurrent submission bursts can be throttled by Kaggle; the Runner fails closed and does not retry.
4. Remote queueing not observed in this assignment.
5. `sessionTimeoutSeconds` is not readable back from Kaggle.
6. GPU quota refresh behavior not observed live (Section N).
7. No remote cancellation (unchanged product limitation).

## M. Release decisions

| Area | Decision | Evidence |
|---|---|---|
| Standalone package installation | GO | Section B |
| Offline correctness | GO | 72/72, wheel verified |
| Live CPU execution | GO | 6 accepted, all COMPLETE with artifacts |
| Live GPU execution | GO | 3 accepted, 2 × T4 each, COMPLETE |
| Mixed-resource local admission | GO | 7 concurrent processes, independent pools, persisted holds, restart verified |
| Production transport concurrency | GO | 6 overlapping real SaveKernel requests; exactly one send per admitted intent; 429 handled without retry |
| Seven-way remote execution | CONDITIONAL GO | 5-way verified; 7-way not observed (provider 429, not a Runner defect) |
| Artifact retrieval | GO | exact-version logs/outputs for 9 runs, hashes recorded |
| Reporting | GO | slots/list/report/refresh consistent, cached and live |
| Recovery reliability | GO | both smoke runs recovered from uncertain receipts without resubmission |
| Multi-account architectural extensibility | GO (architectural) | account-scoped holds, backoff and quota; synthetic multi-account tests; CLI exposes one account by design |
| GPU quota management | GO (offline), live read-only verified | Section N |
| **Stable release readiness** | ~~CONDITIONAL GO~~ → **GO** (Section O) | 7-way execution is provider-throttled, not a software defect; quota recovery defects fixed in `f9de3bf` |

## N. GPU Quota Management

### N.1 Audit of the pre-existing implementation

| Capability | Before this change | Evidence |
|---|---|---|
| Total / used / remaining quota | Not modelled. `slots --quota` printed the SDK's dict; no remaining value | `kaggle.py` `Adapter.quota()` returned `ApiGetAcceleratorQuotaStatisticsResponse.from_dict(reply).to_dict()` |
| Refresh timestamp | Passed through only | same |
| Observation timestamp / freshness | None | — |
| Exhaustion detection | Only classification of a SaveKernel refusal message matching `gpu … quota` as `GPU_QUOTA` (exit 4) | `kaggle.py` `_reason()`; `cli.py` `submission_result()` |
| Persistent account-scoped observations | None; the quota read was not stored | — |
| Re-entry after refresh | None (no gate existed to re-enter) | — |
| Exhaustion vs slots vs rate limiting | Partially: `GPU_QUOTA` did not gate slots or set backoff | `test_capacity_feedback_isolation_and_quota_not_slots`; `_Transport._call` excludes `GPU_QUOTA` from 429 backoff |

The pre-existing read was also **wrong**: the SDK's `TimeDeltaSerializer` round-trip discards whole days. Live, the same reply rendered `totalTimeAllowed` `108000s` as `21600s` and `timeUsed` `99017.006s` as the invalid string `12617.6.0s` (`evidence\quota\probe_1_raw.json` vs `pre_fix_slots_quota.json`).

### N.2 Actual Kaggle quota contract (kagglesdk 0.1.38, read-only live call)

`KernelsApiService/GetAcceleratorQuotaStatistics` (no request fields). The SDK class `ApiAcceleratorQuota` declares `time_used`, `time_reserved`, `total_time_allowed`, `minimum_time_allowed`, `is_pay_to_scale_enabled` and `has_ever_run`; its docstrings describe a weekly window. Raw live reply, 2026-12-10T08:33:32Z:

```json
{"quotaRefreshTime": "2026-12-12T00:00:00Z",
 "gpuQuota": {"timeUsed": "99017.006s", "timeReserved": "0s", "totalTimeAllowed": "108000s",
              "minimumTimeAllowed": "108000s", "hasEverRun": true},
 "tpuQuota": {"timeUsed": "0s", "timeReserved": "0s", "totalTimeAllowed": "72000s", "minimumTimeAllowed": "72000s"}}
```

| Value | Provided by Kaggle? | Runner field |
|---|---|---|
| Quota amount | yes, `gpuQuota.totalTimeAllowed` | `total_seconds` |
| Used | yes, `timeUsed` | `used_seconds` |
| Reserved by running sessions | yes, `timeReserved` | `reserved_seconds` |
| Minimum guaranteed | yes, `minimumTimeAllowed` | `minimum_seconds` |
| Remaining | **no** — derived as `max(0, total − used)`, null if either is absent | `remaining_seconds` |
| Refresh time | yes, top-level `quotaRefreshTime` | `refresh_at` |
| Pay-to-scale | proto3 default false omitted | not used |

The query consumed no GPU execution. Nothing is hardcoded: no 30-hour value, weekday or reset time appears in source; a missing field is stored as null and availability becomes `unknown`.

### N.3 Implementation

Minimal, inside existing modules, no schema migration — observations are account-scoped rows in the existing `events` table, like the provider backoff:

- `GPU_QUOTA_OBSERVED` — JSON of the five provider values; `GPU_QUOTA_READ_FAILED` — error code; `GPU_QUOTA_EXHAUSTED` — run-attributed SaveKernel quota refusal (`store.py` `settle()`).
- Snapshot (`store.py` `_gpu_quota`): `scope`, `account_id`, `category: gpu`, `source` (`GetAcceleratorQuotaStatistics` | `SaveKernel` | null), `availability` (`available` | `exhausted` | `unknown`), `total/used/reserved/minimum/remaining_seconds`, `refresh_at`, `observed_at`, `age_seconds`, `fresh_for_seconds` (300), `freshness` (`never_observed` | `fresh` | `stale`), `refresh_due`, `recheck_due`, `last_read_error`, `exhausted_by`. The newest provider evidence wins: a later quota observation supersedes an earlier SaveKernel refusal and vice versa.
- Gate: GPU `submit` checks the cached snapshot **before** creating an adapter (no token introspection, no network) and again inside the `reserve()` transaction. Exhausted → `GPU_QUOTA_EXHAUSTED`, exit 4, no ledger row, no send. CPU never consults quota.
- Refresh policy (`operations.py`; **revised in `f9de3bf`, see O.2**): no quota call on ordinary submissions. Once `refresh_at` has passed and availability is still exhausted, the next GPU submit performs **one** targeted recheck per refresh boundary (`recheck_due` requires the last quota check to predate `refresh_at`). Only a provider observation with remaining time reopens GPU submission; local time never replenishes quota. A failed read is recorded and leaves availability unchanged. Stale and unknown observations are reported but do not block (SaveKernel stays authoritative). No automatic submission, scheduling or retry exists.
- Concurrency: `Engine.quota()` takes a per-account file lock (`store.quota_lock`, up to 45 s) and compares the event sequence seen before waiting; waiters reuse the recorded result (`queried: false`) instead of issuing another call. An active provider backoff blocks the read without recording a failure.
- Distinctions: execution refresh (`kgr refresh`) never queries quota; quota refresh (`kgr slots --quota`) never changes runs; provider backoff expiry is time-based and account-wide (`provider_throttle`); hold release requires exact terminal evidence. A SaveKernel quota refusal records no backoff and does not gate slots.

### N.4 CLI semantics

| Command | Queries quota? | Quota output |
|---|---|---|
| `kgr slots --quota [--json]` | **Yes** — the explicit refresh; single-flight | `gpu_quota` (new observation) + `quota: {queried, observed_at}` |
| `kgr slots --cached`, `kgr report --cached`, `kgr list` | No (no adapter constructed) | cached `gpu_quota` |
| `kgr slots`, `kgr report`, `kgr refresh` | No (reconcile runs only) | cached `gpu_quota` |
| `kgr submit --compute gpu` | Only the one post-`refresh_at` recheck while exhausted | `GPU_QUOTA_EXHAUSTED` if gated |

JSON exposes `gpu_quota` at top level and in `accounts[0].gpu_quota`. Human output prints one line from the same object, e.g. (live, 08:51:06Z): `GPU quota available (fresh, source GetAcceleratorQuotaStatistics, observed 2026-12-10T08:51:04.896618Z): used 27.50h of 30.00h; remaining 2.50h; reserved 0.00h; provider refresh 2026-12-12T00:00:00.000000Z`. The 30.00h is the provider's `108000s`, not a constant.

### N.5 Offline regression tests (`tests/test_runner_quota.py`, synthetic clock via patched `store.now`, mocked provider; all pass)

| Required scenario | Test |
|---|---|
| Live wire shape, no SDK corruption | `test_live_wire_shape_parsed_without_sdk_duration_corruption` |
| Missing or malformed responses | `test_missing_or_malformed_responses` (absent fields → unknown/null; bad durations, `12617.6.0s`, negatives, numbers, naive/word timestamps → `MALFORMED_QUOTA` recorded) |
| Fresh available; stale observations | `test_fresh_available_and_stale_observations` |
| Exhausted with free GPU slots; CPU while exhausted | `test_exhausted_with_free_slots_never_contacts_provider_and_cpu_continues` (no adapter built, no send) |
| Available quota with saturated slots | `test_available_quota_with_saturated_slots` (`LOCAL_CAPACITY`) |
| Refresh timestamps; before/after boundary; replenishment | `test_refresh_boundary_one_recheck_and_replenishment` (1 µs before: cached only; at boundary: one recheck; still exhausted → no further calls; explicit `--quota` replenishment) |
| Replenishment observed from the provider on recheck | `test_recheck_replenishes_automatically_only_from_provider` |
| Failed quota refresh | `test_failed_refresh_retains_exhaustion` |
| Restart persistence; CLI consistency | `test_restart_persistence_and_cli_consistency` (cached commands build no adapter; `refresh` makes 0 quota calls; reopened store) |
| Concurrent quota queries | `test_concurrent_quota_queries_single_flight` (6 threads → 1 provider call) |
| Account isolation | `test_account_isolation` |
| Quota exhaustion vs rate limiting | `test_quota_rejection_vs_rate_limit` (SaveKernel `GPU_QUOTA` gates GPU only, no backoff; 429 backoff blocks both pools and leaves quota unchanged; no quota read during backoff) |

Cross-process single-flight uses the same Windows `msvcrt` file lock as the sender lock, already covered across processes by existing tests; the new test exercises it from threads of one process.

### N.6 Live read-only observations

| Time (UTC) | Path | used s | total s | remaining s | refresh |
|---|---|---|---|---|---|
| 08:33:32 | raw probe (`quota_probe.py`) | 99 017.006 | 108 000 | 8 982.994 | 2026-12-12T00:00:00Z |
| 08:51:04 | `kgr slots --quota` (fixed) | 99 017.006 | 108 000 | 8 982.994 | same |
| 09:00:56 | `kgr slots --quota` after reuse GPU | 99 083.97 | 108 000 | 8 916.03 | same |

All `availability: available`. Exhaustion, the refresh boundary and replenishment were **not** observed live; they are verified offline only. Weekly refresh behavior is therefore not claimed as live-verified.

### N.7 Remaining provider limitations

- No remaining-quota field; remaining is derived. `timeReserved` is reported but not subtracted (its relation to `timeUsed` is undocumented).
- The exact SaveKernel quota-refusal message has not been observed; classification relies on the existing `gpu … quota` pattern.
- `isPayToScaleEnabled` is not interpreted; an account with pay-to-scale may run beyond `totalTimeAllowed`, and the Runner would then only gate on SaveKernel refusals or zero remaining.
- `quotaRefreshTime` semantics after the boundary (whether Kaggle updates immediately) are unobserved.
- The 300 s freshness window is a reporting convention, not a provider guarantee.

## O. Final release verification (no additional CPU/GPU consumption)

Scope: the published candidate `c42b2c6`. This verification made no submissions, no provider quota reads and no other remote calls. Evidence comes from the pinned SDK source, retained sanitized evidence, the production ledger (read-only) and offline tests. Before changes, the working tree was clean and `HEAD` = `origin/main` = `c42b2c6527c9d4590a800aeb7d0879318aa9aabb`.

### O.1 Final GPU quota semantics

Source: SDK `kagglesdk 0.1.38` `kernels_api_service.py` (`ApiGetAcceleratorQuotaStatisticsResponse`, `ApiAcceleratorQuota`) and the raw live reply in N.2.

| Quantity | Wire field | SDK documentation | Runner field | Verified |
|---|---|---|---|---|
| Total allowed | `gpuQuota.totalTimeAllowed` (`"108000s"`) | "Quota the user is allowed in the current weekly window" | `total_seconds` = 108000.0 | live + offline |
| Used | `gpuQuota.timeUsed` (`"99017.006s"`) | "Quota consumed in the current weekly window" | `used_seconds` | live + offline |
| Reserved | `gpuQuota.timeReserved` (`"0s"`) | "Quota reserved by currently-running sessions" | `reserved_seconds` | live value 0 only |
| Minimum guaranteed | `gpuQuota.minimumTimeAllowed` | "Minimum guaranteed weekly quota" | `minimum_seconds` | live |
| Refresh timestamp | top-level `quotaRefreshTime` (`"2026-12-12T00:00:00Z"`) | "Time at which the weekly quota window resets" | `refresh_at` (UTC, µs) | live; offsets and nanoseconds offline |
| Durations ≥ 24 h | proto3 duration strings | SDK `TimeDeltaSerializer` corrupts them (N.1) | parsed from raw strings by `kaggle.parse_quota` | 108000 s, 172800.5 s, 259200 s offline; 108000 s live |
| Remaining | not provided | — | `remaining_seconds = max(0, total − used)`; null if either is absent | derived |

**Reserved semantics: not established.** The only live observation is `timeReserved = 0s` with no session running. The SDK says only "reserved by currently-running sessions", and no observation shows whether that time is later counted in `timeUsed`, double-counted, or released. The Runner therefore:
- exposes `reserved_seconds` separately in JSON and human output;
- never subtracts it from, or adds it to, `remaining_seconds`;
- never uses it to decide availability.

New test `test_reserved_is_reported_separately_and_long_durations_exact` asserts this: with 90000 s reserved, remaining stays `total − used`.

**Remaining is not a dispatch guarantee.** `remaining_seconds` is the provider's total minus the provider's used time. Kaggle publishes no remaining or dispatchable value. Running sessions, accounting delay and pay-to-scale (`isPayToScaleEnabled`, not interpreted) can make the usable amount differ. Availability `exhausted` comes only from `remaining ≤ 0` or from a SaveKernel quota refusal. A positive remaining value never overrides a SaveKernel refusal, and SaveKernel stays authoritative. `docs/cli-reference.md` now says this explicitly.

### O.2 Quota refresh reliability: defects found and fixed (`f9de3bf`)

Checking `c42b2c6` against the required edge cases found three defects. All are confirmed by new tests that **fail on `c42b2c6`** and pass on `f9de3bf`:

| # | Defect on `c42b2c6` | Consequence | Fix |
|---|---|---|---|
| Q1 | `recheck_due` required that the last check of any kind predate `refresh_at`. A **failed** post-refresh recheck therefore counted as that boundary's only check. | One transient error after the refresh disabled automatic recovery until the next `refresh_at`. Recovery was still possible through an explicit `slots --quota`. | Only a **successful** read made after `refresh_at` ends automatic rechecks. After a failed read, the next recheck waits at least 300 s (`QUOTA_FRESH_SECONDS`), which keeps request frequency bounded. |
| Q2 | Any successful read replaced the snapshot, even one reporting an **earlier** quota window (`quotaRefreshTime` earlier than recorded). | A stale or out-of-order provider reply could clear a newer confirmed exhaustion. | `record_quota` rejects it as `OUTDATED_QUOTA`, recorded as a failed read. Availability does not change. |
| Q3 | Precedence between a quota read and a SaveKernel quota refusal was decided by record order. A read **requested before** a refusal but recorded after it cleared the refusal. | The account could reopen on evidence older than the refusal. | The observation stores its `requested_at`. A refusal at or after that time keeps priority, and a tie fails closed. Older rows fall back to their record time. No schema migration. |

Also hardened: concurrent submit gates that reach the same recheck decision now pass the snapshot sequence they saw to `Engine.quota`. Callers that arrive while another caller holds the lock reuse its result instead of reading again.

Edge-case results (`tests/test_runner_quota.py`, synthetic clock, mocked provider, no sockets):

| Required case | Test(s) | Result |
|---|---|---|
| Refresh timestamp passes | `test_refresh_boundary_one_recheck_and_replenishment` (1 µs before: cached only; at boundary: `recheck_due`) | pass |
| First recheck succeeds | `test_recheck_replenishes_automatically_only_from_provider` | pass |
| First recheck fails (no permanent block) | `test_failed_refresh_retains_exhaustion` + **new** `test_failed_recheck_is_retried_later_and_recovery_proceeds`: failure at boundary → no read at +299.999999 s → recheck at +300 s → replenished, GPU submit sent | pass (new test fails on `c42b2c6`) |
| Outdated provider observation | **new** `test_outdated_window_cannot_overwrite_newer_evidence`; **new** `test_read_requested_before_savekernel_refusal_cannot_clear_it` | pass (both fail on `c42b2c6`) |
| Refresh timestamp absent | **new** `test_absent_refresh_time_never_auto_rechecks`: one year later, still exhausted with no automatic read; only an explicit read restores | pass |
| Simultaneous rechecks | `test_concurrent_quota_queries_single_flight` (6 → 1 read); **new** `test_simultaneous_rechecks_share_one_provider_read` (6 gate callers → 1 recheck read) | pass |
| Provider Retry-After active | **new** `test_retry_after_defers_recheck_without_recording_a_failure` (no read, no failure recorded, `recheck_due` kept; read after backoff expiry); `test_quota_rejection_vs_rate_limit` | pass |
| Still exhausted after expected refresh | **new** `test_still_exhausted_after_refresh_waits_for_next_provider_boundary`: no reads within the new window; one read at the new `refresh_at` | pass |
| Later valid observation confirms replenishment | the tests above plus `test_refresh_boundary_one_recheck_and_replenishment` | pass |

Invariants checked by the suite:
- No automatic submission or resubmission occurs; recheck only happens inside a user-invoked GPU `submit`.
- CPU is unaffected.
- Account isolation holds (`test_account_isolation`).
- Local time alone never restores quota.

### O.3 Submission contract on the reuse runs

| Question | Finding | Evidence |
|---|---|---|
| Invocation | `submit <file> --compute cpu` / `--compute gpu`, then `--json`: no `--key`, no `--timeout-seconds` | `reuse\cpu.events.jsonl`, `reuse\gpu.events.jsonl` (`argv` recorded by `stress_child.py`) |
| Origin | One-off PowerShell `Start-Process` command typed by the validator. `stress_driver.py` (the stress wave) always passes `--timeout-seconds 300 --key kgr1210-stress-*`. | driver source; transcript |
| Effective timeout (ledger) | `timeout_seconds = null` for runs `60e78fb3` and `87fd48d2`; 300 for all eight other runs | production ledger, read-only |
| Serialized timeout | Not sent. `Adapter.push` sets `session_timeout_seconds` only when not null. SDK `to_dict()` omits the unset field (offline check: no `sessionTimeoutSeconds` key; set → `{"sessionTimeoutSeconds": 300}`). Kaggle's default session limit applied. `GetKernel` cannot read the value back (D.5). | `kaggle.py` `push`; SDK |
| Actual execution | CPU 30.6 s (08:55:11.548–08:55:42.148), GPU 47.5 s (08:55:19.354–08:56:06.825); both `COMPLETE`. Workloads were fixed-length (30 s / 45 s) with no unbounded loop. | in-kernel logs; N.6 quota delta 66.96 s between reads |
| Caller key | `key = NULL`. No local replay protection for these two intents. Each process sent exactly one SaveKernel with no retry. `UNIQUE(account_id,key)` permits multiple NULLs, which is the documented contract (`--key` is optional). | ledger; events files |
| Production Runner defect? | **No.** Omitting both options is valid CLI usage, and the Runner did exactly what the arguments requested. | — |
| Budget | **Not violated by count:** SaveKernel CPU 6 of 7, GPU 4 of 4. The 300 s per-run bound was **not requested** for these two runs. Actual consumption (≈31 s, ≈48 s) stayed well inside it, so no extra quota was consumed. | Section I |
| Classification | **VALIDATION PROCEDURE DEFECT** | — |

Correction: the validation wrapper `kgr-validation\stress_child.py` now refuses any `submit` without both `--key` and `--timeout-seconds`. It exits 2 before importing the Runner. This was verified offline: the reuse argv is refused, logged as `refused_incomplete_submit_contract`, and nothing is sent. Section E's wording was corrected. The submissions were not repeated.

### O.4 Final source and release audit

| Item | Result |
|---|---|
| Candidate vs working tree | `c42b2c6` = `origin/main`, clean tree before changes. Follow-up commit `f9de3bf` (4 files: `store.py`, `operations.py`, `tests/test_runner_quota.py`, `docs/cli-reference.md`). No amend or rewrite. |
| Offline suite, isolated (`tools\offline_tests.py`, network denied incl. children) | discovered **80**, passed 80, failures 0, errors 0, skips 0, wall 83.7 s, exit 0 |
| Offline suite, in place (`-m unittest discover -s tests -p "test_*.py"`) | Ran 80, OK, 78.4 s, exit 0 |
| 72 → 80 | +8 quota tests (O.2). All 72 originals pass; two assertions were tightened (a quota read tied in time with a refusal now fails closed). |
| Wheel (`tools\verify_wheel.py`) | `kaggle_cli_runner-1.0.0-py3-none-any.whl`, 8 modules, `kagglesdk==0.1.38`, `requests<3,>=2.32.5`, help lists 12 commands, exit 0 |
| Installed identity | `kaggle-cli-runner 1.0.0`, editable at the repository; `kaggle_runner` imports from `src`; one `kgr.exe`; `pip check` clean |
| Public CLI contract | Unchanged: no new commands, options, exit codes or JSON fields. The internal `requested_at` stays in the event evidence and is not in `gpu_quota`. `OUTDATED_QUOTA` is a new `reason_code` value on a failed explicit quota read (exit 7, the existing provider-read class). |
| Credential redaction | Unchanged. `Authorization` is session-only and `trust_env=False`; JSON evidence carries no tokens (offline tests). The validation wrapper logs no headers or bodies. |
| Account-scoped persistent state | All quota events are keyed by `account_id`. The production ledger read with the new code gives: `available`, used 99083.97 s, reserved 0, remaining 8916.03 s, refresh `2026-12-12T00:00:00Z`, CPU/GPU held 0/0. Existing rows read correctly; no migration. |
| Provider backoff | Account-wide, monotonic, blocks quota reads without recording a failure (new test) |
| Independent CPU/GPU admission | Unchanged; quota gates GPU only (tests) |
| Exact-version reconciliation, artifact integrity | Unchanged code paths; the suite passes |
| Report accuracy | Corrected: E (reuse timeout wording), I (timeout bound), M (decision), N.3 (refresh policy). Section N.5 lists the original 12 tests; O.2 adds 8. |

### O.5 Classification of every remaining limitation

| # | Limitation | Class |
|---|---|---|
| 1 | Q1–Q3 quota-recovery defects in `c42b2c6` | SOFTWARE DEFECT — **fixed** in `f9de3bf` |
| 2 | Reuse runs omitted `--key` and `--timeout-seconds 300` | VALIDATION PROCEDURE DEFECT — wrapper corrected; no budget overrun |
| 3 | Seven-way remote execution not observed (5-way verified) because of HTTP 429 on one of six simultaneous SaveKernel calls | PROVIDER LIMITATION. Local 7-way admission and transport concurrency are correct (offline 7-process acceptance; live 6 overlapping sends, failed closed with no retry). |
| 4 | Live overflow probe (`LOCAL_CAPACITY` with zero sends) not run live | VALIDATION PROCEDURE DEFECT (a consequence of #3 and the exhausted budget); covered offline |
| 5 | `sessionTimeoutSeconds` not readable from `GetKernel` | PROVIDER LIMITATION |
| 6 | Semantics of `timeReserved` (included in `timeUsed` or not) | UNVERIFIED PROVIDER BEHAVIOR — exposed separately, not subtracted |
| 7 | No provider remaining or dispatchable quota field; `remaining_seconds` is derived | PROVIDER LIMITATION |
| 8 | Weekly quota refresh, `quotaRefreshTime` update timing, and live exhaustion/replenishment | UNVERIFIED PROVIDER BEHAVIOR — offline only, **not claimed live** |
| 9 | Exact SaveKernel quota-refusal message text | UNVERIFIED PROVIDER BEHAVIOR — matched by the existing `gpu … quota` pattern |
| 10 | `isPayToScaleEnabled` not interpreted | INTENTIONALLY DEFERRED FEATURE |
| 11 | Remote queueing not observed | UNVERIFIED PROVIDER BEHAVIOR |
| 12 | Concurrent-burst throttling (429) | PROVIDER LIMITATION — the Runner fails closed and does not retry |
| 13 | No remote cancellation | INTENTIONALLY DEFERRED FEATURE |
| 14 | Single configured account in the CLI (multi-account is architectural only) | INTENTIONALLY DEFERRED FEATURE |
| 15 | 300 s freshness window and 300 s retry spacing after a failed recheck are local conventions | INTENTIONALLY DEFERRED FEATURE (not provider-derived) |

No open SOFTWARE DEFECT remains.

### O.6 Release decision for `1.0.0`

**GO.** The final software release candidate is `f9de3bfcc22e618845f9ce71e5e33f0291c68d5c` (`f9de3bf`). The documentation-only commit that adds this section sits directly on top of it and changes no source or tests. Tag that report commit, the head of `main`.

Basis:
- All 80 offline tests pass, isolated and in place.
- The wheel and installed distribution are verified.
- Live CPU and GPU end-to-end execution, exact-version recovery and artifact retrieval are verified (9 accepted runs).
- Local mixed 5+2 admission is correct.
- The only live shortfall (7-way execution) is provider throttling, which the Runner handled correctly.
- The quota defects found in this verification are fixed and regression-tested.
- Unverified provider behaviours (#6, #8, #9, #11) are documented and never relied on to admit work.

This verification consumed no CPU or GPU execution. The stable tag has **not** been created.
