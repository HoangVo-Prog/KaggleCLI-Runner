# CLI reference

This is the authoritative reference for the public `kgr` command-line interface of KaggleCLI-Runner 1.0.0. It is derived from `src/kaggle_runner/cli.py` and the operations behind it. `kgr COMMAND --help` prints the parser's own syntax summary.

- [Invocation](#invocation)
- [Environment variables](#environment-variables)
- [Output envelope](#output-envelope)
- [Command behavior matrix](#command-behavior-matrix)
- [Commands](#commands): [configure](#configure) · [auth](#auth) · [validate](#validate) · [submit](#submit) · [slots](#slots) · [list](#list) · [report](#report) · [status](#status) · [refresh](#refresh) · [logs](#logs) · [output](#output) · [recover](#recover)
- [Run view fields](#run-view-fields)
- [Pool and quota fields](#pool-and-quota-fields)
- [Exit codes](#exit-codes)
- [Reason codes](#reason-codes)

## Invocation

```text
kgr COMMAND [ARGUMENTS] [--json]
python -m kaggle_runner COMMAND [ARGUMENTS] [--json]
```

- There are **no global options** other than `-h/--help`. `--json` belongs to each command and must appear **after** the command name. `kgr --json slots` is rejected with `INVALID_INPUT` (exit 2).
- Options and positional arguments of a command may be given in any order after the command name.
- `--help` prints usage and exits `0` without an envelope.
- An argument error never echoes the offending value, so a mistyped secret is not printed. The result is `INVALID_INPUT`, exit 2.
- Timestamps that you supply (`--since`, `--until`, `--evidence-at`, `--fenced-at`) must be ISO 8601 with an explicit time zone, for example `2026-12-10T08:00:00Z` or `2026-12-10T15:00:00+07:00`. They are normalized to UTC with microsecond precision.

## Environment variables

| Variable | Used by | Meaning |
|---|---|---|
| `KAGGLE_API_TOKEN` | Every command that contacts Kaggle | Bearer token of the configured account. Must be non-empty and contain no whitespace; otherwise `TOKEN_REQUIRED` (exit 3). |
| `LOCALAPPDATA` | Every command except `validate` | Absolute base directory. State lives in `%LOCALAPPDATA%\KaggleCLI-Runner`. A missing or relative value gives `STORAGE_ROOT` (exit 10). |
| `USERNAME`, `USER`, `LOGNAME` | `recover --disposition` | Operator attribution recorded with the finding, tried in this order and then the Windows account name; otherwise `OPERATOR_UNKNOWN`. |

No other configuration source exists. The Runner does not read `kaggle.json`, `.env`, `KAGGLE_USERNAME`, `KAGGLE_KEY`, proxy variables or project configuration files.

## Output envelope

Without `--json`, output is a human-readable rendering of the same data. With `--json`, exactly one JSON object is printed (ASCII-escaped):

| Field | Always present | Meaning |
|---|---|---|
| `schema_version` | yes | `1` |
| `operation` | yes | Command name, or `null` if it could not be determined |
| `account` | yes | `{account_id, username}` of the configured account, or `null` |
| `run_id` | yes | Run concerned by the operation, or `null` |
| `success` | yes | `true` when the operation completed (exit 0) |
| `reason_code` | yes | `OK`, or a [reason code](#reason-codes) |
| `error` | on failure | Safe diagnostic message; never contains tokens, raw provider bodies or signed URLs |
| `generated_at` | yes | UTC time this result was produced locally (not a Kaggle observation time) |

Inspection commands that reconcile with Kaggle (`slots`, `report`, `list`, `status`, `refresh`) also return the following fields:

| Field | Meaning |
|---|---|
| `cached` | `true` when no remote reads were attempted |
| `partial` | `true` when at least one scoped read failed; the last good local data is still returned |
| `errors` | List of `{account_id, run_id, code, message, exit_code}`, plus `skipped`, `at` and `revision` where applicable |

If `partial` is true, the command exits `3` when any failure was an authentication failure and `7` otherwise. `reason_code` names that failure. Always inspect `errors`, not only the exit code.

## Command behavior matrix

"Contacts Kaggle" refers to the default (non-`--cached`) behavior. "Credentials" means `KAGGLE_API_TOKEN` is needed whenever a remote call is actually made. For `slots`, `report`, `status` and `refresh`, that happens only when there are outstanding runs to reconcile.

| Command | Credentials | Contacts Kaggle | Mutates local state | Can submit a workload | Can modify remote state |
|---|---|---|---|---|---|
| `configure` | no | no | yes (account, limits) | no | no |
| `auth check` | yes | yes (token introspection) | no | no | no |
| `validate` | no | no | no (no ledger needed) | no | no |
| `submit` | yes | yes | yes | **yes** | **yes** (creates a public kernel) |
| `slots` | when outstanding runs exist, or with `--quota` | yes, unless `--cached` | yes (observations, quota) | no | no |
| `list` | no | no (always cached) | no | no | no |
| `report` | when outstanding runs exist | yes, unless `--cached` | yes (observations) | no | no |
| `status` | when the run is outstanding | yes, unless `--cached` | yes (observations) | no | no |
| `refresh` | when outstanding runs exist | yes | yes (observations, phase changes) | no | no |
| `logs` | yes | yes | yes, with `--out` (artifact record) | no | no |
| `output` | yes | yes (including signed downloads) | yes (artifact record, files) | no | no |
| `recover` | for run reconciliation | for run reconciliation | yes (phases, fences, findings) | no | no |

No command resubmits, cancels, edits or deletes anything on Kaggle.

## Commands

### configure

```text
kgr configure --owner USERNAME [--cpu-limit N] [--gpu-limit N] [--json]
```

Registers the single account of this installation, or adjusts its limits.

| Option | Required | Default | Rules |
|---|---|---|---|
| `--owner` | yes | — | Kaggle username, `[A-Za-z0-9_-]+`; compared case-insensitively |
| `--cpu-limit` | no | `5` on first registration, otherwise unchanged | Integer from 0 to 5 |
| `--gpu-limit` | no | `2` on first registration, otherwise unchanged | Integer from 0 to 2 |

- Creates the state directory and ledger on first use. Makes no remote call and needs no token.
- A different `--owner` after registration fails with `ACCOUNT_CONFLICT` (exit 5).
- Lowering a limit never releases or terminates existing runs. A lowered limit only blocks new admissions, and runs already reserved above the new limit are blocked before dispatch with `LOCAL_CAPACITY`.
- Output: `account`, plus pool and quota fields as in [`slots`](#slots).

```powershell
kgr configure --owner example-user
kgr configure --owner example-user --gpu-limit 1 --json
```

### auth

```text
kgr auth check [--json]
```

Verifies that `KAGGLE_API_TOKEN` is active and belongs to the configured username (Kaggle `IntrospectToken`).

- Errors: `NOT_CONFIGURED` (2), `TOKEN_REQUIRED` (3), `PRINCIPAL_MISMATCH` (3), `AUTH_FAILED` (3), `RATE_LIMIT` (7, active provider backoff), `REMOTE_SERVICE` (7).
- Output: `verification: {account_id, username}`. No credential material is ever returned.

### validate

```text
kgr validate PATH --compute {cpu,gpu} [--dataset REF]... [--model REF]... [--timeout-seconds N] [--json]
```

Validates a submission completely offline. It needs no configuration, ledger or token, and it never executes the source.

| Argument | Required | Rules |
|---|---|---|
| `PATH` | yes | Regular `.py` or `.ipynb` file (case-insensitive suffix), UTF-8, not blank |
| `--compute` | yes | `cpu` or `gpu` |
| `--dataset` | no, repeatable | `OWNER/DATASET` |
| `--model` | no, repeatable | `OWNER/MODEL/FRAMEWORK/VARIATION/VERSION`, where `VERSION` is a positive integer |
| `--timeout-seconds` | no | Positive integer |

All validation rules are in [Inputs and artifacts](inputs-and-artifacts.md#source-validation). Failures return `INVALID_INPUT` (exit 2).

Output: `input: {source_name, kind, compute, datasets, models, timeout_seconds, sha256, fingerprint}`. `kind` is `script` or `notebook`. `sha256` hashes the exact file bytes. `fingerprint` identifies the complete submission intent: source hash, generated settings and timeout.

### submit

```text
kgr submit PATH --compute {cpu,gpu} [--dataset REF]... [--model REF]... [--timeout-seconds N] [--key KEY] [--json]
```

Validates the input exactly like `validate`, then admits and sends **one** public, internet-enabled workload.

| Option | Default | Meaning |
|---|---|---|
| `--key` | none | Caller key, a non-empty string of at most 200 characters, unique per account. Enables replay protection. |
| `--timeout-seconds` | not sent | Requested Kaggle session timeout. When omitted, no timeout is sent and Kaggle's default applies. |

The processing order is described in full in [Execution lifecycle](execution-lifecycle.md):

1. **Caller-key replay.** If `--key` already exists, the existing run is returned without any remote call, provided the fingerprint matches (`KEY_CONFLICT` otherwise).
2. **GPU quota gate** (GPU only). Confirmed exhaustion fails with `GPU_QUOTA_EXHAUSTED` before any network call, except for the targeted recheck described in [Resource management](resource-management.md#when-a-gpu-submission-rechecks-quota).
3. **Authentication** (`IntrospectToken`).
4. **Preflight reconciliation** of outstanding runs in the same pool. An authentication failure or rate limit here aborts with no workload sent.
5. **Reservation** in one SQLite transaction: provider backoff, GPU quota, duplicate-intent protection, pool fence, local capacity and capacity gate.
6. **Dispatch** of exactly one `SaveKernel` request, with no automatic retry.

Exit status and `reason_code` reflect the **recorded** outcome:

| Recorded outcome | Exit | `reason_code` |
|---|---|---|
| Accepted (`TRACKED`), or a replay of a run that was already accepted or finished | 0 | `OK` |
| Accepted with a contract mismatch (Kaggle reported invalid sources or tags) | 9 | `CONTRACT_MISMATCH` |
| Refused: authentication or permission | 3 | `AUTH_FAILED`, `PERMISSION_DENIED` |
| Refused: invalid request | 2 | `INVALID_REQUEST` |
| Refused: Kaggle capacity or GPU quota | 4 | `CAPACITY_CPU`, `CAPACITY_GPU`, `GPU_QUOTA` |
| Refused: other (including HTTP 429) | 7 | `RATE_LIMIT`, `NOT_FOUND`, `REMOTE_REJECTED` |
| Outcome uncertain | 6 | `UNCERTAIN_RECEIPT`, `LOST_RECEIPT`, `REMOTE_SERVICE`, `UNATTRIBUTED_RECEIPT`, `INVALID_RECEIPT`, … |
| Caller-key replay of a run recorded as `NOT_SENT`, or still `RESERVED`/`DISPATCHING` | 5 | Recorded code, or the phase name |
| Local refusal before or instead of sending | 2, 4, 5, 7, 10 | For example `LOCAL_CAPACITY`, `CAPACITY_GATE`, `POOL_PAUSED`, `POOL_BLOCKED`, `UNRESOLVED_INTENT`, `RATE_LIMIT`, `GPU_QUOTA_EXHAUSTED`, `SNAPSHOT_CHANGED` |

When the outcome is a recorded send result or a replay, `run_id` and `run` ([run view](#run-view-fields)) are returned, even on a non-zero exit. When a reserved run cannot be dispatched (for example, a fenced pool or a corrupted snapshot), it is recorded as `NOT_SENT`, its hold is released, and the command returns that underlying error. `kgr list` shows the run.

> [!IMPORTANT]
> Exit 6 means Kaggle may or may not have accepted the workload. Do not resubmit. Run `kgr recover RUN_ID`. A new submission with identical inputs is blocked with `UNRESOLVED_INTENT` until the original run is reconciled.

```powershell
kgr submit train.py --compute cpu --key exp-042 --timeout-seconds 1800 --json
kgr submit infer.ipynb --compute gpu --dataset uciml/iris --key infer-007 --timeout-seconds 900
```

### slots

```text
kgr slots [--cached] [--quota] [--details] [--json]
```

Shows both resource pools, the combined total, provider backoff and the GPU quota snapshot.

| Option | Effect |
|---|---|
| (none) | Reconciles outstanding runs first, then shows pools. No quota read. |
| `--cached` | Local ledger only; no adapter, token or network |
| `--quota` | After reconciliation, performs one explicit GPU quota read (`GetAcceleratorQuotaStatistics`). Incompatible with `--cached` (`INVALID_INPUT`). The quota read is skipped if reconciliation reported errors. |
| `--details` | Accepted for compatibility; details are always included |

Output: `cpu`, `gpu`, `total`, `provider_throttle`, `gpu_quota`, `accounts` (a one-element list that repeats the same data under `pools`), `cached`, `partial` and `errors`. With `--quota`, `quota: {queried, observed_at}` is added; `queried: false` means a concurrent caller's result was reused. See [Pool and quota fields](#pool-and-quota-fields).

### list

```text
kgr list [--compute {cpu,gpu}] [--since TIME] [--until TIME] [--limit N] [--cached] [--json]
```

Exactly like `report --cached`: the local ledger only, never any network or credentials. `--cached` is accepted but redundant. Output fields are the same as for [`report`](#report).

### report

```text
kgr report [--cached] [--compute {cpu,gpu}] [--since TIME] [--until TIME] [--limit N] [--json]
```

Reconciles all outstanding runs (unless `--cached`), then returns history and current pools.

| Option | Default | Meaning |
|---|---|---|
| `--compute` | both | Filter history by pool |
| `--since` | none | Inclusive lower bound on local run creation time |
| `--until` | none | Exclusive upper bound on local run creation time |
| `--limit` | `10` | Maximum displayed runs, newest first. Must be ≥ 0. Counts are not limited. |

`--since` later than `--until`, or a negative limit, gives `INVALID_INPUT`.

Output: pool and quota fields, plus:

- `runs`: [run views](#run-view-fields), newest first.
- `history_filters`: the normalized filters.
- `matching_count`, `displayed_count`.
- `history_counts`: `matching_count`, `displayed_count`, `accepted_ever`, `mismatches`, and disjoint outcome buckets `accepted_active`, `queued`, `running`, `completed`, `failed_execution`, `rejected`, `uncertain`, `reserved`, `dispatching`, `not_sent`, `operator_resolved`.

`accepted_ever` overlaps the outcome buckets (an accepted run is also completed, failed or still active). Do not add it to them. `queued` and `running` reflect the last observed status, not a current one, unless the report was reconciled.

### status

```text
kgr status RUN_ID [--cached] [--json]
kgr status --key KEY [--cached] [--json]
```

Shows one run. Exactly one of `RUN_ID` or `--key` is required.

- By default, the run is reconciled first. This applies to holding phases, and to `OPERATOR_RESOLVED` runs with a known version. A targeted reconciliation of an uncertain run that cannot be attributed is recorded as `EXACT_VERSION_UNRESOLVED`.
- `--cached` returns the last local record with no network access.
- Unknown run IDs or keys give `RUN_NOT_FOUND` (exit 2). Run IDs must be UUIDs (`INVALID_ID`).
- Output: `run` ([run view](#run-view-fields)), plus `cached`, `partial` and `errors`.

### refresh

```text
kgr refresh [RUN_ID] [--json]
```

Foreground reconciliation. It never submits, retries a send or cancels.

- Without `RUN_ID`: reconciles every outstanding run of the account, ordered by oldest observation first, and returns pool and quota fields.
- With `RUN_ID`: reconciles that run and returns `run`.
- One pass is bounded to 30 seconds, and each HTTP read to at most 5 seconds. Runs not reached are reported in `errors` with `skipped: true` and `REFRESH_DEADLINE`. An authentication failure or rate limit also stops the pass.
- `refresh` never reads GPU quota. Use `slots --quota` for that.

The per-phase reconciliation rules are in [Execution lifecycle](execution-lifecycle.md#reconciliation).

### logs

```text
kgr logs RUN_ID [--out FILE] [--json]
```

Retrieves the log of the run's **exact** kernel version (`ListKernelSessionOutput`).

- Requires a confirmed version; otherwise `NO_VERSION` (exit 6).
- Without `--out`: `retrieval: {text, available: true, empty}`. Nothing is written or recorded.
- With `--out`: the log is written atomically to a **new** file and recorded on the run. `retrieval: {path, available, empty, size, sha256, ref, version}`.
- `LOG_ABSENT` (exit 7) means Kaggle returned no log field. That is different from an empty log (`empty: true`).

### output

```text
kgr output RUN_ID [--out DIRECTORY] [--json]
```

Downloads every output file of the run's exact kernel version.

- Requires a confirmed version (`NO_VERSION`, exit 6).
- Default destination: `%LOCALAPPDATA%\KaggleCLI-Runner\runs\<account-id>\<run-id>\output`. Because destinations must be new, a second default retrieval fails with `FRESH_DESTINATION_REQUIRED`, so use `--out` for later retrievals.
- Files are staged and published atomically. Either every file is published, or the destination is not created.
- Output: `retrieval: {path, files: {count, files: [{path, size, sha256}]}, ref, version}`.

Path and download safety rules are in [Inputs and artifacts](inputs-and-artifacts.md#artifact-downloads).

### recover

```text
kgr recover RUN_ID [--json]
kgr recover RUN_ID --disposition {ended-in-ui,not-submitted,pool-drained} --evidence-at TIME --evidence TEXT --reason TEXT [--json]
kgr recover --pause {cpu,gpu} --reason TEXT [--json]
kgr recover --resume {cpu,gpu} --fenced-at TIME --evidence-at TIME --evidence TEXT [--reason TEXT] [--json]
```

`RUN_ID`, `--pause` and `--resume` are mutually exclusive, and exactly one is required.

**Targeted reconciliation** (`recover RUN_ID`) reconciles the run once, exactly as `refresh RUN_ID` does, and returns `recovery` ([run view](#run-view-fields)). A failed reconciliation does **not** produce a non-zero exit here. Inspect `recovery.read_error` and `recovery.phase`. For an uncertain run, Kaggle's `GetKernel` is used to attribute version 1 of the run's unique kernel reference. Attribution requires identical source and settings (see [Execution lifecycle](execution-lifecycle.md#recovery)).

**Operator disposition** releases the hold of a stranded run based on your dated external evidence. It is accepted only when all of the following hold:

- `--disposition`, `--evidence-at`, `--evidence` and `--reason` are all supplied, and `--fenced-at` is not.
- The reconciliation performed by this same invocation **failed** at the run's current revision.
- The run is `TRACKED`, `UNCERTAIN` or `DISPATCHING` and has a recorded read error.
- A run last observed `QUEUED`, `RUNNING` or `NEW_SCRIPT` can be resolved only while its pool is fenced.
- `not-submitted` is refused for a run whose acceptance was recorded.
- `pool-drained` requires the pool to be fenced and to have no other reserved, dispatching or healthy tracked runs (`FENCE_REQUIRED`, `POOL_NOT_DRAINED`).
- `--evidence-at` is later than the run's creation, its last observation and any fence, and is not in the future.
- An operator identity is available.

Otherwise the command fails with `RECOVERY_CONFLICT` (exit 5) or `INVALID_INPUT` (exit 2). On success the run becomes `OPERATOR_RESOLVED` and an `OPERATOR_FINDING` event records operator, disposition, time, evidence and reason. A disposition is an operator decision, not provider evidence. If a later targeted reconciliation observes the version `QUEUED` or `RUNNING`, the run returns to `TRACKED`, its hold is restored and its pool is fenced.

**Pool fence** (`--pause`) blocks new reservations and dispatches for one pool. It returns `recovery: {compute, paused: true, fenced_at}`. Keep the exact `fenced_at` value.

**Pool resume** (`--resume`) removes the fence. It requires the exact `--fenced-at`, evidence dated after the fence and not in the future, and zero holds in that pool (`POOL_NOT_DRAINED` otherwise). It returns `recovery: {compute, paused: false}`.

> [!WARNING]
> Dispositions and fences change the hold accounting permanently. Use them only with real, dated evidence, such as the Kaggle UI showing the exact kernel version ended or never existed. Never use elapsed time or an empty listing as evidence. Never put tokens or signed URLs in `--evidence`. See [Troubleshooting](troubleshooting.md#operator-only-actions).

```powershell
kgr recover 3f2c0d7e-0000-4000-8000-000000000001
kgr recover 3f2c0d7e-0000-4000-8000-000000000001 --disposition ended-in-ui `
  --evidence-at 2026-12-10T10:15:00Z --evidence "Kaggle UI shows example-user/run-3f2c... v1 Complete" `
  --reason "status reads repeatedly time out"
kgr recover --pause gpu --reason "investigating stranded GPU holds"
```

## Run view fields

Returned as `run`, `runs[]` and `recovery` (for run recovery). Local snapshot contents and caller keys are never included.

| Field | Meaning |
|---|---|
| `run_id`, `account_id`, `username` | Identity and owner |
| `source_name`, `kind`, `compute`, `sha256` | Input file name, `script`/`notebook`, `cpu`/`gpu`, SHA-256 of the original bytes |
| `phase`, `revision` | Local lifecycle phase and its optimistic-concurrency revision |
| `expected_slug`, `ref`, `version`, `kernel_id` | Runner-chosen slug; confirmed kernel reference, version and Kaggle kernel ID (null until confirmed) |
| `url` | Canonical `https://www.kaggle.com/code/OWNER/SLUG` for a confirmed identity |
| `provider_url` | Sanitized URL from Kaggle's receipt when it matched the canonical forms, else null |
| `created_at`, `dispatched_at` | Local reservation and dispatch claim times |
| `accepted_at`, `attributed_at` | Time acceptance became known **locally** (may be much later than Kaggle's save, for example after recovery) |
| `provider_accepted_at` | Always null: Kaggle does not report it |
| `status`, `raw_status`, `observed_at` | Last observed normalized and raw Kaggle status, and when it was observed |
| `read_error`, `read_error_at` | Last failed read code and time; the observation above is retained |
| `observation_freshness` | `never_observed`, `last_known` or `stale_after_read_error` |
| `code`, `mismatch` | Recorded outcome code; whether Kaggle reported a contract mismatch |
| `started_at`, `ended_at`, `duration_seconds` | Always null: Kaggle does not expose exact execution endpoints |
| `timing_provenance` | `no_exact_execution_endpoints` |
| `timeout_seconds` | Requested timeout, or null when none was sent |
| `accelerator` | `NvidiaTeslaT4` for GPU runs, null for CPU |
| `datasets`, `models` | Attached references |
| `artifacts` | `{logs, output}` → `{path, manifest}` for recorded retrievals |
| `disposition` | Operator disposition, when resolved |

## Pool and quota fields

`cpu` and `gpu` pool objects:

| Field | Meaning |
|---|---|
| `limit` | Configured holds |
| `held` | Runs in `RESERVED`, `DISPATCHING`, `UNCERTAIN` or `TRACKED` |
| `occupied` | Runs in `TRACKED` (accepted by Kaggle, not yet terminal) |
| `reserved` | `held - occupied` (reserved, dispatching or uncertain) |
| `local_free` | `max(0, limit - held)` |
| `paused` | Fence timestamp, or null |
| `gated`, `retry_at`, `trial`, `last_rejection`, `rejected_run`, `reason` | Provider capacity gate state (see [Resource management](resource-management.md#provider-capacity-feedback)) |

`total` sums `limit`, `occupied`, `reserved`, `held` and `local_free`. It is informational and not an admission pool.

`provider_throttle` is null, or `{scope: "account", account_id, code: "RATE_LIMIT", observed_at, not_before, active}`.

`gpu_quota` fields: `scope`, `account_id`, `category` (`gpu`), `source`, `availability`, `total_seconds`, `used_seconds`, `reserved_seconds`, `minimum_seconds`, `remaining_seconds`, `refresh_at`, `observed_at`, `age_seconds`, `fresh_for_seconds`, `freshness`, `refresh_due`, `recheck_due`, `last_read_error`, `exhausted_by`. Their meaning and the admission policy are defined in [Resource management](resource-management.md#quota-snapshot-fields).

## Exit codes

| Exit | Meaning |
|---|---|
| 0 | Success. Inspection completed, or the submission was confirmed. A successfully observed remote `ERROR` status is still a successful inspection. |
| 1 | `INTERNAL_ERROR`: unexpected failure. The envelope is still printed and the ledger state is preserved. |
| 2 | Invalid arguments, input, configuration or identifier. |
| 3 | Authentication, permission or identity failure. |
| 4 | Capacity or quota: local capacity, capacity gate, Kaggle capacity refusal, or GPU quota. |
| 5 | Busy, conflict, fenced pool, not sent, or an operation in progress. |
| 6 | Uncertain or unattributed remote outcome. |
| 7 | Provider, read, rate-limit or retrieval failure. |
| 9 | Accepted with a known contract mismatch. |
| 10 | Local storage or integrity failure. |

Exit code 8 is not produced by version 1.0.0.

## Reason codes

`reason_code` values produced by 1.0.0, grouped by their native exit code. The same codes appear in `errors[].code`, in a run's `code` and in its `read_error`. Inspection commands that return partial results (`slots`, `report`, `list`, `status`, `refresh`) always exit `3` or `7`, whatever the native class of the code. For example, `status` on an unattributable uncertain run exits `7` with `EXACT_VERSION_UNRESOLVED`.

| Exit | Reason codes |
|---|---|
| 1 | `INTERNAL_ERROR` |
| 2 | `INVALID_INPUT`, `INVALID_KEY`, `INVALID_OWNER`, `INVALID_LIMIT`, `INVALID_FILTER`, `INVALID_ID`, `INVALID_TIME`, `INVALID_SOURCE`, `INVALID_ARTIFACT`, `INVALID_OPERATION`, `INVALID_REQUEST`, `NOT_CONFIGURED`, `RUN_NOT_FOUND`, `UNKNOWN_POOL`, `EVIDENCE_REQUIRED`, `OPERATOR_UNKNOWN` |
| 3 | `TOKEN_REQUIRED`, `AUTH_FAILED`, `PERMISSION_DENIED`, `PRINCIPAL_MISMATCH`, `RUN_IDENTITY_MISMATCH`, `OWNER_MISMATCH` |
| 4 | `LOCAL_CAPACITY`, `CAPACITY_GATE`, `CAPACITY_CPU`, `CAPACITY_GPU`, `GPU_QUOTA`, `GPU_QUOTA_EXHAUSTED` |
| 5 | `BUSY`, `ACCOUNT_CONFLICT`, `KEY_CONFLICT`, `UNRESOLVED_INTENT`, `DISPATCH_IN_PROGRESS`, `POOL_PAUSED`, `POOL_BLOCKED`, `CLAIM_CONFLICT`, `STALE_REVISION`, `RECOVERY_CONFLICT`, `FENCE_REQUIRED`, `POOL_NOT_DRAINED`, `ARTIFACT_IDENTITY_MISMATCH`, `NOT_SENT`, `RESERVED`, `DISPATCHING` |
| 6 | `UNCERTAIN_RECEIPT`, `LOST_RECEIPT`, `UNATTRIBUTED_RECEIPT`, `INVALID_RECEIPT`, `EXACT_VERSION_UNRESOLVED`, `NO_VERSION`, and `REMOTE_SERVICE` when it is the recorded outcome of a send |
| 7 | `RATE_LIMIT`, `REMOTE_SERVICE`, `REMOTE_REJECTED`, `NOT_FOUND`, `REFRESH_DEADLINE`, `INVALID_REMOTE_RESPONSE`, `MALFORMED_STATUS`, `MALFORMED_QUOTA`, `OUTDATED_QUOTA`, `EXACT_VERSION_REQUIRED`, `LOG_ABSENT`, `MALFORMED_LOG`, `LOG_WRITE_FAILED`, `OUTPUT_LIST_ABSENT`, `MALFORMED_OUTPUT`, `MALFORMED_PAGINATION`, `OUTPUT_COLLISION`, `UNSAFE_PATH`, `UNSAFE_DOWNLOAD_URL`, `FRESH_DESTINATION_REQUIRED`, `DOWNLOAD_FAILED`, `PARTIAL_DOWNLOAD`, `READ_FAILED`, `INVALID_READ_OPERATION` |
| 9 | `CONTRACT_MISMATCH` |
| 10 | `STORAGE_ROOT`, `STORAGE_INTEGRITY`, `SNAPSHOT_CHANGED`, `INVALID_SNAPSHOT`, `INVALID_MANIFEST` |

Codes recorded on runs but not returned as a command's own failure:

- `ACCEPTED`: a successful receipt.
- `INTERRUPTED_BEFORE_DISPATCH` (`NOT_SENT`) and `INTERRUPTED_DISPATCH` (`UNCERTAIN`): recorded by reconciliation after a process died.

Troubleshooting by code is in [Troubleshooting](troubleshooting.md).
