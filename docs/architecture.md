# Architecture

This document describes the current software architecture of KaggleCLI-Runner 1.0.0: its components, persistent state, concurrency model and extension boundaries. The behavior of runs and resources is specified in [Execution lifecycle](execution-lifecycle.md) and [Resource management](resource-management.md); this document explains how the implementation enforces it.

## Boundaries

The Runner is a standalone command-line application. Each invocation is a short-lived foreground process. There is no daemon, scheduler, server or background thread that outlives a command.

```mermaid
flowchart LR
    user["Operator, script or<br/>external tool"] -->|"kgr ... --json"| cli
    subgraph runner["kaggle_runner package"]
        cli["cli.py<br/>parser, envelope, rendering"]
        inputs["inputs.py<br/>validation, packaging"]
        ops["operations.py<br/>Engine: submit, refresh,<br/>retrieve, recover, quota"]
        store["store.py<br/>SQLite ledger, snapshots, locks"]
        adapter["kaggle.py<br/>provider adapter"]
        errors["errors.py<br/>RunnerError"]
        cli --> inputs
        cli --> ops
        cli --> store
        ops --> inputs
        ops --> store
        ops --> adapter
    end
    store --> disk[("%LOCALAPPDATA%\\KaggleCLI-Runner<br/>ledger.sqlite3, runs\\, locks\\")]
    adapter -->|"HTTPS, bearer token"| api["api.kaggle.com<br/>kagglesdk services"]
    adapter -->|"HTTPS, no credentials"| blob["Signed output URLs"]
```

Every module raises `RunnerError`. `cli.py` converts it into the JSON or text envelope and the process exit code.

External consumers, including shell scripts, CI jobs and coding assistants, use the Runner only through the `kgr` command and its JSON envelope. They are optional clients and not dependencies; the package contains no integration code for any of them.

## Production modules

| Module | Responsibility | Must not |
|---|---|---|
| `__init__.py` | Package marker (the version is defined only in `pyproject.toml`) | Authenticate on import |
| `__main__.py` | `python -m kaggle_runner` entry point that calls `cli.main` | — |
| `cli.py` | Argument parsing for the twelve commands, state-root resolution, command dispatch, result envelope, exit codes, human rendering, run views | Contact Kaggle directly; echo raw argument values in parse errors |
| `errors.py` | `RunnerError(code, message, exit_code, run_id)` | — |
| `inputs.py` | Offline source and attachment validation, submission fingerprint, generated kernel metadata | Import or execute user code; touch the ledger or network |
| `operations.py` | `Engine`: submission sequence, reconciliation, quota reads, retrieval, recovery, operator identity | Hold a SQLite transaction across a provider call |
| `store.py` | SQLite schema and transactions, pools and holds, run phases, events, provider backoff, GPU quota snapshot, snapshots on disk, file locks | Import the SDK, read credentials or make remote calls |
| `kaggle.py` | `Adapter`: token verification, `SaveKernel`, receipt classification, exact-version status, logs and output, recovery attribution, quota parsing, safe downloads | Discover credentials on import; use `kaggle.api`; follow redirects; retry a send |

`cli.main(argv, root=None, adapter_factory=None)` accepts an alternative state root and adapter factory. The offline tests use these parameters to inject synthetic providers. They are not exposed as CLI options.

## Provider adapter

