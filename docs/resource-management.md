# Resource management

This is the authoritative reference for how the Runner admits work. It covers independent CPU and GPU resource pools, Kaggle capacity feedback, GPU quota observations and provider backoff. Every rule here is local software policy implemented in `src/kaggle_runner/store.py` and `operations.py`. Kaggle may still refuse, queue or throttle any workload.

## Independent resource pools

Each account has two resource pools:

| Pool | Default holds | Configurable range | Consumed by |
|---|---|---|---|
| CPU | 5 | 0–5 | One CPU script or notebook run |
| GPU | 2 | 0–2 | One GPU run (one `NvidiaTeslaT4` session; live runs observed two T4 devices) |

The **combined total of seven** in `total` is informational. It is the sum of the two pools, not a third admission limit. The defaults match the per-pool batch session limits that Kaggle reported for one account in historical tests (see [Capacity observations](capacity-observations.md)). They are not a guarantee for any account.

### Holds and occupancy

A **hold** is derived from the persisted phase. It is not a separate counter.

| Field | Phases counted |
|---|---|
| `held` | `RESERVED`, `DISPATCHING`, `UNCERTAIN`, `TRACKED` |
| `occupied` | `TRACKED` only (accepted, not yet terminal) |
| `reserved` | `held - occupied` |
| `local_free` | `max(0, limit - held)` |

Consequences:

- **Transactional reservation.** The capacity check and the insert of the `RESERVED` row happen in one `BEGIN IMMEDIATE` SQLite transaction. Concurrent `kgr submit` processes on the same installation can never over-admit a pool.
- **Independent saturation.** A full GPU pool does not affect CPU admission, and the reverse is also true. This was verified offline in both saturation orders.
- **Terminal release, exactly once.** A hold ends when the run leaves the holding phases (`FINISHED`, `REJECTED`, `NOT_SENT`, `OPERATOR_RESOLVED`). Because each phase change is revision-guarded, a run is released at most once.
- **Restart persistence.** Holds survive process exit, crashes and reboots because they are rows in the ledger.
- **Uncertain holds.** An `UNCERTAIN` run keeps its hold until recovery attributes or an operator resolves it. It is never released by elapsed time.
- **Lowered limits.** Lowering a limit with `kgr configure` releases nothing. New work is admitted only after `held` drops below the new limit, and already-reserved runs above it are blocked at the dispatch claim.

### Runner-tracked occupancy versus Kaggle activity

Pools count only runs submitted through this installation. The Runner cannot see interactive notebooks, runs started from the Kaggle website or the official CLI, or other installations using the same account. Kaggle can therefore refuse a submission while the local pool shows free holds. A free local hold is a precondition for sending, not a prediction of acceptance.

### Pool fencing

