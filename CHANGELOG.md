# Changelog

All notable changes to KaggleCLI-Runner are recorded in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Private runs (`kgr submit --api <key-files|dataset-url>`):** the only path to `is_private = true`.
  - Requires `--key` and `--timeout-seconds`, refuses `--tag`; creates/reuses (files) or verifies (URL) the private key dataset, attaches it, and pins the run to that dataset's account without failover.
  - After acceptance `GetKernel` confirms the kernel is private (`run.visibility_verified`); a public kernel is deleted and cancelled with `VISIBILITY_MISMATCH` (exit `9`).
  - Registered key datasets cannot be attached to public runs (`SECRET_DATASET_REQUIRES_API`); resubmits re-verify the dataset; `kgr api remove` refuses datasets in use (`API_DATASET_IN_USE`).
  - `validate --api` runs the key-file checks offline; run views gain `visibility` and `api_dataset`. Agent contracts replace `public_only` with `default_visibility` / `private_only_via`.
- **Private API-key datasets (`kgr api`, `src/kaggle_runner/apidata.py`):**
  - `kgr api add PATH --compute cpu|gpu` strictly validates key files offline (no links/subfolders/hidden files, 1–20 files ≤ 1 MiB, never Kaggle credentials), picks an enabled account with a free notebook slot (preferring one that already holds the same files), and creates a private `kgr-api-<fingerprint16>` dataset through the official blob upload + `CreateDataset(isPrivate=true)` flow, then waits until ready and re-verifies `isPrivate`.
  - `kgr api add https://www.kaggle.com/datasets/OWNER/SLUG` registers an existing dataset without creating anything; the account defaults to the URL owner, and the dataset must be readable, explicitly private, and ready.
  - `kgr api list | check | remove`. A dataset found public returns `SECRET_DATASET_NOT_PRIVATE` (exit `9`, `next_action: rotate_keys`); kgr-created public datasets are deleted immediately. External datasets are never deleted.
- Hardening from an adversarial stress pass (wire, file-validation, and lifecycle suites):
  - Upload URLs are validated by both the stdlib and urllib3 parsers (backslash host confusion such as `https://evil.com\.storage.googleapis.com` is refused); the same check now guards artifact download URLs (pre-existing).
  - A public dataset always yields exit `9` even when its deletion fails; it is kept as `EXPOSED` and its files are never re-uploaded until `kgr api remove`.
  - Per-dataset locks for `add`/`check`/`remove`; update-only ledger transitions; retries resume an unfinished creation instead of uploading a second copy.
  - Credential scanning covers `file:`/`keyring:` tokens, `~/.kaggle`, `KGAT_` tokens, UTF-16/32 content, nested or text `{username,key}` pairs, and file names; size is checked before reading.
  - Exact dataset status names; fingerprints are HMAC-keyed per installation.
- Ledger schema v3 (`api_datasets` table; references and fingerprints only). v1/v2 ledgers migrate automatically on first use. **Older kgr versions cannot open a v3 ledger.**

### Changed

- Routing ranking extracted into a shared read-only helper (`Store.rank_accounts`); `submit` routing behavior is unchanged.

## [2.2.0] - 2026-12-11

### Added

- **Agent-Native CLI & Machine Contracts (`src/kaggle_runner/agent.py`):**
  - `kgr info [--env-file PATH] [--json]`: 100% offline self-discovery returning package/runtime versions, Windows/Linux state paths, cached fleet summary, secret-free `.env` slot status, contracts, and exit codes without initializing an absent ledger.
  - `kgr doctor [--env-file PATH] [--remote] [--json]`: non-destructive runtime, storage symlink/SQLite `quick_check`, credential presence (or `--remote` `IntrospectToken`), stuck run, pool restriction, and stale lock diagnostics with remediation commands.
  - `kgr schema [COMMAND] [--json]`: parser-derived argument and envelope JSON schema introspection.
  - Additive `next_action` hints on `--json` responses for capacity, quota, rate limit, auth, timeout, `UNCERTAIN` (`do_not_resubmit: true`), and `FINISHED/ERROR` recovery/debugging flows.
  - `--download-out`, `--download-type`, `--layout`, `--manifest`, and context-safe `--tail-log N` (capped at `16 KB` UTF-8) on both `kgr watch` and `kgr submit --watch` for one-call submit → queue-guarded watch → download → inspectable log tail.
  - `kgr ledger gc [--dry-run] [--json]` (`Store.gc_locks()`) to safely prune terminal `locks/dispatch-*.lock` files.
