# Execution lifecycle

This document defines how a Run moves from source validation to terminal reconciliation, which local phases exist, and how the Runner behaves when a process crashes or Kaggle's answer is lost. Capacity rules are covered in [Resource management](resource-management.md), and command syntax in the [CLI reference](cli-reference.md).

## Local phase versus remote status

The Runner keeps two separate kinds of state for every run:

| Concept | Field | Owner | Values |
|---|---|---|---|
| Local lifecycle phase | `phase` | Runner ledger | `RESERVED`, `DISPATCHING`, `UNCERTAIN`, `TRACKED`, `NOT_SENT`, `REJECTED`, `FINISHED`, `OPERATOR_RESOLVED` |
| Remote execution status | `raw_status` / `status` | Last observation of Kaggle's exact-version status | For example `QUEUED`, `RUNNING`, `COMPLETE`, `ERROR`, `NEW_SCRIPT`, `CANCEL_REQUESTED`, `CANCEL_ACKNOWLEDGED` |

Use these terms precisely:

- **Confirmed acceptance**: Kaggle returned a receipt with the expected kernel reference and a positive version, or recovery attributed version 1 exactly. Phase `TRACKED` (or later `FINISHED`) with `accepted_at` set.
- **Confirmed execution**: an exact-version status observation of `RUNNING`, `COMPLETE` or `ERROR`. Acceptance alone does not prove execution, because an accepted version can stay `QUEUED`.
- **Uncertain submission outcome**: a send may have happened, but no attributable receipt exists. Phase `UNCERTAIN`. It is never treated as a refusal.

## Phases

| Phase | Holds a slot | Meaning |
|---|---|---|
| `RESERVED` | yes | Admitted in the ledger; not yet claimed for sending |
| `DISPATCHING` | yes | Claimed by one process; `SaveKernel` may be in flight |
| `UNCERTAIN` | yes | The send outcome is unknown; reconciliation is required |
| `TRACKED` | yes | Kaggle accepted an exact version; it is not yet observed as terminal |
| `NOT_SENT` | no | Provably never sent |
| `REJECTED` | no | Kaggle explicitly refused the send |
| `FINISHED` | no | Exact version observed `COMPLETE` or `ERROR` |
| `OPERATOR_RESOLVED` | no | Hold released by an audited operator disposition |

`FINISHED` covers both outcomes. Inspect `raw_status` to distinguish successful from failed execution. A Kaggle `COMPLETE` status does not prove that your program produced correct results.

## State diagram

The diagram shows every transition the ledger accepts (`store.settle`, `store._observe`, `store._resolve`). No other transitions exist.

```mermaid
stateDiagram-v2
    [*] --> RESERVED: reserve (transaction)
    RESERVED --> DISPATCHING: claim
    RESERVED --> NOT_SENT: claim or snapshot check failed / sender died before claim
    DISPATCHING --> TRACKED: attributable receipt
    DISPATCHING --> REJECTED: explicit provider refusal
    DISPATCHING --> UNCERTAIN: lost, ambiguous or unattributable receipt / sender died
    UNCERTAIN --> TRACKED: exact version 1 attributed by recovery
    TRACKED --> FINISHED: exact version COMPLETE or ERROR
    TRACKED --> OPERATOR_RESOLVED: operator disposition
    UNCERTAIN --> OPERATOR_RESOLVED: operator disposition
    DISPATCHING --> OPERATOR_RESOLVED: operator disposition
    OPERATOR_RESOLVED --> TRACKED: exact version observed QUEUED/RUNNING/NEW_SCRIPT (pool fenced)
    OPERATOR_RESOLVED --> FINISHED: exact version COMPLETE or ERROR
    NOT_SENT --> [*]
    REJECTED --> [*]
    FINISHED --> [*]
```

Every change increments the run's `revision` and appends an event. A writer must present the revision it read; otherwise the change is refused with `STALE_REVISION`.

## Submission sequence

`kgr submit` performs these steps in order. Each numbered step either succeeds or stops the submission.

