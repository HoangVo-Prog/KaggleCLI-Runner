# CLI Reference

Authoritative contract for the `kgr` CLI (`KaggleCLI-Runner` v1.1.0), derived from `src/kaggle_runner/cli.py`. Run `kgr COMMAND --help` for built-in usage text.

## Invocation

```text
kgr COMMAND [ARGUMENTS] [--json]
python -m kaggle_runner COMMAND [ARGUMENTS] [--json]
```

- **No global options** except `-h/--help`. Place `--json` **after** the command name (`kgr --json slots` fails with `INVALID_INPUT`, exit `2`).
- Argument errors never echo the offending value so mistyped secrets are not leaked.
- User-supplied timestamps (`--since`, `--until`, `--evidence-at`, `--fenced-at`) must be ISO 8601 with an explicit timezone (e.g. `2026-12-11T08:00:00Z` or `2026-12-11T15:00:00+07:00`).

## Environment variables

| Variable | Platform | Purpose |
|---|---|---|
| `KAGGLE_API_TOKEN` | Both | Bearer token for Kaggle API calls. Must be non-empty with no whitespace; else `TOKEN_REQUIRED` (exit `3`). |
| `LOCALAPPDATA` | Windows | Absolute base dir for state (`%LOCALAPPDATA%\KaggleCLI-Runner`). Missing/relative gives `STORAGE_ROOT` (exit `10`). |
| `XDG_DATA_HOME`, `HOME` | Linux/POSIX | State lives in `$XDG_DATA_HOME/kaggle-cli-runner` (if set, must be absolute), else `$HOME/.local/share/kaggle-cli-runner`. |
| `USERNAME`, `USER`, `LOGNAME` | Both | Operator identity for `recover --disposition` (falls back to OS account lookup, else `OPERATOR_UNKNOWN`). |

`kgr` never reads `kaggle.json`, `.env`, `KAGGLE_USERNAME`, `KAGGLE_KEY`, or proxy environment variables.

## Output envelope (`--json`)

Without `--json`, output is human-readable text. With `--json`, a single ASCII-escaped JSON object is printed:

