# CLI Reference

Authoritative contract for the `kgr` CLI (`KaggleCLI-Runner` v2.2.0), derived from `src/kaggle_runner/cli.py`. Run `kgr COMMAND --help` or `kgr schema COMMAND --json` for built-in schemas.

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
| `KAGGLE_API_TOKEN` | Both | Default bearer token (`env:KAGGLE_API_TOKEN`), or custom env vars referenced by `kgr account add --credential-ref env:VAR`. Must be non-empty with no whitespace; else `TOKEN_REQUIRED` (exit `3`). |
| `LOCALAPPDATA` | Windows | Absolute base dir for state (`%LOCALAPPDATA%\KaggleCLI-Runner`). Missing/relative gives `STORAGE_ROOT` (exit `10`). |
| `XDG_DATA_HOME`, `HOME` | Linux/POSIX | State lives in `$XDG_DATA_HOME/kaggle-cli-runner` (if set, must be absolute), else `$HOME/.local/share/kaggle-cli-runner`. |
| `USERNAME`, `USER`, `LOGNAME` | Both | Operator identity for `recover --disposition` (falls back to OS account lookup, else `OPERATOR_UNKNOWN`). |

- **No implicit `.env` reads:** `kgr` never reads `kaggle.json`, `KAGGLE_USERNAME`, `KAGGLE_KEY`, proxy env vars, or implicit `.env` files unless explicitly passed via opt-in `--env-file PATH` (which overlays non-empty values for that invocation only and never echoes values).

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
| `configure` | no | no | yes (primary account, limits) | no |
| `account` | `add`/`check`/`rotate` | `add`/`check`/`rotate` | yes (registry, policies) | no |
| `quota` | no | no | yes (member fair-share caps) | no |
| `api` | `add`/`check`/`remove` | `add`/`check`/`remove` (dataset RPCs only) | yes (API dataset registry) | no (creates/deletes **private datasets** only) |
| `auth check` | yes | yes (`IntrospectToken`) | no | no |
| `validate` | no | no | no | no |
| `submit` | yes | yes (`SaveKernel`; with `--api` also dataset RPCs and `GetKernel`) | yes (auto-routed hold) | **yes** (public, internet; private only with `--api`) |
| `slots` | if active runs / `--quota` | unless `--cached` | yes (observations, quota) | no |
| `list` | no | no (always cached) | no | no |
| `report` | if active runs | unless `--cached` | yes (observations) | no |
| `stats` | if active runs | unless `--cached` | yes (observations) | no |
| `status` | if run is active | unless `--cached` | yes (observations) | no |
| `refresh` | if active runs | yes (parallel fleet) | yes (observations, phases) | no |
| `logs` | yes | yes | yes, with `--out` | no |
| `output` | yes | yes (incl. signed download) | yes (files, manifest) | no |
| `download` | if matching runs exist | if matching runs exist | yes (files, manifests) | no |
| `recover` | for reconciliation | for reconciliation | yes (phases, fences, findings) | no |
| `cancel` | yes | yes (`DeleteKernel`, optional `SaveKernel`) | yes (`FINISHED/CANCELLED`, optional new hold) | only with `--resubmit` |
| `watch` | yes | yes (poll `refresh` / `cancel` / `SaveKernel`) | yes | only on queue-timeout resubmit |
| `audit` | no | no (always cached) | no | no |
| `info` | no (reports `env_file` ref presence) | no (100% offline) | no (never creates ledger) | no |
| `doctor` | checks refs locally; verify if `--remote` | only with `--remote` | no (never creates ledger) | no |
| `schema` | no | no (100% offline) | no | no |
| `ledger gc` | no | no | removes stale terminal locks | no |

`kgr cancel` and queue-timeout protection (`watch` / `submit --watch`) never auto-resubmit `UNCERTAIN` outcomes.

## Commands

### `configure`

```text
kgr configure --owner USERNAME [--cpu-limit N] [--gpu-limit N] [--json]
```

Registers the primary account (or updates its pool limits). `--owner` must match `[A-Za-z0-9_-]+`; changing to a different owner fails with `ACCOUNT_CONFLICT` (exit `5`). Limits are integers `0..5` (CPU, default `5`) and `0..2` (GPU, default `2`). Lowering a limit blocks new admissions and un-dispatched `RESERVED` runs above the limit without cancelling active runs.

