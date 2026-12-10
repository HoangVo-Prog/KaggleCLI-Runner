# Changelog

All notable changes to KaggleCLI-Runner are recorded in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-12-10

This is the first stable release.

### Added

- **Standalone software architecture.** The `kaggle_runner` package has eight production modules and no dependency on the official Kaggle CLI. It talks to Kaggle through the pinned `kagglesdk==0.1.38`. See [Architecture](docs/architecture.md).
- **Package identity.** The distribution is named `kaggle-cli-runner`, the import package is `kaggle_runner`, and the only console entry point is `kgr` (`python -m kaggle_runner` is equivalent).
- **Stable CLI surface.** There are twelve public commands: `configure`, `auth`, `validate`, `submit`, `slots`, `list`, `status`, `refresh`, `logs`, `output`, `recover` and `report`. Every command supports `--json`, and the CLI defines documented exit codes and reason codes. See the [CLI reference](docs/cli-reference.md).
- **Inputs.** The Runner accepts Python scripts and nbformat 4 notebooks, attaches Kaggle datasets and versioned models, supports CPU and GPU (`NvidiaTeslaT4`) execution, and accepts an optional execution timeout. Source is validated offline and stored as an immutable SHA-256 snapshot.
- **Resource accounting.** CPU and GPU resource pools are independent (default 5 CPU and 2 GPU holds), and reservations are transactional. Each hold is released exactly once, on a terminal observation of the exact version. Pools can be fenced and resumed by an operator.
- **Persistent execution state.** A single-account SQLite ledger records runs, events, snapshots, quota observations and provider backoff. Caller keys are scoped to the account and provide replay protection.
- **Exact-version tracking and retrieval.** Each accepted submission is attributed to a unique kernel version. Status, logs and outputs are retrieved for that version only. Downloaded artifacts carry SHA-256 and size metadata.
- **GPU quota management.** `kgr slots --quota` records quota observations from raw provider durations, which avoids a lossy SDK duration conversion. GPU submissions are refused while quota is confirmed exhausted. At most one targeted recheck is made after the provider's refresh time, and outdated quota windows are rejected. See [Resource management](docs/resource-management.md).
- **Provider backoff.** After an HTTP 429 response, the Runner applies a persistent, account-scoped backoff that honors `Retry-After`.
- **Conservative recovery.** Submissions whose outcome is unknown are recorded as `UNCERTAIN` and are never resubmitted automatically. `kgr recover` reconciles them using exact-version evidence or an operator disposition. See [Execution lifecycle](docs/execution-lifecycle.md).
- **Reporting.** `kgr report` shows history counts, recent runs and current pool occupancy, in human-readable or JSON form.
- **Product documentation.** The README, user guides, the CLI reference and the architecture, lifecycle, resource-management and provider-behavior references are now standardized. Historical engineering reports moved to a sanitized [archive](docs/archive/README.md).

### Removed

- The legacy agent infrastructure: the objective engine, coding-assistant harness, workers, TOML experiment contracts, conversation state, and the `kaggle_agent` package and console scripts. Historical analysis is kept in the [engineering archive](docs/archive/README.md).

### Verification

- **Offline:** 80 regression tests pass in the isolated, network-denied harness (`tools/offline_tests.py`), and the wheel content check passes (`tools/verify_wheel.py`).
- **Live:** On 2026-12-10, public CPU and GPU workloads were run on one account. They covered submission, exact-version attribution, terminal reconciliation, hold release and reuse, log and output retrieval, and dataset and model attachments. Four CPU workloads and one GPU workload were observed running at the same time for about 88.8 seconds. GPU quota exhaustion and refresh handling were verified offline only. See [Capacity observations](docs/capacity-observations.md).

### Known limitations

- One Kaggle account per installation, on native Windows only. There is no background scheduler.
- Every submission is public and internet-enabled.
- Remote cancellation is not supported, and nothing is resubmitted automatically.
- Seven simultaneous remote executions have not been verified. Free local holds do not guarantee that Kaggle will accept or schedule work.
- GPU quota exhaustion and the refresh-time recovery path have been verified offline only. The meaning of the provider's reserved GPU duration is unverified.
- Kaggle does not report back the requested timeout or exact execution start and end times.

[1.0.0]: https://github.com/HoangVo-Prog/KaggleCLI-Runner/releases/tag/v1.0.0