- **Agent Context, Portable Skill Pack & Cross-OS CI:**
  - Added root `AGENTS.md` + `CLAUDE.md` contracts and installable portable skill pack under `skills/kaggle-cli-runner/` (`SKILL.md` + `references/exit-codes.md` + `references/workflows.md`).
  - Added `.github/workflows/ci.yml` running `tools/offline_tests.py` and `tools/verify_wheel.py` on both `ubuntu-latest` and `windows-latest`.
  - Updated `docs/architecture.md` to reflect the 10-module `v2.2.0` architecture.

## [2.1.0] - 2026-12-11

### Added

- **Opt-in `--env-file` & `kgr account sync`:**
  - Any `kgr` command accepts `--env-file <path>` (loading non-empty variables strictly for that invocation and restoring `os.environ` afterward, never logging secrets).
  - `kgr account sync --env-file .env [--dry-run] [--tag TAG]` automatically discovers `KAGGLE_OWNER[_N]` / `KAGGLE_API_TOKEN[_N]` slots and idempotently registers and verifies missing accounts.
- **Run cancellation & queue-timeout resubmit (`kgr cancel`, `kgr watch`, `kgr submit --watch`):**
  - Added `Adapter.delete()` (`DeleteKernel`) and `Store.mark_cancelled()` settling cancelled runs as `FINISHED/CANCELLED` and freeing both remote and local concurrency slots.
  - `kgr cancel (RUN_ID | --key KEY) [--resubmit]` cancels an active run and optionally resubmits an identical workload from its verified immutable snapshot onto the **exact same account/slot**.
  - `kgr watch`, `kgr submit --watch`, and `kgr refresh --max-queue-seconds` automatically cancel `QUEUED` runs exceeding `--queue-timeout` (default **300s / 5 minutes**) and resubmit on the same account/slot up to `--max-queue-retries`.
- **Proto3 `QUEUED` decoding fix:** `Adapter.status()` now decodes empty proto3 `200 {}` `GetKernelSessionStatus` payloads as `'QUEUED'` (matching `KernelWorkerStatus.QUEUED = 0` observed live).

## [2.0.0] - 2026-12-11

### Added

- **Multi-account pooling & credential resolver (`src/kaggle_runner/credentials.py`):**
  - `CredentialResolver` supporting `env:<VAR>`, `file:<ABS_PATH>` (with non-symlink and POSIX `0600` permission enforcement), and `keyring:<service>/<key>`, with principal-binding preserved on every verify.
  - Account registry & lifecycle CLI `kgr account {add,list,show,check,update,rotate,drain,remove}` with aliases, priorities, tags, draining, zero-downtime token rotation, and `ACCOUNT_IN_USE` deletion protection.
- **Dynamic free-slot routing & deterministic failover (`Engine.submit_routed()`, `Store.select_and_reserve()`):**
  - Automatically picks an eligible account with free CPU/GPU slots using `--strategy {balanced,pack,least-used}` (respecting `--account` pin, `--tag` filter, rate limits, capacity gates, GPU quota, and member fair-share quotas).
  - Safely fails over to the next eligible account on definite pre-send auth/throttle failures or `REJECTED` receipts (`CAPACITY_*`, `GPU_QUOTA`, `RATE_LIMIT`), while strictly halting without failover on `UNCERTAIN`.
  - Records full routing attribution (`account_alias`, `routing.mode`, `attempt_index`, `intent_group_id`, `submitted_by`, `failed_over_from`) and global `--key` replay across the pool.
- **Fleet management, analytics & governance:**
  - `kgr slots` fleet capacity & GPU quota dashboard (`fleet_cpu`, `fleet_gpu`, `eligible_accounts`, `total_gpu_remaining_seconds`, concurrent `quota_fleet`).
  - `kgr report`, `kgr list`, and new `kgr stats` with multi-dimensional filters (`--account`, `--tag`, `--submitted-by`, `--phase`), `--group-by {account,user,compute,tag,day}`, and `--format {text,json,csv,markdown}`.
  - Auto-routed `status`, `logs`, `output`, `refresh` (parallel `refresh_fleet`), `recover` (incl. `--pause all --all-accounts`), multi-account `download` (`--layout flat|by-account`, `--manifest`), `kgr audit`, and `kgr quota {set,list,remove}`.
- **Automatic schema v1 -> v2 migration:** Seamlessly upgrades existing v1 ledgers in place inside `Store.__init__()` without data loss.

### Fixed

- **Concurrent dispatch lock ordering (`Store.sender_lock`, `Engine.submit_routed()`):** Moved `sender_lock` to `locks/dispatch-<run_id>.lock` and acquired it before `select_and_reserve()` in `Engine.submit_routed()`, eliminating a concurrency race where preflight `refresh()` could settle a freshly `RESERVED` run as `NOT_SENT` during initial token verification and cause `STORAGE_INTEGRITY` on `create_run_dir()`.

