# Changelog

All notable changes to KaggleCLI-Runner are recorded in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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

[1.1.0]: https://github.com/HoangVo-Prog/KaggleCLI-Runner/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/HoangVo-Prog/KaggleCLI-Runner/releases/tag/v1.0.0