1. **Input validation.** The source is parsed but never executed. Attachments and settings are validated. See [Inputs and artifacts](inputs-and-artifacts.md#source-validation).
2. **Identity.** The Runner computes the SHA-256 of the original bytes (`sha256`) and a **submission fingerprint**: a SHA-256 over the source hash, generated execution settings and timeout.
3. **Caller-key replay.** If `--key` is already recorded for the account, the existing run is returned and nothing is sent. A different fingerprint under the same key gives `KEY_CONFLICT`.
4. **GPU quota gate** (GPU only). See [Resource management](resource-management.md#admission-policy).
5. **Authentication.** Provider backoff is checked, then the token is introspected and must match the configured account.
6. **Preflight reconciliation.** Outstanding runs in the same pool are reconciled, so finished runs release their holds. An authentication failure or rate limit stops here with nothing sent.
7. **Immutable source snapshot.** A new run directory is created, and the original bytes (`work.py` or `work.ipynb`) and the generated `kernel-metadata.json` are written atomically under `runs\<account-id>\<run-id>\package\`. The per-run `dispatch.lock` is held from this point until the receipt is committed.
8. **Transactional reservation.** One SQLite write transaction checks the following, then inserts the run as `RESERVED`: caller key, provider backoff, GPU quota, duplicate-intent protection, pool fence, local capacity and capacity gate.
9. **Snapshot verification.** The snapshot is re-read and checked against the recorded source hash, manifest and fingerprint. Any difference ends the run as `NOT_SENT` with `SNAPSHOT_CHANGED`.
10. **Dispatch claim.** A second transaction re-checks backoff, duplicate intents, fence, pool generation and the limit, then moves the run to `DISPATCHING` and records `dispatched_at`.
11. **SaveKernel request.** Exactly one request is sent, using the verified snapshot bytes, outside any database transaction, with no HTTP retries and no redirects.
12. **Receipt classification.** The result is committed as `TRACKED`, `REJECTED` or `UNCERTAIN`.

If the reservation transaction itself fails, the unreferenced run directory is removed. A directory whose reservation outcome is unknown is never removed.

### Receipt classification

| Kaggle reply | Phase | Code |
|---|---|---|
| Positive version, with a reference or URL matching `OWNER/run-<hex>` (the `/code/OWNER/SLUG` path form is accepted) | `TRACKED` | `ACCEPTED` |
| Same, but Kaggle lists invalid tags or data sources | `TRACKED` | `CONTRACT_MISMATCH` (exit 9) |
| Error text `Maximum batch CPU/GPU session count of N reached` for the requested pool | `REJECTED` | `CAPACITY_CPU` / `CAPACITY_GPU` |
| Error text mentioning GPU and quota | `REJECTED` | `GPU_QUOTA` |
| Other explicit error text without any identity fields | `REJECTED` | `REMOTE_REJECTED` |
| HTTP 400/422, 401, 403, 404, 429 without identity fields | `REJECTED` | `INVALID_REQUEST`, `AUTH_FAILED`, `PERMISSION_DENIED`, `NOT_FOUND`, `RATE_LIMIT` |
| HTTP 5xx, transport failure, timeout, malformed or contradictory reply, any reply carrying identity fields alongside an error, unexpected exception | `UNCERTAIN` | `REMOTE_SERVICE`, `UNCERTAIN_RECEIPT`, `LOST_RECEIPT`, … |
| A receipt whose reference does not match the run's own slug | `UNCERTAIN` | `UNATTRIBUTED_RECEIPT` |

A refusal is recorded only when Kaggle's answer is explicit. An error that might have arrived after acceptance is classified as uncertain, never as refused.

## Exact-version attribution

Every run has its own kernel slug, `run-<run-id without hyphens>`, under the configured username. A confirmed run is bound to exactly one kernel reference and one positive version. All later reads (`status`, `logs`, `output`) request that exact version (`version_label = vN`), never "latest".

## Queueing and execution

After acceptance, Kaggle decides when the version starts. The Runner observes the remote status only when you run `status`, `refresh`, `report`, `slots` or `recover`. There is no background polling. A run that stays `QUEUED` keeps its hold, and the Runner never cancels or replaces it. Kaggle has kept an accepted GPU version queued for more than an hour (see [Kaggle behavior](kaggle-behavior.md#queueing-and-scheduling)). The requested `--timeout-seconds` limits execution time, not queue waiting.

## Terminal observation and slot release

Only an exact-version observation of `COMPLETE` or `ERROR` moves a `TRACKED` run to `FINISHED`. That transition releases the hold exactly once, because occupancy is derived from the phase and the transition is revision-guarded. Every other observation, including `CANCEL_REQUESTED`, `CANCEL_ACKNOWLEDGED`, `NEW_SCRIPT` and unknown values, keeps the run `TRACKED` and keeps its hold.

## Artifact retrieval

`logs` and `output` require a confirmed version. They can be used at any phase after acceptance, including while the run is still active. Retrieved artifacts are recorded on the run with their exact reference and version. Re-retrieving into a different destination records the previous manifest as a `PREVIOUS_ARTIFACT` event. See [Inputs and artifacts](inputs-and-artifacts.md).

## Reconciliation

`status`, `refresh`, `report`, `slots`, `recover` and the `submit` preflight all use the same reconciliation step. It handles runs by phase:

| Phase | Action |
|---|---|
| `TRACKED` | Read the exact-version status and record it |
| `OPERATOR_RESOLVED` with a version (targeted only) | Read the exact-version status; may return to `TRACKED` or move to `FINISHED` |
| `RESERVED` | If the per-run lock is free (the sender died before claiming): `NOT_SENT`, `INTERRUPTED_BEFORE_DISPATCH`. If a live process holds it: left untouched. |
| `DISPATCHING` | If the lock is free (the sender died): `UNCERTAIN`, `INTERRUPTED_DISPATCH`, then attempt recovery. If held: left untouched. |
| `UNCERTAIN` | Attempt [recovery](#recovery) |
| `NOT_SENT`, `REJECTED`, `FINISHED` | Not reconciled |

Protection against stale results:

- An observation is applied only if the run's revision is unchanged since the read began. A delayed read cannot overwrite a newer result or a newer read error.
- A failed read records `read_error` and `read_error_at` but keeps the last good observation. `observation_freshness` then becomes `stale_after_read_error`.
- A reply that arrives after the per-read deadline is discarded.

## Recovery

Recovery is the conservative reconciliation of an `UNCERTAIN` run. It never resends. The run's own verified snapshot is compared with what Kaggle holds under the run's unique slug:

1. `GetKernel` for the slug must report `currentVersionNumber == 1` and the expected reference. Anything else, including more than one version, is ambiguous and nothing is attributed.
2. `GetKernel` for version 1 must match the expected title, slug, kernel type, language, `isPrivate = false`, `enableGpu`, `enableTpu = false`, `enableInternet = true`, dataset and model sources (case-insensitive, with absent lists treated as empty), machine shape (`NvidiaTeslaT4` for GPU; absent, empty or `"None"` for CPU) and the source text. Notebooks are compared as JSON after outputs are cleared.
3. On a full match, the run becomes `TRACKED` at version 1, and its status is read in the same step.

If Kaggle reports the kernel as not found, or any check fails, the run stays `UNCERTAIN` and keeps its hold. A targeted reconciliation (`status`, `refresh RUN_ID` or `recover RUN_ID`) records this as `EXACT_VERSION_UNRESOLVED`. A not-found answer is **not** proof that nothing was submitted, because Kaggle may not have published the kernel yet.

Kaggle does not return the requested session timeout from `GetKernel`, so the timeout cannot be part of attribution. See [Kaggle behavior](kaggle-behavior.md#installed-sdk-behavior).

## Failure scenarios

| Situation | Resulting state | What happens next |
|---|---|---|
| Process crashes before reservation commits | No run (staged directory may remain) | Nothing was sent. See [orphan inspection](maintainer-checklist.md#backup-restore-and-orphan-inspection). |
| Process crashes after reservation, before claim | `RESERVED` | The next reconciliation records `NOT_SENT` and releases the hold. A keyed replay returns the same run. |
| Process crashes during dispatch (before or after the HTTP send) | `DISPATCHING` | The next reconciliation records `UNCERTAIN` and attempts recovery. The hold is kept, and identical new intents are blocked (`UNRESOLVED_INTENT`). |
| Kaggle accepts but the response is lost | `UNCERTAIN` | Recovery attributes version 1 if source and settings match exactly; otherwise the run stays uncertain. |
| A status response is stale or delayed | Unchanged | It is discarded by the revision check. |
| A status read fails | Unchanged phase, `read_error` set | The hold is kept; retry later. |
| Local source evidence is corrupted before claim | `NOT_SENT`, `SNAPSHOT_CHANGED` | Nothing was sent; the hold is released. |
| Local source evidence is corrupted after a send | Unchanged phase, `read_error = SNAPSHOT_CHANGED` | The hold is kept. It cannot be resolved automatically and requires operator disposition with external evidence. |
| A remote workload cannot be attributed safely | `UNCERTAIN` | The hold is kept. Inspect the Kaggle UI, then use operator disposition if justified. |

The Runner never resubmits automatically, never cancels, and never releases a hold based on elapsed time.

## Operator resolution

When reconciliation keeps failing, an operator can record a disposition backed by dated external evidence (`kgr recover RUN_ID --disposition ...`). The exact preconditions are listed in the [CLI reference](cli-reference.md#recover), and the procedure is in [Troubleshooting](troubleshooting.md#operator-only-actions). The resulting `OPERATOR_RESOLVED` phase releases the hold. If Kaggle later shows the version as still active, the hold is restored automatically and the pool is fenced.