- **SDK usage.** The adapter uses the generated `kagglesdk` service clients (`KernelsApiClient`, `OAuthClient`) through its own transport. It never imports `kaggle.api`, which authenticates on import.
- **Transport.** It uses one `requests.Session` per adapter with `trust_env = False`, so `.netrc`, proxy variables and environment TLS overrides are ignored. It sends a bearer token from `KAGGLE_API_TOKEN` and posts only to `https://api.kaggle.com/v1/...`, with no redirects and zero transport retries.
- **Credential binding.** `verify()` introspects the token, and the token's username must equal the configured account's username. The adapter verifies once per process before its first provider call.
- **Raw responses.** Responses are read as raw JSON rather than through SDK model round-trips, so protobuf defaults cannot invent evidence such as a default `QUEUED` status, and quota durations are not corrupted (see [Kaggle behavior](kaggle-behavior.md#installed-sdk-behavior)).
- **Deadlines.** Reads have a 5-second request timeout, and a `refresh` pass has a 30-second total deadline. Under a deadline, reads run in a daemon thread so that a stalled response cannot block the command, and late replies are discarded. `SaveKernel` is never run under a deadline thread.
- **Error mapping.** HTTP 401/403 map to exit 3. HTTP 429 records provider backoff through a callback into the store. A `SaveKernel` error body that still carries a reference or version is treated as uncertain, never as a refusal.
- **Downloads.** Signed output URLs are fetched through a separate session without credentials, restricted to HTTPS on known storage hosts, with identity encoding and no redirects.

## Persistent storage

### Location and layout

The state root is `%LOCALAPPDATA%\KaggleCLI-Runner` (`STORAGE_ROOT` if `LOCALAPPDATA` is missing or relative).

```text
KaggleCLI-Runner\
  installation.id           installation UUID, written once
  install.lock              serializes first-time creation
  ledger.sqlite3            the ledger (schema version 1, layout 1)
  locks\quota-<account>.lock
  runs\<account-id>\<run-id>\
      dispatch.lock         per-run sender lock
      package\work.py | work.ipynb
      package\kernel-metadata.json
      output\               default `kgr output` destination
```

On startup, a non-empty root without a ledger, or a ledger whose installation identity or schema version does not match the marker, fails with `STORAGE_INTEGRITY`. The Runner never re-initializes over existing state. Linked paths (symbolic links, junctions) anywhere in managed paths are refused.

### Schema

| Table | Purpose | Key constraints |
|---|---|---|
| `installation` | Identity, `schema_version = 1`, `layout = 1` | Checked at the start of every transaction |
| `accounts` | `account_id` (UUID), `username`, `canonical` (lower-case, unique), `credential_ref` (default `env:KAGGLE_API_TOKEN`) | Identity columns immutable (trigger) |
| `pools` | One row per `(account_id, compute)`: `budget`, `generation`, capacity gate (`gated`, `retry_at`, `server_until`, `trial`, `rejected_run`, `rejected_at`, `reason`), fence (`paused`) | `budget` 0–5 for CPU, 0–2 for GPU |
| `runs` | `run_id`, `account_id`, `compute`, `fingerprint`, `key`, `expected_slug`, `created_at`, `phase`, `revision`, `generation`, JSON `payload` | `phase` restricted to the eight phases; unique `(account_id, key)` and `(account_id, expected_slug)`; identity columns immutable (trigger) |
| `events` | Append-only history: `sequence`, `account_id`, optional `compute` and `run_id`, `at`, `change`, `evidence` | Foreign keys to accounts, pools and runs |

The run `payload` holds mutable details: kernel metadata, snapshot path, source hash, timeout, reference, version, URL, status observations, read errors, codes, artifacts and disposition. Large or unbounded values (sources, outputs) are kept on disk, not in SQLite.

Indexes support the hot paths: `active` (holding phases per pool), `ambiguity` (fingerprint lookups), `history` and `pool_history` (newest first), and `run_events`.

### Event history

Every phase change appends an event named after the new phase. Other events are `CONFIGURE`, `FENCED`, `RESUMED`, `OPERATOR_FINDING`, `PREVIOUS_ARTIFACT`, `PROVIDER_RATE_LIMIT`, `GPU_QUOTA_OBSERVED`, `GPU_QUOTA_READ_FAILED` and `GPU_QUOTA_EXHAUSTED`. Provider backoff and quota state are derived from the latest relevant events rather than separate tables, which kept schema version 1 unchanged when these features were added.

### Identity model

| Identity | Scope | Notes |
|---|---|---|
| Installation | One state root | UUID in `installation.id`, mirrored in the ledger |
| Account | Installation | Runner-generated UUID; username matched case-insensitively |
| Resource pool | `(account_id, compute)` | Independent budget, gate, fence and generation |
| Run | Global UUID, owned by one account | All run lookups also check the owning account (`OWNER_MISMATCH`, `RUN_NOT_FOUND`) |
| Caller key | Per account | Same key in different accounts names different runs |
| Kernel reference | `username/run-<run-id hex>` | Unique per run, so attribution never depends on Kaggle's "latest" version |
| Snapshot | `runs\<account>\<run>\package` | Bound to the run by SHA-256 and fingerprint |
| Artifact record | Run, exact reference and version | Rejected if the run's identity no longer matches |

## Concurrency and transactions

### SQLite

- Every connection uses `foreign_keys = ON`, `synchronous = FULL` and a 4-second busy timeout. A busy or locked database surfaces as `BUSY` (exit 5), and the command can be retried safely.
- Every state change is a short `BEGIN IMMEDIATE` transaction. Admission (provider backoff check, GPU quota check, duplicate-intent check, fence, capacity and gate) and the `RESERVED` insert happen in **one** transaction, so concurrent processes cannot over-admit.
- Run updates are compare-and-set on `revision`. A delayed observation, a competing refresher or a stale recovery cannot overwrite newer state (`STALE_REVISION`).
- Pool `generation` changes when a pool is fenced or a capacity gate trial is issued. A reservation made under an older generation is refused at claim (`POOL_BLOCKED`).

### No network inside write transactions

No provider call runs while a SQLite write transaction is open. Every store method commits before returning, and `operations.py` calls the adapter only between store calls. There are two reasons for this:

1. SQLite has a single writer. A slow or stalled HTTP request inside a write transaction would block every other `kgr` process on the machine, including status reads and other pools.
2. A transaction cannot make a remote side effect atomic. The design instead records intent first (`RESERVED`, then `DISPATCHING`), sends, and records the outcome afterwards. A crash at any point leaves a phase that reconciliation can interpret.

The offline transport concurrency test verifies this: while seven mocked `SaveKernel` requests are blocked in HTTP, the test process can still acquire an exclusive lock on the ledger.

### Windows file locks

`msvcrt.locking` byte-range locks (non-blocking, with bounded polling) serialize operations across processes:

| Lock | Scope | Held during | Contended result |
|---|---|---|---|
| `install.lock` | Installation | First-time creation and startup check | Waits |
| `runs\...\dispatch.lock` | One run | Staging, reservation, claim, send and receipt commit; reconciliation of a reserved, dispatching or uncertain run; operator resolution | `BUSY` for the second process; reconciliation leaves the run untouched |
| `locks\quota-<account>.lock` | Account | One GPU quota read and its recording | Waits up to 45 s, then reuses the result |

There is no account-wide execution lock. Sends for different runs proceed in parallel; only their short ledger transactions are serialized. The per-run lock lets reconciliation tell a live sender (lock held) from a crashed one (lock free).

### Crash consistency

- Snapshots are written to a temporary file, flushed with `fsync` and renamed into place before the reservation commits. They are never rewritten afterwards.
- A staged directory whose reservation never committed is removed. If the commit outcome is unknown, the directory is kept as evidence.
- Each phase is durable before the next external step. A crash leaves `RESERVED` (nothing sent, released at next reconciliation), `DISPATCHING` (outcome unknown, becomes `UNCERTAIN`) or a settled phase. See [Failure scenarios](execution-lifecycle.md#failure-scenarios).
- Retrieved logs and outputs are staged in a temporary directory beside the destination and published with a single rename.

### Stale-observation protection

- Status observations apply only at the revision that authorized the read.
- A GPU quota observation records the time its request was **sent**. A `SaveKernel` quota refusal recorded after that time is not superseded by the observation, even if the observation commits later.
- A quota reply for an older window (an earlier `refresh_at` than already recorded) is stored as a failed read with `OUTDATED_QUOTA` and never applied.
- Provider backoff is monotonic: a new record never shortens an active `not_before`.

## Security properties

- The token is read only from the process environment, sent only to `api.kaggle.com`, and never written to the ledger, events, results or logs. `credential_ref` stores a reference, not a secret.
- Error messages are fixed strings. Raw provider bodies, argument values and signed URLs are never printed.
- Submitted sources are never imported or executed locally. Downloaded outputs are never executed or extracted.
- Human output escapes non-printable characters from file names and provider status.

## Multi-account foundations

Version 1.0.0 is a **single-account** product. `kgr configure` registers one account, every command uses the first configured account, and a second owner is refused with `ACCOUNT_CONFLICT`.

**Already account-scoped** (and exercised by offline tests that place synthetic accounts in one ledger):

- Pools, holds, capacity gates and fences, keyed by `(account_id, compute)`.
- Runs, caller keys, kernel slugs, events, reports and snapshot directories.
- Provider backoff and GPU quota observations, keyed by account.
- `credential_ref` per account row.
- Owner checks on every run operation.

**Current singleton assumptions:**

- `Store.account()` returns the first configured account. There is no CLI option to select an account.
- The adapter reads one environment variable, `KAGGLE_API_TOKEN`. `credential_ref` is recorded but not yet resolved.
- `configure` refuses a second owner.

**What production multi-account support would require** (not implemented):

- A credential-selection mechanism that resolves `credential_ref` per account without exposing secrets.
- Explicit account selection on every command, with authorization rules that prevent operating on another account's runs.
- Per-account isolation of provider backoff (already modeled) and a decision on whether accounts on one machine share any provider limits.
- Awareness that all accounts share one SQLite file with a single writer. Write throughput is bounded by that writer; separate state roots per account remain an option.

## Measured performance

The following was measured on one local disk with the synthetic benchmark `tests\bench_runner_store.py` before 1.0.0. These are observations of that environment, not guarantees.

| History rows | Ledger size | Active-run query p50 | Recent report p50 | Wide report p50 | Reserve p50 / max |
|---|---|---|---|---|---|
| 1,000 | 1.4 MB | 1.7 ms | 3.0 ms | 7.3 ms | 11.5 ms / 1.6 s |
| 10,000 | 11.3 MB | 2.8 ms | 2.2 ms | 64 ms | 11.4 ms / 0.97 s |
| 100,000 | 114 MB | 1.9 ms | 3.6 ms | 796 ms | 11.2 ms / 2.5 s |

- Active-run and recent-history reads stayed flat as history grew, because they use the `active` and `history` indexes.
- An unbounded report grows linearly with matching history, because it counts every matching row.
- Write tail latency under contention reached about 2.5 s, which is within the 4-second busy timeout. No `BUSY` errors occurred in the benchmark.

Scaling beyond this, including many accounts or many concurrent writers, has not been measured. The full measurements are in the [implementation report](archive/SOFTWARE-CENTRIC-IMPLEMENTATION-REPORT.md#7-scalability-measurements-actual-synthetic) (historical).