### `account`

```text
kgr account add --owner USERNAME --alias ALIAS [--credential-ref REF] [--cpu-limit N] [--gpu-limit N] [--priority N] [--tag TAG]... [--skip-verify] [--json]
kgr account list [--cached] [--tag TAG] [--json]
kgr account show IDENTIFIER [--cached] [--json]
kgr account check [IDENTIFIER] [--all] [--json]
kgr account update IDENTIFIER [--cpu-limit N] [--gpu-limit N] [--priority N] [--enable | --disable] [--add-tag TAG]... [--remove-tag TAG]... [--json]
kgr account rotate IDENTIFIER --credential-ref REF [--skip-verify] [--json]
kgr account drain IDENTIFIER --reason TEXT [--json]
kgr account remove IDENTIFIER [--json]
kgr account sync --env-file PATH [--tag TAG]... [--priority N] [--cpu-limit N] [--gpu-limit N] [--skip-verify] [--dry-run] [--json]
```

Manages the multi-account pool. `IDENTIFIER` matches `account_id`, `alias`, or `username` (case-insensitively). `account sync` scans `KAGGLE_OWNER` / `KAGGLE_API_TOKEN` and numbered `KAGGLE_OWNER_<N>` / `KAGGLE_API_TOKEN_<N>` slots from a dotenv file and registers missing accounts without printing secret values. `REF` must use `env:<VAR>`, `file:<ABS_PATH>` (`0600` on POSIX), or `keyring:<service>/<key>`. `remove` requires zero runs (`ACCOUNT_IN_USE` exit `5` otherwise); use `drain` or `update --disable` for accounts with history.

### `quota`

```text
kgr quota set --member USER [--max-cpu N] [--max-gpu N] [--weekly-gpu-hours H] [--json]
kgr quota list [--json]
kgr quota remove --member USER [--json]
```

Configures per-member fair-share concurrency and 7-day GPU budget caps checked before `submit` admission (`MEMBER_QUOTA_EXCEEDED` / `MEMBER_QUOTA_EXHAUSTED`, exit `4`).

### `api`

```text
kgr api add PATH|https://www.kaggle.com/datasets/OWNER/SLUG [--compute cpu|gpu] [--account ALIAS] [--wait-seconds N] [--json]
kgr api list [--account ALIAS] [--json]
kgr api check [REF] [--account ALIAS] [--json]
kgr api remove REF [--account ALIAS] [--json]
```

Manages **private** Kaggle datasets that hold API keys for private runs. `kgr` only stores dataset references and a content fingerprint; file contents are never logged, echoed, or written to the ledger.

- **Files mode** (`PATH` is a file or a flat folder): strict offline checks first — regular files only, no links or subfolders, 1–20 files of 1 byte–1 MiB (size checked before reading), names that start and end with a letter or digit using only `[A-Za-z0-9._-]` (no hidden files such as `.env`), and **no Kaggle credentials** in names or contents: `kaggle.json*`/`access_token` files, `KAGGLE_*` names, `KGAT_` tokens, `{username,key}` pairs (nested JSON or text), the `--env-file` or any `file:` credential file, and every registered account token (`env:`, `file:`, `keyring:`), `KAGGLE*` environment value, and `~/.kaggle` credential. Contents are also scanned after UTF-16/32 decoding. The account is chosen by slot condition: `--compute` ranks enabled accounts with a free notebook slot in that pool (same ranking as `submit`), preferring one that already holds the same files; `--account` pins one. The dataset is named `kgr-api-<fingerprint16>` (HMAC fingerprint keyed per installation, so the name cannot be used to guess short secrets), created with `isPrivate=true` through the official upload flow (`StartBlobUpload` → signed-URL `PUT` without the Kaggle bearer → `CreateDataset`), polled until ready, and re-read to confirm `isPrivate` is explicitly `true`. Same files on the same account are reused, never re-uploaded.
- **URL mode**: nothing is created. The account defaults to the URL owner when that owner is registered; otherwise `--account` must name an account that can read it. The dataset must be readable, explicitly private, and ready.
- Upload URLs must be https on an allowlisted host, with no backslashes, whitespace, control or non-ASCII characters, and the stdlib and urllib3 parsers must agree on scheme, host, and port. The upload never carries the Kaggle bearer. A provider reply without a matching dataset `ref` is `MALFORMED_DATASET`, never treated as private or public.
- Ledger states: `CREATING` (intent recorded before any remote write; a retry resumes on that account), `READY`, and `EXPOSED`.
- A dataset found public (by `add` or `check`) returns `SECRET_DATASET_NOT_PRIVATE` (exit `9`, `next_action: rotate_keys`) even if deleting it fails. kgr-created datasets are deleted immediately; external ones are never deleted. The record stays `EXPOSED` and the same files are refused (`API_DATASET_EXPOSED`, exit `9`) on every account until you rotate the keys or run `kgr api remove`.
- `check` re-verifies access, privacy, and readiness; `remove` deletes kgr-created datasets remotely and only unregisters external ones. `add`, `check`, and `remove` serialize per dataset (`BUSY`, exit `5`, while another holds it). Old datasets are kept until removed. URL mode requires an enabled, non-draining account.