`kgr recover --pause cpu|gpu --reason TEXT` fences one pool. New reservations fail with `POOL_PAUSED`, and reserved runs are blocked at claim with `POOL_BLOCKED` (they become `NOT_SENT`). Existing tracked runs continue to be observed normally. `kgr recover --resume` lifts the fence only after the pool has zero holds and you supply dated evidence after the fence (see the [CLI reference](cli-reference.md#recover)). The Runner also fences a pool automatically when an operator-resolved run is later observed still active.

### Provider capacity feedback

When Kaggle explicitly refuses a send with `Maximum batch CPU|GPU session count of N reached`, the run becomes `REJECTED` with `CAPACITY_CPU` or `CAPACITY_GPU`, and **only that pool** is gated:

1. The pool's capacity gate closes. `retry_at` is set to the later of 60 s and any `Retry-After` delay.
2. While the gate is closed, new reservations fail with `CAPACITY_GATE` (exit 4).
3. After `retry_at`, or as soon as a tracked run in that pool reaches a terminal status (subject to any server delay), exactly **one** trial reservation is admitted.
4. If the trial is accepted, the gate opens. If it is refused for capacity again, the gate re-closes. If its outcome is uncertain, the next trial waits at least another 60 s.

A capacity refusal does not set provider backoff and does not affect the other pool.

## GPU quota management

### What Kaggle reports

GPU quota is the account's provider-reported GPU compute-time allowance. It is a separate concept from GPU holds (how many GPU runs may overlap) and from provider backoff. The Runner reads it only from Kaggle's `GetAcceleratorQuotaStatistics` endpoint:

| Kaggle wire field | Runner field | Notes |
|---|---|---|
| `gpuQuota.totalTimeAllowed` | `total_seconds` | Allowance in the current window |
| `gpuQuota.timeUsed` | `used_seconds` | Time consumed in the current window |
| `gpuQuota.timeReserved` | `reserved_seconds` | "Reserved by currently-running sessions" (SDK description) |
| `gpuQuota.minimumTimeAllowed` | `minimum_seconds` | Minimum guaranteed allowance, if reported |
| `quotaRefreshTime` | `refresh_at` | Provider-reported time when the window resets |
| — | `remaining_seconds` | **Calculated**: `max(0, total_seconds - used_seconds)`; null if either is missing |

Any field Kaggle omits is stored as null. Nothing is hardcoded: no allowance, weekday or reset time appears in the source. One account observed `totalTimeAllowed = 108000s` (30 hours) with a refresh at `00:00:00Z`. That is an example observation, not a provider guarantee for any account.

### Duration normalization

Kaggle sends durations as proto3 JSON strings such as `"99017.006s"`. The pinned SDK's `TimeDeltaSerializer` round-trip discards whole days. Live, `108000s` became `21600s` and `99017.006s` became the invalid `12617.6.0s`. The Runner therefore parses the **raw** wire strings itself and accepts only well-formed `N[.fraction]s` durations and RFC 3339 timestamps with an explicit offset. Malformed values fail the read with `MALFORMED_QUOTA`.

### Meaning of the values

- `remaining_seconds` is **allowed minus used**. Kaggle does not publish a remaining or dispatchable value.
- `remaining_seconds` is **not** guaranteed dispatchable GPU time. Running sessions, accounting delays and pay-to-scale settings (not interpreted by the Runner) can make the usable amount differ.
- `reserved_seconds` is exposed separately. It is never added to or subtracted from `remaining_seconds`, and it never affects availability.
- Whether reserved time is later included in used time is **unverified**. The only live observation had `timeReserved = 0s`.

### Quota observations and events

Quota evidence is stored as account-scoped events in the ledger:

| Event | Recorded when |
|---|---|
| `GPU_QUOTA_OBSERVED` | A successful read. Holds the five provider values and the time the read was requested. |
| `GPU_QUOTA_READ_FAILED` | A read failed, or its reply was outdated. Holds the reason code. |
| `GPU_QUOTA_EXHAUSTED` | Kaggle refused a GPU `SaveKernel` for quota (`GPU_QUOTA`). Attributed to the run. |

The snapshot shown by `slots`, `report`, `list` and `refresh` is computed from the latest event of each kind.

### Quota snapshot fields

| Field | Meaning |
|---|---|
| `availability` | `available` (latest provider evidence has remaining > 0), `exhausted` (remaining ≤ 0, or a governing SaveKernel quota refusal), `unknown` (never observed, or total/used missing) |
| `source` | `GetAcceleratorQuotaStatistics`, `SaveKernel`, or null |
| `observed_at`, `age_seconds` | Local time of the latest successful observation, and its age |
| `freshness` | `never_observed`, `fresh` (age ≤ 300 s), `stale` |
| `fresh_for_seconds` | `300` |
| `refresh_due` | `refresh_at` is known and has passed |
| `recheck_due` | A GPU submission will perform the automatic recheck described below |
| `last_read_error` | `{code, at}` when the latest read attempt failed after the latest observation |
| `exhausted_by` | `{run_id, at}` when the exhaustion comes from a SaveKernel refusal |

Freshness only describes the data; a stale observation does not block anything. The 300-second freshness window and retry spacing are **local software policy**, not Kaggle guarantees.

### Precedence and ordering rules

- The newer provider evidence wins. A SaveKernel quota refusal outranks any observation whose read was **requested** at or before the refusal, even if that read was recorded later. A tie fails closed (exhausted).
- A successful read whose `refresh_at` is **earlier** than the recorded one belongs to an outdated window. It is rejected as `OUTDATED_QUOTA`, recorded as a failed read, and never changes availability.
- A failed read never changes availability.
- **Quota replenishment is never fabricated from the local clock.** Only a new provider observation with remaining time reopens GPU submission.

### Explicit quota refresh versus execution-state refresh

| Command | Reads quota from Kaggle? |
|---|---|
| `kgr slots --quota` | **Yes**. This is the explicit quota refresh. It is single-flight per account across processes: concurrent callers wait (up to 45 s) and reuse the recorded result (`quota.queried: false`). |
| `kgr slots`, `kgr report`, `kgr refresh`, `kgr status` | No. These reconcile run status only. |
| `kgr slots --cached`, `kgr report --cached`, `kgr list` | No network at all |
| `kgr submit --compute gpu` | Only the targeted recheck below |
| `kgr submit --compute cpu` | Never |

### When a GPU submission rechecks quota

A GPU `submit` normally makes **no** quota call. It uses the recorded snapshot. It makes one targeted recheck only when **all** of these hold (`recheck_due`):

1. Availability is `exhausted`.
2. A provider `refresh_at` is known and has passed.
3. No successful observation has been made since `refresh_at`.
4. No failed read has occurred since `refresh_at` within the last 300 s.

Concurrent GPU submissions that reach the same decision share one provider read. If the recheck fails, the submission is refused with `GPU_QUOTA_EXHAUSTED`, and a later submission retries no sooner than 300 s after the failure. If the recheck shows the account still exhausted, with a new `refresh_at`, no further automatic recheck happens until that new time. Without a known `refresh_at`, there is no automatic recheck, and only `kgr slots --quota` can observe replenishment. An active provider backoff defers the recheck without recording a failure.

### Admission policy

| Quota state | GPU submission | CPU submission |
|---|---|---|
| `available` (fresh or stale) | Admitted (subject to holds, backoff, fence) | Unaffected |
| `unknown` (never observed or fields missing) | Admitted; Kaggle remains authoritative at SaveKernel | Unaffected |
| `exhausted`, refresh time not reached or unknown | Refused locally, `GPU_QUOTA_EXHAUSTED`, exit 4, **no network call** | Unaffected |
| `exhausted`, `recheck_due` | One recheck; admitted only if the new observation shows remaining > 0 | Unaffected |
| `exhausted`, recheck failed < 300 s ago | Refused locally without a read | Unaffected |
| Outdated observation received | Ignored (`OUTDATED_QUOTA`); previous state retained | Unaffected |
| SaveKernel refusal newer than the last read request | `exhausted` (source `SaveKernel`) | Unaffected |

The quota check runs both before any network activity and again inside the reservation transaction.

## Provider rate limits

When Kaggle answers any request with HTTP 429, the Runner records an account-scoped **provider backoff**. Exceptions are a SaveKernel 429 whose message is a capacity or GPU quota refusal, which is handled as described above.

- The duration comes from `Retry-After` (delta seconds or an HTTP date), or **60 seconds** if the header is absent or invalid.
- The backoff is stored as a `PROVIDER_RATE_LIMIT` event with `not_before`. It is **monotonic**: a shorter later delay never shortens an active backoff.
- While it is active, every Kaggle request from every process using this installation is refused locally with `RATE_LIMIT` (exit 7). This covers token introspection, status reads, quota reads, downloads and sends, and both pools.
- It expires on its own at `not_before`. Nothing is retried automatically.
- A SaveKernel refused with 429 becomes `REJECTED` (`RATE_LIMIT`) and releases its hold.

`kgr slots --cached` shows `provider_throttle: {observed_at, not_before, active}`.

GPU quota exhaustion and provider backoff are independent. Quota exhaustion blocks only GPU submissions and never sets a backoff. A backoff blocks all requests but never changes quota availability.

## Resource decision table

| Situation | GPU submit | CPU submit | Network contact |
|---|---|---|---|
| Free GPU holds, quota available | Admitted and sent | — | Yes |
| Free GPU holds, quota exhausted (no recheck due) | `GPU_QUOTA_EXHAUSTED` (4) | Admitted | None for the GPU submit |
| GPU holds saturated, quota available | `LOCAL_CAPACITY` (4) | Admitted | Authentication and preflight only |
| Quota unknown | Admitted; Kaggle may refuse with `GPU_QUOTA` | Admitted | Yes |
| Quota observation stale or refresh time passed, availability `available` | Admitted (staleness never blocks) | Admitted | Yes |
| Exhausted and refresh time passed | One recheck, then admit or refuse | Admitted | Quota read |
| Active provider backoff | `RATE_LIMIT` (7) | `RATE_LIMIT` (7) | None |
| Capacity gate closed for a pool | `CAPACITY_GATE` (4) in that pool | Unaffected in the other pool | Authentication and preflight only |
| Uncertain run with the same fingerprint | `UNRESOLVED_INTENT` (5) | Same rule in each pool | Authentication and preflight only |
| Pool fenced | `POOL_PAUSED` (5) in that pool | Unaffected in the other pool | Authentication and preflight only |

## Limits of this model

- Local holds do not guarantee remote hardware, scheduling or start time.
- Overlapping local holds, overlapping outbound requests, provider acceptance and overlapping remote execution are different things. Only some have been observed live (see [Capacity observations](capacity-observations.md)).
- GPU quota exhaustion, the refresh-time recheck and replenishment are verified offline only. They have not been observed live.
