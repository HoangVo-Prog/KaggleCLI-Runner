# Concepts & Execution Lifecycle

This document explains how `kgr` validates inputs, manages the lifecycle of a run, tracks exact kernel versions, and admits CPU and GPU workloads.

## 1. Inputs, attachments, and artifacts

- **Supported sources:** UTF-8 non-blank `.py` scripts (syntax-checked via Python's `compile()`, never executed locally) and nbformat `4` `.ipynb` notebooks with Python language metadata.
- **Submission settings:** Every run requests `language = "python"`, `is_private = false`, `enable_internet = true`, `enable_tpu = false`, and `machine_shape = "NvidiaTeslaT4"` for GPU runs.
- **Notebook normalization:** Before sending `SaveKernel` (and during `GetKernel` reconciliation), code cell `outputs` are cleared and list-form cell `source` lines are joined into a string.
- **Attachments:** `--dataset OWNER/DATASET` and `--model OWNER/MODEL/FRAMEWORK/VARIATION/VERSION` are sorted and deduplicated case-insensitively.
- **Timeouts:** `--timeout-seconds N` maps to `session_timeout_seconds` on `SaveKernel`. Omitting it sends no field, applying Kaggle's default session limit. Because `GetKernel` does not return `sessionTimeoutSeconds`, timeout cannot be read back from Kaggle.
- **Snapshots & fingerprints:** `kgr` copies the exact source bytes into `package/work.py` or `package/work.ipynb` alongside `kernel-metadata.json`, computes the SHA-256 of the source bytes, and derives a canonical `fingerprint` over `{sha256, settings, timeout_seconds}`.
- **Exact-version outputs:** Both `kgr logs` and `kgr output` query Kaggle strictly with `version_label = v<version>`. Output destinations must not exist (`FRESH_DESTINATION_REQUIRED`) and must be free of symlinks, `..` traversal, Windows reserved filenames, and `~`. Downloads are restricted to `https://storage.googleapis.com`, `*.storage.googleapis.com`, or `*.kaggleusercontent.com`, verified against `Content-Length`, and recorded with file sizes and SHA-256 digests.

## 2. Run lifecycle (local phase vs. remote status)

A run has two distinct states:

- **`phase`** (local ledger state, controlled by `kgr`): `RESERVED`, `DISPATCHING`, `UNCERTAIN`, `TRACKED`, `NOT_SENT`, `REJECTED`, `FINISHED`, `OPERATOR_RESOLVED`.
- **`status` / `raw_status`** (remote Kaggle state for version `vN`): `QUEUED`, `RUNNING`, `NEW_SCRIPT`, `COMPLETE`, `ERROR`, `CANCEL_REQUESTED`, `CANCEL_ACKNOWLEDGED`.

```mermaid
stateDiagram-v2
    [*] --> RESERVED: "reserve() in SQLite"
    RESERVED --> NOT_SENT: "pre-dispatch failure / stale cleanup"
    RESERVED --> DISPATCHING: "claim() under sender_lock"
    DISPATCHING --> TRACKED: "SaveKernel confirmed ref + v1"
    DISPATCHING --> REJECTED: "SaveKernel refused"
    DISPATCHING --> UNCERTAIN: "lost receipt / timeout / crash"
    UNCERTAIN --> TRACKED: "recover via GetKernel v1 exact match"
    UNCERTAIN --> OPERATOR_RESOLVED: "kgr recover --disposition"
    TRACKED --> FINISHED: "status COMPLETE or ERROR"
    TRACKED --> OPERATOR_RESOLVED: "kgr recover --disposition"
    OPERATOR_RESOLVED --> TRACKED: "reconcile sees QUEUED or RUNNING"
```

### Holding vs. released phases

| Phases holding a pool slot | Released phases (no hold) |
|---|---|
| `RESERVED`, `DISPATCHING`, `UNCERTAIN`, `TRACKED` | `NOT_SENT`, `REJECTED`, `FINISHED`, `OPERATOR_RESOLVED` |

A hold is released **only** when:
1. Dispatch never left (`NOT_SENT`) or Kaggle explicitly rejected the send (`REJECTED`),
2. Kaggle reports terminal `COMPLETE` or `ERROR` for the exact attributed version (`FINISHED`), or
3. An operator records a dated disposition after a failed targeted reconciliation (`OPERATOR_RESOLVED`).

## 3. Exact-version attribution and recovery

Each submission gets a fresh UUID `run_id` and a unique slug `run-<run_id_hex>`. Confirmed acceptance always targets **version 1** of `<username>/run-<hex>`.

If a network timeout, malformed reply, or process crash leaves a run in `UNCERTAIN` (exit `6`):
- **Never resubmit blindly.** Any new submission with the same `fingerprint` is blocked with `UNRESOLVED_INTENT`.
- Run `kgr recover <run_id>` (or `kgr refresh`). `kgr` reads `GetKernel` (latest and `v1`) and confirms `currentVersionNumber == 1`, exact slug, identical readable metadata (`datasetDataSources`, `modelDataSources`, `machineShape`, privacy, GPU, internet), and identical normalized source.
- Only if `GetKernel` itself fails and you have dated external evidence (such as inspecting the Kaggle UI) should you use `kgr recover <run_id> --disposition {ended-in-ui|not-submitted|pool-drained}`.

## 4. Independent resource pools & multi-account routing

- **Default limits:** **5 CPU holds** and **2 GPU holds** per account (configurable down to `0`). CPU and GPU pools are independent.
- **Dynamic slot routing (`v2.0`):** When multiple accounts are registered via `kgr account add`, unpinned `kgr submit` filters enabled, unfenced, unthrottled, non-exhausted accounts with `local_free > 0`, ranks them by strategy (`balanced`, `pack`, or `least-used`), and atomically reserves a hold (`select_and_reserve`).
- **Deterministic failover:** If an account fails pre-dispatch auth/throttle or Kaggle returns a definite `REJECTED` (`CAPACITY_*`, `GPU_QUOTA`, `RATE_LIMIT`), `kgr` fails over to the next eligible account. `kgr` **never** fails over on `UNCERTAIN` (exit `6`) to avoid creating duplicate remote kernels.
- **Member fair-share quotas:** `kgr quota set` caps active holds and 7-day GPU budget per `submitted_by` user across the fleet.
- **No external visibility:** `kgr` only counts runs submitted through its own ledger; Kaggle notebooks started from the web UI or another machine are invisible to local capacity checks.
- **Provider capacity feedback:** If `SaveKernel` rejects a workload with `Maximum batch CPU|GPU session count of N reached`, that pool enters a **capacity gate** (`gated = true`, minimum 60 s cooldown), allowing only a single `trial` submission after `retry_at` until a send succeeds.
- **Pool fencing:** Operators can pause new reservations/dispatches in a single pool via `kgr recover --pause <pool> --reason ...` and unpause with `--resume` only after all holds drain (`held == 0`).

## 5. GPU quota management

`kgr` tracks GPU quota as account-scoped ledger events (`GPU_QUOTA_OBSERVED`, `GPU_QUOTA_READ_FAILED`, `GPU_QUOTA_EXHAUSTED`):

- **Raw wire parsing:** `kgr` parses proto3 duration strings (`totalTimeAllowed`, `timeUsed`, `timeReserved`, `minimumTimeAllowed`) directly to avoid `kagglesdk`'s `TimeDeltaSerializer` day-truncation bug, and derives `remaining_seconds = max(0, total_seconds - used_seconds)`.
- **Reserved time:** `timeReserved` is reported separately and **not** subtracted from `remaining_seconds`, because Kaggle does not document whether it overlaps `timeUsed`.
- **Exhaustion gate:** GPU submissions are blocked locally (`GPU_QUOTA_EXHAUSTED`, exit `4`, zero network calls) when `remaining_seconds <= 0` or after a `SaveKernel` `GPU_QUOTA` refusal. CPU submissions are never blocked by GPU quota.
- **Targeted recheck:** Local time alone never replenishes quota. Only once the provider's `quotaRefreshTime` passes while exhausted does the next GPU `submit` perform a single-flight `GetAcceleratorQuotaStatistics` recheck (retrying at most once per `300 s` on transient read errors). Stale/earlier-window replies (`OUTDATED_QUOTA`) never clear newer exhaustion evidence.

## 6. Provider rate limits (HTTP 429)

When Kaggle returns HTTP 429 on an API call (other than capacity or GPU quota refusals), `kgr` records an account-wide monotonic backoff (`not_before`) using the `Retry-After` header (default `60 s` if absent). Until `not_before` expires, all remote operations (`submit`, `auth`, `slots`, `refresh`, `logs`, `output`) fail closed locally with `RATE_LIMIT` (exit `7`) without hitting Kaggle.