| Field | Always present | Meaning |
|---|---|---|
| `schema_version` | yes | `1` |
| `operation` | yes | Command name, or `null` if unknown |
| `account` | yes | `{account_id, username}`, or `null` |
| `run_id` | yes | Target run UUID, or `null` |
| `success` | yes | `true` on exit `0` |
| `reason_code` | yes | `OK`, or a [reason code](#reason-codes) |
| `error` | on failure | Safe diagnostic text (no tokens, raw provider bodies, or signed URLs) |
| `generated_at` | yes | Local UTC timestamp (not a Kaggle timestamp) |

Reconciling inspection commands (`slots`, `report`, `list`, `status`, `refresh`) also include `cached` (bool), `partial` (bool), and `errors` (list). If `partial` is `true`, exit is `3` on auth errors or `7` otherwise, while still returning last-good local data.

## Command behavior matrix

| Command | Credentials | Contacts Kaggle | Mutates local state | Creates Kaggle kernel |
|---|---|---|---|---|
| `configure` | no | no | yes (account, limits) | no |
| `auth check` | yes | yes (`IntrospectToken`) | no | no |
| `validate` | no | no | no | no |
| `submit` | yes | yes (`SaveKernel`) | yes | **yes** (public, internet) |
| `slots` | if active runs / `--quota` | unless `--cached` | yes (observations, quota) | no |
| `list` | no | no (always cached) | no | no |
| `report` | if active runs | unless `--cached` | yes (observations) | no |
| `status` | if run is active | unless `--cached` | yes (observations) | no |
| `refresh` | if active runs | yes | yes (observations, phases) | no |
| `logs` | yes | yes | yes, with `--out` | no |
| `output` | yes | yes (incl. signed download) | yes (files, manifest) | no |
| `download` | if matching runs exist | if matching runs exist | yes (files, manifests) | no |
| `recover` | for reconciliation | for reconciliation | yes (phases, fences, findings) | no |

No command cancels, deletes, edits, or automatically resubmits remote Kaggle kernels.

## Commands

### `configure`

```text
kgr configure --owner USERNAME [--cpu-limit N] [--gpu-limit N] [--json]
```

Registers the single account (or updates its pool limits). `--owner` must match `[A-Za-z0-9_-]+`; changing to a different owner fails with `ACCOUNT_CONFLICT` (exit `5`). Limits are integers `0..5` (CPU, default `5`) and `0..2` (GPU, default `2`). Lowering a limit blocks new admissions and un-dispatched `RESERVED` runs above the limit without cancelling active runs.

### `auth`

```text
kgr auth check [--json]
```

Introspects `KAGGLE_API_TOKEN` against Kaggle and verifies it is active and belongs to the configured owner. Returns `verification: {account_id, username}`.

### `validate`

```text
kgr validate PATH --compute {cpu,gpu} [--dataset REF]... [--model REF]... [--timeout-seconds N] [--json]
```

Offline validation of `.py` (UTF-8, valid Python syntax via `compile`) or `.ipynb` (nbformat 4, Python language metadata, valid cells), without executing code or creating a ledger.

- `--dataset REF`: `OWNER/DATASET` (repeatable, case-insensitive deduplication).
- `--model REF`: `OWNER/MODEL/FRAMEWORK/VARIATION/VERSION` (`VERSION` is positive integer, repeatable).
- `--timeout-seconds N`: positive integer.
- Output `input`: `{source_name, kind, compute, datasets, models, timeout_seconds, sha256, fingerprint}`.

### `submit`

```text
kgr submit PATH --compute {cpu,gpu} [--dataset REF]... [--model REF]... [--timeout-seconds N] [--key KEY] [--json]
```

Validates input, then admits and dispatches **one** public, internet-enabled workload (`--key` max 200 non-empty chars; `--timeout-seconds` optional, omitted means Kaggle default).

1. **Replay:** If `--key` already exists with matching `fingerprint`, returns the existing run with zero network calls (`KEY_CONFLICT` exit `5` if different).
2. **GPU quota gate:** Confirmed exhaustion fails locally with `GPU_QUOTA_EXHAUSTED` (exit `4`) without network calls, except for one targeted recheck after `refresh_at`.
3. **Auth & preflight:** Introspects token and reconciles outstanding runs in the target pool.
4. **Reserve & dispatch:** Transactional SQLite reserve (backoff, quota, ambiguity, fence, local capacity, capacity gate), then single `SaveKernel` RPC with no retry.

Exit `0` (`TRACKED`), `9` (`CONTRACT_MISMATCH`), `6` (`UNCERTAIN` — do **not** resubmit; run `kgr recover RUN_ID`), or non-zero refusal code. `run_id` and `run` are included whenever a run record exists.

### `slots`

```text
kgr slots [--cached] [--quota] [--details] [--json]
```

Displays `cpu`, `gpu`, `total`, `provider_throttle`, `gpu_quota`, and `accounts[]`.

- Default: reconciles outstanding runs first (no quota RPC).
- `--cached`: local ledger only, no token or network.
- `--quota`: reconciles runs, then runs single-flight `GetAcceleratorQuotaStatistics` (incompatible with `--cached`; skipped if reconciliation errored). Adds `quota: {queried, observed_at}`.
- `--details`: accepted for compatibility (details are always included).

### `list`

```text
kgr list [--compute {cpu,gpu}] [--since TIME] [--until TIME] [--limit N] [--cached] [--json]
```

Always offline (equivalent to `report --cached`). `--limit` defaults to `10` (must be `>= 0`).

### `report`

```text
kgr report [--cached] [--compute {cpu,gpu}] [--since TIME] [--until TIME] [--limit N] [--json]
```

Reconciles outstanding runs (unless `--cached`), then returns pool summaries, `runs[]` (newest first, up to `--limit`), `history_filters`, `matching_count`, `displayed_count`, and `history_counts` (`accepted_ever`, `mismatches`, and disjoint buckets `accepted_active`, `queued`, `running`, `completed`, `failed_execution`, `rejected`, `uncertain`, `reserved`, `dispatching`, `not_sent`, `operator_resolved`).

### `status`

```text
kgr status RUN_ID [--cached] [--json]
kgr status --key KEY [--cached] [--json]
```

Reconciles (unless `--cached`) and displays one run by UUID or `--key`.

### `refresh`

```text
kgr refresh [RUN_ID] [--json]
```

Reconciles all active/uncertain runs (oldest observation first) or a single `RUN_ID`. Bounded to 30 s per pass and 5 s per HTTP read; unreached runs return `skipped: true` with `REFRESH_DEADLINE`. Never queries GPU quota.

### `logs`

```text
kgr logs RUN_ID [--out FILE] [--json]
```

Fetches exact-version logs (`ListKernelSessionOutput`). Requires a confirmed version (`NO_VERSION`, exit `6`). Without `--out`, returns `retrieval: {text, available, empty}`. With `--out`, writes atomically to a **new** file and records `retrieval: {path, available, empty, size, sha256, ref, version}`.

### `output`

```text
kgr output RUN_ID [--out DIRECTORY] [--json]
```

Downloads all output files for the run's exact version into a **new** directory (defaults to `<state-dir>/runs/<account-id>/<run-id>/output`). Atomic staging ensures either every file is written or the destination is not created. Returns `retrieval: {path, files: {count, files: [{path, size, sha256}]}, ref, version}`.

### `download`

```text
kgr download [RUN_ID ...] [--key KEY ...] [--type {all,logs,files}] --out DIRECTORY [--json]
kgr download {--all | --compute {cpu,gpu} | --since TIME | --until TIME | --limit N} [--type {all,logs,files}] --out DIRECTORY [--json]
```

Downloads exact-version artifacts for one or more runs into two cleanly separated subdirectories under `--out`:

- `logs/<run-id>.log`: execution log files (when `--type` is `all` or `logs`).
- `outputs/<run-id>/...`: kernel output files (when `--type` is `all` or `files`).

| Option | Default | Meaning |
|---|---|---|
| `RUN_ID ...`, `--key KEY` | — | Explicit run(s) to download (repeatable; mutually exclusive with history filters) |
| `--all` | false | Select attributed runs from history (default `--limit 10000`) |
| `--compute`, `--since`, `--until`, `--limit` | none / `10` | Filter attributed runs from local history (same semantics as `report`) |
| `--type` | `all` | `all` (both `logs/` and `outputs/`), `logs` (`logs/` only), or `files` (`outputs/` only) |
| `--out` | required | Base output directory (created if missing; per-run targets still enforce `FRESH_DESTINATION_REQUIRED`) |

Output includes `destination`, `output_type`, `logs_dir`, `outputs_dir`, `downloads[]`, `summary` (`requested`, `logs_downloaded`, `outputs_downloaded`, `files_downloaded`, `failed`), `partial`, and `errors`. Auth or `RATE_LIMIT` errors stop remaining downloads in the batch and report skipped runs in `errors`.

### `recover`

```text
kgr recover RUN_ID [--json]
kgr recover RUN_ID --disposition {ended-in-ui,not-submitted,pool-drained} --evidence-at TIME --evidence TEXT --reason TEXT [--json]
kgr recover --pause {cpu,gpu} --reason TEXT [--json]
kgr recover --resume {cpu,gpu} --fenced-at TIME --evidence-at TIME --evidence TEXT [--reason TEXT] [--json]
```

- **`recover RUN_ID`**: Reconciles once and returns `recovery` (exits `0` even if reconciliation sets `read_error`; inspect `recovery.phase` and `recovery.read_error`). For `UNCERTAIN` runs, verifies exact `v1` slug, settings, and source via `GetKernel`.
- **`--disposition`**: Releases a stranded hold only when reconciliation in the same command **failed** at the current revision, `--evidence-at` is dated after creation/observation/fence (and not in the future), and pool-fence rules are met (`QUEUED`/`RUNNING` requires pool fenced; `pool-drained` requires fenced pool with no other healthy active runs).
- **`--pause` / `--resume`**: Fences a pool against new admissions (`paused` timestamp returned as `fenced_at`), and resumes only when `--fenced-at` matches, drainage evidence is dated after the fence, and `held == 0`.

## Run, pool, and quota fields

- **Run fields:** `run_id`, `account_id`, `username`, `source_name`, `kind`, `compute`, `sha256`, `phase`, `revision`, `expected_slug`, `ref`, `url`, `provider_url`, `version`, `kernel_id`, `created_at`, `dispatched_at`, `accepted_at`, `attributed_at`, `provider_accepted_at` (`null`), `status`, `raw_status`, `observed_at`, `read_error`, `read_error_at`, `observation_freshness` (`never_observed` | `last_known` | `stale_after_read_error`), `code`, `mismatch`, `started_at`/`ended_at`/`duration_seconds` (`null`), `timing_provenance` (`no_exact_execution_endpoints`), `timeout_seconds`, `accelerator`, `datasets`, `models`, `artifacts`, `disposition`.
- **Pool fields (`cpu`, `gpu`):** `limit`, `held` (`RESERVED`+`DISPATCHING`+`UNCERTAIN`+`TRACKED`), `occupied` (`TRACKED`), `reserved` (`held - occupied`), `local_free` (`max(0, limit - held)`), `paused`, `gated`, `retry_at`, `trial`, `last_rejection`, `rejected_run`, `reason`.
- **Quota fields (`gpu_quota`):** `scope`, `account_id`, `category`, `source` (`GetAcceleratorQuotaStatistics` | `SaveKernel` | `null`), `availability` (`available` | `exhausted` | `unknown`), `total_seconds`, `used_seconds`, `reserved_seconds`, `minimum_seconds`, `remaining_seconds`, `refresh_at`, `observed_at`, `age_seconds`, `fresh_for_seconds` (`300`), `freshness` (`never_observed` | `fresh` | `stale`), `refresh_due`, `recheck_due`, `last_read_error`, `exhausted_by`.

## Exit codes

| Exit | Meaning |
|---|---|
| `0` | Success (including observing remote `ERROR` or `recover RUN_ID` recording a read error) |
| `1` | `INTERNAL_ERROR` (unexpected failure; ledger preserved) |
| `2` | Invalid arguments, input, configuration, filter, or identifier |
| `3` | Authentication, permission, or account/run identity mismatch |
| `4` | Capacity or GPU quota refusal (local or provider) |
| `5` | Busy, conflict, fenced pool, `NOT_SENT`, or in-progress conflict |
| `6` | Uncertain or unattributed remote outcome (`DO NOT RESUBMIT`) |
| `7` | Provider error, read failure, `RATE_LIMIT`, or artifact retrieval failure |
| `9` | Accepted with a provider-reported `CONTRACT_MISMATCH` |
| `10` | Local storage root, lock, snapshot, or ledger integrity failure |

## Reason codes

| Exit | Reason codes |
|---|---|
| `1` | `INTERNAL_ERROR` |
| `2` | `INVALID_INPUT`, `INVALID_KEY`, `INVALID_OWNER`, `INVALID_LIMIT`, `INVALID_FILTER`, `INVALID_ID`, `INVALID_TIME`, `INVALID_SOURCE`, `INVALID_ARTIFACT`, `INVALID_OPERATION`, `INVALID_REQUEST`, `NOT_CONFIGURED`, `RUN_NOT_FOUND`, `UNKNOWN_POOL`, `EVIDENCE_REQUIRED`, `OPERATOR_UNKNOWN` |
| `3` | `TOKEN_REQUIRED`, `AUTH_FAILED`, `PERMISSION_DENIED`, `PRINCIPAL_MISMATCH`, `RUN_IDENTITY_MISMATCH`, `OWNER_MISMATCH` |
| `4` | `LOCAL_CAPACITY`, `CAPACITY_GATE`, `CAPACITY_CPU`, `CAPACITY_GPU`, `GPU_QUOTA`, `GPU_QUOTA_EXHAUSTED` |
| `5` | `BUSY`, `ACCOUNT_CONFLICT`, `KEY_CONFLICT`, `UNRESOLVED_INTENT`, `DISPATCH_IN_PROGRESS`, `POOL_PAUSED`, `POOL_BLOCKED`, `CLAIM_CONFLICT`, `STALE_REVISION`, `RECOVERY_CONFLICT`, `FENCE_REQUIRED`, `POOL_NOT_DRAINED`, `ARTIFACT_IDENTITY_MISMATCH`, `NOT_SENT`, `RESERVED`, `DISPATCHING` |
| `6` | `UNCERTAIN_RECEIPT`, `LOST_RECEIPT`, `UNATTRIBUTED_RECEIPT`, `INVALID_RECEIPT`, `EXACT_VERSION_UNRESOLVED`, `NO_VERSION`, and `REMOTE_SERVICE` on send |
| `7` | `RATE_LIMIT`, `REMOTE_SERVICE`, `REMOTE_REJECTED`, `NOT_FOUND`, `REFRESH_DEADLINE`, `INVALID_REMOTE_RESPONSE`, `MALFORMED_STATUS`, `MALFORMED_QUOTA`, `OUTDATED_QUOTA`, `EXACT_VERSION_REQUIRED`, `LOG_ABSENT`, `MALFORMED_LOG`, `LOG_WRITE_FAILED`, `OUTPUT_LIST_ABSENT`, `MALFORMED_OUTPUT`, `MALFORMED_PAGINATION`, `OUTPUT_COLLISION`, `UNSAFE_PATH`, `UNSAFE_DOWNLOAD_URL`, `FRESH_DESTINATION_REQUIRED`, `DOWNLOAD_FAILED`, `PARTIAL_DOWNLOAD`, `READ_FAILED`, `INVALID_READ_OPERATION` |
| `9` | `CONTRACT_MISMATCH` |
| `10` | `STORAGE_ROOT`, `STORAGE_INTEGRITY`, `SNAPSHOT_CHANGED`, `INVALID_SNAPSHOT`, `INVALID_MANIFEST` |

Run-recorded codes not returned as top-level command failures: `ACCEPTED`, `INTERRUPTED_BEFORE_DISPATCH` (`NOT_SENT`), and `INTERRUPTED_DISPATCH` (`UNCERTAIN`).