### `auth`

```text
kgr auth check [--json]
```

Introspects `KAGGLE_API_TOKEN` against Kaggle and verifies it is active and belongs to the configured owner. Returns `verification: {account_id, username}`.

### `validate`

```text
kgr validate PATH --compute {cpu,gpu} [--dataset REF]... [--model REF]... [--timeout-seconds N] [--api FILES_OR_DATASET_URL] [--json]
```

Offline validation of `.py` (UTF-8, valid Python syntax via `compile`) or `.ipynb` (nbformat 4, Python language metadata, valid cells), without executing code or creating a ledger.

- `--dataset REF`: `OWNER/DATASET` (repeatable, case-insensitive deduplication).
- `--model REF`: `OWNER/MODEL/FRAMEWORK/VARIATION/VERSION` (`VERSION` is positive integer, repeatable).
- `--timeout-seconds N`: positive integer.
- `--api SOURCE`: runs the same offline key-file checks as `kgr api add` (or parses the dataset URL) without contacting Kaggle.
- Output `input`: `{source_name, kind, compute, datasets, models, timeout_seconds, sha256, fingerprint, visibility}`, plus `private: true` and `api: {mode, files|ref}` with `--api`.

### `submit`

```text
kgr submit PATH --compute {cpu,gpu} [--dataset REF]... [--model REF]... [--timeout-seconds N] [--key KEY] [--account ALIAS] [--tag TAG] [--strategy {balanced,pack,least-used}] [--no-failover] [--submitted-by USER] [--api FILES_OR_DATASET_URL] [--watch] [--queue-timeout S] [--max-queue-retries N] [--poll-interval S] [--no-resubmit] [--download-out DIR] [--download-type {all,logs,files}] [--layout {flat,by-account}] [--manifest] [--tail-log N] [--json]
```

Validates input, checks global `--key` replay (`by_key_any`), and atomically selects an eligible account with free slots (unless `--account` is pinned). Dispatches **one** public, internet-enabled workload (`--timeout-seconds` optional). Safely fails over to another eligible account on pre-dispatch auth/throttle errors or definite `REJECTED` codes (`CAPACITY_*`, `GPU_QUOTA`, `RATE_LIMIT`) unless `--no-failover` or `--account` is set. Never fails over on `UNCERTAIN` (exit `6`).

**Private runs (`--api`)** — the only way `kgr` sets `is_private = true`:

- Requires `--key` and `--timeout-seconds`; `--tag` is refused (tags are not private). Arguments are checked before any remote call.
- Files mode runs `kgr api add` (create or reuse a private dataset on an account with a free slot in `--compute`); URL mode registers/verifies the existing dataset on its owner. The run is then **pinned** to that dataset's account with no failover.
- The dataset is attached automatically (do not also pass it via `--dataset`; keys are at `/kaggle/input/<slug>/`). A registered key dataset attached to any public run is refused (`SECRET_DATASET_REQUIRES_API`, exit `2`).
- After acceptance, `GetKernel` re-reads the kernel: `run.visibility_verified: true` when it is private. If Kaggle reports it public, the kernel is deleted, the run is cancelled, and the command fails with `VISIBILITY_MISMATCH` (exit `9`, `next_action: rotate_keys`). If the read fails, the run stays tracked with `visibility_verified: false` and a `VISIBILITY_UNVERIFIED` event.
- `cancel --resubmit` / queue-timeout resubmits re-verify that the dataset is still registered, private, and ready before sending again.
- Run views include `visibility` and `api_dataset`; the envelope includes `api_dataset`. `kgr api remove` refuses a dataset still used by an active run (`API_DATASET_IN_USE`, exit `5`).

