# Architecture

`kaggle_runner` is an 8-module Python package (`src/kaggle_runner/`) with zero dependency on the official `kaggle` CLI or legacy agent frameworks.

## Modules

| Module | Responsibility |
|---|---|
| `__init__.py`, `__main__.py` | Package version (`1.1.0`) and `python -m kaggle_runner` entry point |
| `cli.py` | Argument parsing, `default_root()` resolution (Windows/Linux), JSON/human output formatting |
| `errors.py` | `RunnerError(code, message, exit_code, run_id)` |
| `inputs.py` | Offline `.py` / `.ipynb` validation, attachment validation, canonical `fingerprint`, `kernel-metadata.json` |
| `operations.py` | `Engine` orchestration: `verify`, `quota`, `submit`, `refresh`, `retrieve`, `recover`, `operator_identity` |
| `kaggle.py` | `Adapter` and `_Transport` over `kagglesdk==0.1.38`: raw JSON handling, receipt classification, exact-version `reconcile`, atomic output/log writes |
| `store.py` | SQLite ledger (`Store`), cross-platform `filelock`, atomic staging, pool/quota/backoff state machine |

Importing `kaggle_runner` or `kaggle_runner.kaggle` never reads credentials or imports `kaggle.api`.

## Persistent storage & schema

- **Windows:** `%LOCALAPPDATA%\KaggleCLI-Runner\`
- **Linux / POSIX:** `$XDG_DATA_HOME/kaggle-cli-runner/` or `~/.local/share/kaggle-cli-runner/`

Inside the state root:
- `installation.id` + `installation` table: verified inside every transaction (`schema_version = 1`, `layout = 1`) to prevent split-brain or partial-copy state corruption.
- `accounts`: `account_id` (UUID), `username`, `canonical` (lowercase, unique). Immutable via trigger.
- `pools`: `(account_id, compute)` with `budget` (`0..5` CPU, `0..2` GPU), `generation`, capacity gate (`gated`, `retry_at`, `trial`), and `paused` fence.
- `runs`: `run_id`, `account_id`, `compute`, `fingerprint`, `key`, `expected_slug`, `created_at`, `phase`, `revision`, `generation`, `payload` (JSON). Immutable identity trigger on core columns; partial index `active` over holding phases.
- `events`: append-only audit log for run transitions, provider throttle (`PROVIDER_RATE_LIMIT`), GPU quota observations (`GPU_QUOTA_*`), fences, and operator findings.

## Concurrency & crash consistency

1. **No network inside SQLite transactions:** `submit()` runs two short `BEGIN IMMEDIATE` transactions (`reserve()` and `claim()`), releases the DB lock before the `SaveKernel` HTTP POST, and commits the outcome in `settle()` with `revision` optimistic-concurrency checks.
2. **Cross-process file locks (`filelock`):**
   - **Windows:** `msvcrt.locking(..., LK_NBLCK / LK_UNLCK, 1)` byte-range locks (automatically released by the OS kernel if a process crashes).
   - **Linux / POSIX:** `fcntl.flock(..., LOCK_EX | LOCK_NB / LOCK_UN)` on separate open file descriptors so both independent processes and multi-threaded callers contend reliably (and the kernel releases locks on process exit).
   - Used for `install.lock`, per-run `runs/.../dispatch.lock` (`sender_lock`), and per-account `locks/quota-<id>.lock` (`quota_lock`).
3. **Atomic no-replace writes:**
   - Snapshots (`put_snapshot`) and logs (`save_log`) stage to a temp file in the target directory, `fsync`, and publish via `os.rename()` on Windows or `os.link()` on POSIX (which fails atomically with `FileExistsError` if the target already exists).
   - `Adapter.output()` stages all files into a temporary directory beside the destination and renames the directory atomically after checking non-existence.
4. **Symlink & path-traversal rejection:** `_no_links` checks every path component with `lstat()` (`S_ISLNK` and Windows `FILE_ATTRIBUTE_REPARSE_POINT`).
5. **Bounded foreground reads:** `refresh` enforces a 30 s pass deadline (`read_deadline`) and 5 s per-RPC timeout; `SaveKernel` is never run inside a background thread.

## Security properties

- `KAGGLE_API_TOKEN` is read solely from `os.environ`, validated for non-whitespace, and never written to disk, logs, JSON output, or CLI error strings.
- `_Transport` configures `requests.Session()` with `trust_env = False`, `allow_redirects = False`, and `max_retries = 0`, pinning requests to `https://api.kaggle.com/v1/...`.
- Signed artifact downloads use a separate unauthenticated `requests.Session()` (`trust_env = False`) restricted to Google Cloud Storage / `kaggleusercontent.com` HTTPS hosts.

## Multi-account foundation

The SQLite schema and `Store`/`Engine` APIs scope every pool, run, key, throttle, and quota event by `account_id`. The CLI intentionally exposes only the first configured account in v1.1.0.
