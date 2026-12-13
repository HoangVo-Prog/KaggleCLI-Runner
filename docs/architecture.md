# Architecture

`kaggle_runner` is a 10-module Python package (`src/kaggle_runner/`) with zero dependency on the official `kaggle` CLI or legacy agent frameworks.

## Modules

| Module | Responsibility |
|---|---|
| `__init__.py`, `__main__.py` | `python -m kaggle_runner` entry point |
| `agent.py` | Agent self-discovery (`info`), `doctor`, `schema`, bounded `tail_log_*`, and `next_action` hints |
| `cli.py` | Argument parsing, `--env-file` overlay, `default_root()`, fleet/agent commands, text/JSON/CSV/Markdown |
| `credentials.py` | `validate_credential_ref`, `resolve_credential` (`env:`, `file:`, `keyring:`), and `.env` slot discovery |
| `errors.py` | `RunnerError(code, message, exit_code, run_id)` |
| `inputs.py` | Offline `.py` / `.ipynb` validation, attachments, canonical `fingerprint`, `kernel-metadata.json` |
| `operations.py` | `Engine`: `submit_routed`, failover, `refresh_fleet`, `quota_fleet`, `download_fleet`, `cancel`, `watch`, `recover` |
| `kaggle.py` | `Adapter` & `_Transport` over `kagglesdk==0.1.38`: raw JSON, exact-version `reconcile`, `DeleteKernel`, atomic writes |
| `apidata.py` | `ApiDatasets`: strict key-file validation, private dataset create/register/check/remove, `verify_for_run` for private resubmits |
| `store.py` | SQLite ledger (`schema_version=3`, `v1->v2->v3` migrations, `api_datasets`), `filelock`, `select_and_reserve`, `mark_cancelled`, `gc_locks` |

Importing `kaggle_runner` or `kaggle_runner.kaggle` never reads credentials or imports `kaggle.api`.

## Persistent storage & schema

- **Windows:** `%LOCALAPPDATA%\KaggleCLI-Runner\`
- **Linux / POSIX:** `$XDG_DATA_HOME/kaggle-cli-runner/` or `~/.local/share/kaggle-cli-runner/`

Inside the state root:
- `installation.id` + `installation` table: verified inside every transaction (`schema_version = 2`, `layout = 1`; `v1` ledgers migrate atomically on first open).
- `accounts`: `account_id` (UUID), `username`, `canonical`, `alias`, `credential_ref`, `enabled`, `draining`, `priority`, `tags`.
- `pools`: `(account_id, compute)` with `budget` (`0..5` CPU, `0..2` GPU), `generation`, capacity gate (`gated`, `retry_at`, `trial`), and `paused` fence.
- `runs`: `run_id`, `account_id`, `compute`, `fingerprint`, `key`, `expected_slug`, `created_at`, `phase`, `revision`, `generation`, `payload`, `routing_mode`, `attempt_index`, `submitted_by`, `intent_group_id`.
- `member_quotas`: optional per-member concurrency and weekly GPU budget caps (`max_cpu_holds`, `max_gpu_holds`, `weekly_gpu_seconds`).
- `events`: append-only audit log for run transitions, routing selections/failovers, credential health, rate limits, GPU quota, fences, and operator findings.

## Concurrency & crash consistency

1. **No network inside SQLite transactions:** `submit()` runs two short `BEGIN IMMEDIATE` transactions (`reserve()` and `claim()`), releases the DB lock before the `SaveKernel` HTTP POST, and commits the outcome in `settle()` with `revision` optimistic-concurrency checks.
2. **Cross-process file locks (`filelock`):**
   - **Windows:** `msvcrt.locking(..., LK_NBLCK / LK_UNLCK, 1)` byte-range locks (automatically released by the OS kernel if a process crashes).
   - **Linux / POSIX:** `fcntl.flock(..., LOCK_EX | LOCK_NB / LOCK_UN)` on separate open file descriptors so both independent processes and multi-threaded callers contend reliably (and the kernel releases locks on process exit).
   - Used for `install.lock`, per-run `locks/dispatch-<run_id>.lock` (`sender_lock`), and per-account `locks/quota-<id>.lock` (`quota_lock`).
3. **Atomic no-replace writes:**
   - Snapshots (`put_snapshot`) and logs (`save_log`) stage to a temp file in the target directory, `fsync`, and publish via `os.rename()` on Windows or `os.link()` on POSIX (which fails atomically with `FileExistsError` if the target already exists).
   - `Adapter.output()` stages all files into a temporary directory beside the destination and renames the directory atomically after checking non-existence.
4. **Symlink & path-traversal rejection:** `_no_links` checks every path component with `lstat()` (`S_ISLNK` and Windows `FILE_ATTRIBUTE_REPARSE_POINT`).
5. **Bounded foreground reads:** `refresh` enforces a 30 s pass deadline (`read_deadline`) and 5 s per-RPC timeout; `SaveKernel` is never run inside a background thread.

## Security properties

- `KAGGLE_API_TOKEN` is read solely from `os.environ`, validated for non-whitespace, and never written to disk, logs, JSON output, or CLI error strings.
- `_Transport` configures `requests.Session()` with `trust_env = False`, `allow_redirects = False`, and `max_retries = 0`, pinning requests to `https://api.kaggle.com/v1/...`.
- Signed artifact downloads use a separate unauthenticated `requests.Session()` (`trust_env = False`) restricted to Google Cloud Storage / `kaggleusercontent.com` HTTPS hosts.

## Multi-account & agent-native design

The SQLite schema and `Store`/`Engine` APIs scope every pool, run, key, throttle, and quota event by `account_id` while enabling dynamic free-slot routing and safe failover across enabled accounts. `info`, `doctor`, `schema`, and `next_action` expose deterministic offline self-discovery and remediation guidance for AI coding agents (with portable instructions in [AGENTS.md](../AGENTS.md) and [Skill Pack](../skills/kaggle-cli-runner/SKILL.md)).