### `slots`

```text
kgr slots [--cached] [--quota] [--account ALIAS] [--tag TAG] [--details] [--json]
```

Displays fleet headroom (`fleet_cpu`, `fleet_gpu`, `fleet_total`, `eligible_accounts`, `total_gpu_remaining_seconds`, `earliest_gpu_refresh_at`), per-account `accounts[]` details, and backward-compatible top-level pool summaries. `--quota` queries `GetAcceleratorQuotaStatistics` concurrently across clean accounts.

### `list`, `report`, and `stats`

```text
kgr list [--account ALIAS] [--tag TAG] [--submitted-by USER] [--compute {cpu,gpu}] [--phase PHASE] [--since TIME] [--until TIME] [--limit N] [--group-by {account,user,compute,tag,day}] [--format {text,json,csv,markdown}] [--cached] [--json]
kgr report [--cached] [--account ALIAS] [--tag TAG] [--submitted-by USER] [--compute {cpu,gpu}] [--phase PHASE] [--since TIME] [--until TIME] [--limit N] [--group-by {account,user,compute,tag,day}] [--format {text,json,csv,markdown}] [--json]
kgr stats [--cached] [--account ALIAS] [--tag TAG] [--submitted-by USER] [--compute {cpu,gpu}] [--since TIME] [--until TIME] [--group-by {account,user,compute,tag,day}] [--format {text,json,csv,markdown}] [--json]
```

`list` is always offline; `report` and `stats` reconcile active holds unless `--cached` is passed. `stats` defaults to `--group-by account` and `--limit 10000`. `--format csv` and `--format markdown` emit tabular output when `--json` is not passed.

### `status`

```text
kgr status RUN_ID [--cached] [--json]
kgr status --key KEY [--cached] [--json]
```

Reconciles (unless `--cached`) and displays one run by UUID or `--key`.

### `refresh`

```text
kgr refresh [RUN_ID] [--account ALIAS] [--tag TAG] [--max-queue-seconds S] [--resubmit-on-queue-timeout] [--max-queue-retries N] [--json]
```

Reconciles a specific `RUN_ID` or all matching accounts concurrently (`refresh_fleet`). When `--max-queue-seconds S` is passed, `QUEUED` runs exceeding `S` seconds are cancelled via `DeleteKernel` (and resubmitted on the exact same slot if `--resubmit-on-queue-timeout` is set).

### `cancel`

```text
kgr cancel (RUN_ID | --key KEY) [--reason TEXT] [--resubmit] [--json]
```

Cancels an active `TRACKED` run on Kaggle via `DeleteKernel` (freeing both the Kaggle concurrency slot and local ledger hold immediately) and settles it as `FINISHED/CANCELLED`. With `--resubmit`, immediately submits an identical workload from its verified immutable snapshot onto the **same account/slot**.

### `watch`

```text
kgr watch (RUN_ID | --key KEY | --all) [--account ALIAS] [--tag TAG] [--interval S] [--queue-timeout S] [--max-queue-retries N] [--no-resubmit] [--timeout S] [--download-out DIR] [--download-type {all,logs,files}] [--layout {flat,by-account}] [--manifest] [--tail-log N] [--json]
```