### Verification

- **Offline regression suite:** Passed **89/89** tests across Windows 11 and Linux (WSL2 Ubuntu 22.04), including `test_runner_multi_account.py` (with concurrent `submit_routed` + `refresh` race regression) and `tools/verify_wheel.py` (`9` modules), `0` failures, `0` skips.
- **Live 3-account validation (2026-12-11, `hoanggvo`, `toanltv`, `hggggv`):**
  - Wave 1 (`multi-063423`): 5 CPU + 3 GPU (`2 × Tesla T4` each) runs routed across all 3 accounts completed and downloaded with `kgr download --layout by-account --manifest` (`16` files, `0` failures); caught and fixed the `cpu-04` `sender_lock` concurrency race.
  - Wave 2 (`multi-fix-064456`): 6 simultaneous `kgr submit` CPU processes balanced `2/2/2` across `hoanggvo`, `hggggv`, and `toanltv` (`9.563s` wall, `0` errors), all completing and downloading cleanly (`12` files, `0` failures).

## [1.1.0] - 2026-12-11

### Added

- **Native Linux / POSIX support:**
  - Cross-platform file locking in `store.py`: uses `fcntl.flock` on POSIX alongside `msvcrt.locking` on Windows so multi-process and multi-threaded callers contend reliably.
  - XDG-compliant Linux state directory resolution in `cli.py` (`default_root()`): `$XDG_DATA_HOME/kaggle-cli-runner` or `~/.local/share/kaggle-cli-runner`, while preserving `%LOCALAPPDATA%\KaggleCLI-Runner` on Windows.
  - Atomic no-replace publication on POSIX via `os.link` for immutable snapshots (`put_snapshot`) and logs (`save_log`), plus `FRESH_DESTINATION_REQUIRED` pre-checks for `Adapter.output()`.
  - POSIX `pwd.getpwuid` operator identity fallback in `operations.py` and safe `getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)` guards.
- **Cross-platform test and wheel verification:**
  - Updated `tools/offline_tests.py`, `tools/offline_guard.py`, `tools/verify_wheel.py`, and concurrency/transfer tests (`test_runner_cli.py`, `test_runner_transfer.py`, `test_runner_transport_concurrency.py`) to run on both Windows and Linux (Python 3.11+) with zero skipped tests.
- **Streamlined documentation & platform guides:**
  - Simplified `README.md` to a concise 4-step Quick Start and reference index.
  - Added dedicated [Linux Guide](docs/guide-linux.md) and [Windows Guide](docs/guide-windows.md).
  - Consolidated reference docs into [CLI Reference](docs/cli-reference.md), [Concepts & Lifecycle](docs/concepts.md), [Architecture](docs/architecture.md), [Kaggle Behavior & Live Validation](docs/kaggle-behavior.md), [Troubleshooting](docs/troubleshooting.md), and [Maintainers](docs/maintainers.md).

### Verification

- **Live 7-way stress validation (2026-12-11, `kgr1211-041204`):**
  - Dispatched 7 concurrent `kgr submit` processes (5 CPU + 2 GPU); all 7 `SaveKernel` RPCs overlapped within `0.6383 s` and all 7 were accepted at version 1.
  - Verified **7-way simultaneous remote execution** (5 CPU + 2 GPU, `2 × Tesla T4` per GPU run) overlapping for `77.492 s`, `COMPLETE` terminal transition, slot release (`0/5`, `0/2`), and exact-version log/output SHA-256 retrieval.
  - Verified live mid-flight restart persistence (`5/5` CPU, `2/2` GPU), idempotent `--key` replay (`0` RPCs), and `LOCAL_CAPACITY` overflow refusal on both CPU and GPU (`0` `SaveKernel` sends).
- **Offline regression suite:** Passed on both Windows 11 and Linux (WSL2 Ubuntu 22.04), `0` failures, `0` errors, `0` skips.

## [1.0.0] - 2026-12-10

Initial stable Windows release of `kaggle-cli-runner` (`kgr`): standalone 8-module architecture over `kagglesdk==0.1.38`, 12 CLI commands, independent CPU/GPU pools (5/2), SQLite ledger, exact-version tracking & artifact retrieval, GPU quota management, HTTP 429 provider backoff, and conservative `UNCERTAIN` recovery. Full release history is preserved in `docs/archive/`.

[2.0.0]: https://github.com/HoangVo-Prog/KaggleCLI-Runner/compare/v1.1.0...v2.0.0
[1.1.0]: https://github.com/HoangVo-Prog/KaggleCLI-Runner/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/HoangVo-Prog/KaggleCLI-Runner/releases/tag/v1.0.0