Polls active run(s) every `--interval` seconds (default `15`) until terminal completion or `--timeout` (`3600`). Any run still `QUEUED` for at least `--queue-timeout` seconds (default `300`, i.e., **5 minutes**; `0` disables) is cancelled via `DeleteKernel` and resubmitted on the **same account/slot** (up to `--max-queue-retries`, default `2`, unless `--no-resubmit` is passed). Runs in `RUNNING` are never cancelled by `--queue-timeout`. Adding `--download-out` and `--tail-log N` (capped at `16 KB`) automatically downloads separated artifacts and attaches bounded log tails upon completion (including `ERROR` runs for immediate debugging).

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
kgr download [RUN_ID ...] [--key KEY ...] [--type {all,logs,files}] [--layout {flat,by-account}] [--manifest] --out DIRECTORY [--json]
kgr download {--all | --account ALIAS | --tag TAG | --submitted-by USER | --compute {cpu,gpu} | --since TIME | --until TIME | --limit N} [--type {all,logs,files}] [--layout {flat,by-account}] [--manifest] --out DIRECTORY [--json]
```

Downloads exact-version artifacts across one or multiple accounts into separated subdirectories under `--out`:

- `--layout flat` (default): `logs/<run-id>.log` and `outputs/<run-id>/...`
- `--layout by-account`: `<alias>/logs/<run-id>.log` and `<alias>/outputs/<run-id>/...`
- `--manifest`: writes `<out>/manifest.json` linking every file/SHA-256 to `account_alias`, `username`, `ref`, `version`, and `submitted_by`.

Auth or `RATE_LIMIT` errors stop remaining downloads only for the affected account.

### `recover`

```text
kgr recover RUN_ID [--json]
kgr recover RUN_ID --disposition {ended-in-ui,not-submitted,pool-drained} --evidence-at TIME --evidence TEXT --reason TEXT [--json]
kgr recover --pause {cpu,gpu,all} [--account ALIAS | --all-accounts] --reason TEXT [--json]
kgr recover --resume {cpu,gpu,all} [--account ALIAS | --all-accounts] --fenced-at TIME --evidence-at TIME --evidence TEXT [--reason TEXT] [--json]
```

`RUN_ID` auto-routes to its owning account. `--pause` and `--resume` support single-account or `--all-accounts` and `all` (`cpu` + `gpu`) pools using a shared batch `fenced_at` timestamp.

### `audit`

```text
kgr audit [--account ALIAS] [--event EVENT] [--run-id RUN_ID] [--since TIME] [--until TIME] [--limit N] [--json]
```

Queries ledger audit events (`ROUTING_SELECTED`, `ROUTING_FAILOVER`, `CREDENTIAL_UNHEALTHY`, `PROVIDER_RATE_LIMIT`, `GPU_QUOTA_EXHAUSTED`, `FENCED`, `RESUMED`, `OPERATOR_FINDING`, `ACCOUNT_ADDED`, `ACCOUNT_ROTATED`, `ACCOUNT_DRAINED`, `CANCELLED`, `QUEUE_TIMEOUT_RESUBMIT`, `RESUBMITTED`) without exposing credentials.

### `info`, `doctor`, `schema`, and `ledger gc`

```text
kgr [--env-file PATH] info [--json]
kgr [--env-file PATH] doctor [--remote] [--json]
kgr schema [COMMAND] [--json]
kgr ledger gc [--dry-run] [--json]
```

- `info`: Offline self-discovery of package metadata, `ledger_root`, fleet counts/aliases, `.env` slot registration status (no secret values), contracts, and exit codes; never initializes an absent ledger.
- `doctor`: Non-destructive checks of Python/SDK versions, symlink-free storage root, SQLite `quick_check`, local credential refs (or remote `IntrospectToken` with `--remote`), stuck `UNCERTAIN` runs, restricted pools, and stale locks.
- `schema`: Introspects `build_parser()` to emit argument specifications and JSON envelope contracts.
- `ledger gc`: Unlinks `0`-byte `locks/dispatch-*.lock` files for terminal runs (`--dry-run` previews without deleting).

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
| `9` | Accepted with a provider-reported `CONTRACT_MISMATCH`, an API-key dataset that is not private, or a private run Kaggle reports as public |
| `10` | Local storage root, lock, snapshot, or ledger integrity failure |

## Reason codes

| Exit | Reason codes |
|---|---|
| `1` | `INTERNAL_ERROR` |
| `2` | `INVALID_INPUT`, `INVALID_KEY`, `INVALID_OWNER`, `INVALID_LIMIT`, `INVALID_FILTER`, `INVALID_ID`, `INVALID_TIME`, `INVALID_SOURCE`, `INVALID_ARTIFACT`, `INVALID_OPERATION`, `INVALID_REQUEST`, `NOT_CONFIGURED`, `RUN_NOT_FOUND`, `UNKNOWN_POOL`, `EVIDENCE_REQUIRED`, `OPERATOR_UNKNOWN`, `API_SOURCE_INVALID`, `API_SOURCE_AMBIGUOUS`, `API_FILES_INVALID`, `KAGGLE_CREDENTIAL_IN_API_FILES`, `API_ACCOUNT_REQUIRED`, `API_DATASET_NOT_FOUND`, `API_DATASET_AMBIGUOUS`, `INVALID_DATASET_REF`, `SECRET_DATASET_REQUIRES_API`, `SECRET_DATASET_CONFLICT` |
| `3` | `TOKEN_REQUIRED`, `AUTH_FAILED`, `PERMISSION_DENIED`, `PRINCIPAL_MISMATCH`, `RUN_IDENTITY_MISMATCH`, `OWNER_MISMATCH`, `SECRET_DATASET_UNAVAILABLE` |
| `4` | `LOCAL_CAPACITY`, `CAPACITY_GATE`, `CAPACITY_CPU`, `CAPACITY_GPU`, `GPU_QUOTA`, `GPU_QUOTA_EXHAUSTED` |
| `5` | `BUSY`, `ACCOUNT_CONFLICT`, `KEY_CONFLICT`, `UNRESOLVED_INTENT`, `DISPATCH_IN_PROGRESS`, `POOL_PAUSED`, `POOL_BLOCKED`, `CLAIM_CONFLICT`, `STALE_REVISION`, `RECOVERY_CONFLICT`, `FENCE_REQUIRED`, `POOL_NOT_DRAINED`, `ARTIFACT_IDENTITY_MISMATCH`, `NOT_SENT`, `RESERVED`, `DISPATCHING`, `ACCOUNT_IN_USE`, `ACCOUNT_UNAVAILABLE`, `API_DATASET_CONFLICT`, `DATASET_NOT_READY`, `DATASET_NOT_CREATED`, `DATASET_SLUG_IN_USE`, `API_DATASET_IN_USE` |
| `6` | `UNCERTAIN_RECEIPT`, `LOST_RECEIPT`, `UNATTRIBUTED_RECEIPT`, `INVALID_RECEIPT`, `EXACT_VERSION_UNRESOLVED`, `NO_VERSION`, and `REMOTE_SERVICE` on send |
| `7` | `RATE_LIMIT`, `REMOTE_SERVICE`, `REMOTE_REJECTED`, `NOT_FOUND`, `REFRESH_DEADLINE`, `INVALID_REMOTE_RESPONSE`, `MALFORMED_STATUS`, `MALFORMED_QUOTA`, `OUTDATED_QUOTA`, `EXACT_VERSION_REQUIRED`, `LOG_ABSENT`, `MALFORMED_LOG`, `LOG_WRITE_FAILED`, `OUTPUT_LIST_ABSENT`, `MALFORMED_OUTPUT`, `MALFORMED_PAGINATION`, `OUTPUT_COLLISION`, `UNSAFE_PATH`, `UNSAFE_DOWNLOAD_URL`, `FRESH_DESTINATION_REQUIRED`, `DOWNLOAD_FAILED`, `PARTIAL_DOWNLOAD`, `READ_FAILED`, `INVALID_READ_OPERATION`, `UNSAFE_UPLOAD_URL`, `UPLOAD_FAILED`, `MALFORMED_UPLOAD`, `MALFORMED_DATASET`, `MALFORMED_DATASET_STATUS`, `DATASET_CREATE_REJECTED`, `DATASET_DELETE_FAILED`, `DATASET_FAILED`, `MALFORMED_KERNEL` |
| `9` | `CONTRACT_MISMATCH`, `SECRET_DATASET_NOT_PRIVATE`, `API_DATASET_EXPOSED`, `DATASET_IDENTITY_MISMATCH`, `VISIBILITY_MISMATCH` |
| `10` | `STORAGE_ROOT`, `STORAGE_INTEGRITY`, `SNAPSHOT_CHANGED`, `INVALID_SNAPSHOT`, `INVALID_MANIFEST` |

Run-recorded codes not returned as top-level command failures: `ACCEPTED`, `INTERRUPTED_BEFORE_DISPATCH` (`NOT_SENT`), and `INTERRUPTED_DISPATCH` (`UNCERTAIN`).
