# Troubleshooting

This guide is organized by what you observe. For each problem it gives the meaning, the reason code, safe diagnostic commands, the recommended action, and actions to avoid. Exit codes and every reason code are listed in the [CLI reference](cli-reference.md#reason-codes).

## Safe diagnostic commands

These commands never submit, cancel or change anything on Kaggle:

| Command | Network | Notes |
|---|---|---|
| `kgr slots --cached` | none | Pools, provider backoff, cached GPU quota |
| `kgr list` | none | Recent runs from the ledger |
| `kgr status RUN_ID --cached` | none | One run as last recorded |
| `kgr status RUN_ID` | exact-version reads | Reconciles one run |
| `kgr refresh` | exact-version reads | Reconciles all outstanding runs |
| `kgr recover RUN_ID` | exact-version reads | Reconciles one run, including uncertain-run attribution; never changes accounting by itself |
| `kgr slots --quota` | one quota read | Records a new GPU quota observation |
| `kgr auth check` | token introspection | Confirms the credential |

Add `--json` and read `reason_code`, `errors[]`, `run.phase`, `run.read_error` and `run.code`. When `partial` is true, the result still contains the last good local data.

## Never do these as routine troubleshooting

- **Do not delete, reset or edit** `%LOCALAPPDATA%\KaggleCLI-Runner` or `ledger.sqlite3`. It is the only record of what was sent and which holds are still outstanding.
- **Do not resubmit** after an uncertain outcome (exit 6). The original run may be executing.
- **Do not release holds** with an operator disposition just to free capacity.
- **Do not delete Kaggle kernels** or guess session identifiers to stop work.
- **Do not paste tokens** into commands, `--evidence` text or issue reports.

## Authentication and identity

### Missing credentials: `TOKEN_REQUIRED` (exit 3)

**Meaning.** A command needed Kaggle, but `KAGGLE_API_TOKEN` was missing, empty or contained whitespace in this process's environment.

**Diagnose.** `if ($env:KAGGLE_API_TOKEN) { 'set' } else { 'missing' }`. Do not print the value.

**Action.** Set the variable in the same session (`$env:KAGGLE_API_TOKEN = Read-Host -Prompt 'Kaggle API token'`) and run `kgr auth check`. Remove stray spaces or newlines copied with the token.

**Avoid.** Passing the token as an argument, or storing it in files under version control.

### Authentication failure: `AUTH_FAILED` or `PERMISSION_DENIED` (exit 3)

**Meaning.** Kaggle returned HTTP 401 or 403. The token may be revoked, expired or lack permission.

**Action.** Create a new token for the same Kaggle user, set it and run `kgr auth check`. Run history is unaffected by token replacement.

### Account identity mismatch: `PRINCIPAL_MISMATCH` (exit 3)

**Meaning.** The token is active, but it belongs to a different Kaggle user than the one configured with `kgr configure --owner`, or Kaggle reported it inactive.

**Action.** Use a token for the configured user. Version 1.0.0 supports one account per installation. `configure` with a different `--owner` fails with `ACCOUNT_CONFLICT` (exit 5).

**Avoid.** Deleting the state directory to switch accounts. That discards the record of outstanding runs on the original account.

### Not configured: `NOT_CONFIGURED` (exit 2)

Run `kgr configure --owner USERNAME` once.

## Input problems

### Invalid source or arguments: `INVALID_INPUT` (exit 2)

**Meaning.** The path, suffix, encoding, syntax, notebook structure, attachment reference, timeout or another argument is invalid. Argument errors never echo the offending value.

**Diagnose.** `kgr validate PATH --compute cpu [same options] --json`, and `kgr COMMAND --help`. Remember that `--json` must come after the command name.

**Action.** Fix the input according to [Inputs and artifacts](inputs-and-artifacts.md#source-validation). Nothing was recorded or sent.

### Caller key conflict: `KEY_CONFLICT` (exit 5) or `INVALID_KEY` (exit 2)

**Meaning.** The caller key already belongs to a submission with different inputs, or the key is empty or longer than 200 characters.

**Action.** Use a new key for a new intent. To retrieve the earlier run, use `kgr status --key KEY`.

## Capacity and admission

### Local capacity exhausted: `LOCAL_CAPACITY` (exit 4)

**Meaning.** The CPU or GPU pool has no free hold. Holds are released only when a terminal status is observed, so finished runs may still hold capacity until reconciled.

**Diagnose.** `kgr slots`, which reconciles first, then `kgr list --compute gpu` (or `cpu`).

**Action.** Wait, then run `kgr refresh`. Runs that remain `UNCERTAIN` keep their hold; see [Uncertain submission](#uncertain-submission-exit-6).

**Avoid.** Raising limits above Kaggle's capacity, or releasing holds with a disposition just to submit more.

### Provider capacity rejection: `CAPACITY_CPU` / `CAPACITY_GPU`, then `CAPACITY_GATE` (exit 4)

**Meaning.** Kaggle refused a send with "Maximum batch CPU|GPU session count of N reached". That run is `REJECTED` and its hold is released. The pool's capacity gate is now closed, and new submissions to that pool get `CAPACITY_GATE` until `retry_at`, or until a tracked run in that pool finishes. The other pool is not affected.

**Diagnose.** `kgr slots --cached` and read `gated`, `retry_at`, `reason` and `trial` for the pool.

**Action.** Wait for `retry_at`, then submit again. Exactly one trial submission is admitted before the gate reopens. Workloads that Kaggle counts but the Runner did not submit (browser sessions, other tools) can cause this while local holds look free. See [Resource management](resource-management.md#provider-capacity-feedback).

### Fenced pool: `POOL_PAUSED` or `POOL_BLOCKED` (exit 5)

**Meaning.** An operator fenced the pool, or the Runner fenced it automatically after an operator-resolved run was observed still active. `POOL_BLOCKED` at dispatch also occurs when a pool's gate or generation changed between reservation and dispatch; that run is recorded as `NOT_SENT`.

**Diagnose.** `kgr slots --cached` and read `paused` (the fence timestamp).

**Action.** Investigate the reason for the fence. Resume only after the pool has drained, as described in [Operator-only actions](#operator-only-actions).

### Duplicate intent blocked: `UNRESOLVED_INTENT` or `DISPATCH_IN_PROGRESS` (exit 5)

**Meaning.** Another run with identical inputs (same fingerprint) is `UNCERTAIN` or currently dispatching. A second send could duplicate the work.

**Action.** Reconcile the named run with `kgr recover RUN_ID`. If you deliberately want a second run, change the inputs (for example, the timeout).

### Busy: `BUSY` or `STALE_REVISION` (exit 5)

**Meaning.** Another local process holds the ledger or a lock, or changed the run first.

**Action.** Retry the command. It is safe.

## GPU quota

### GPU quota exhausted: `GPU_QUOTA_EXHAUSTED` (exit 4) or `GPU_QUOTA` (exit 4)

**Meaning.** `GPU_QUOTA_EXHAUSTED` is a local refusal: the latest provider evidence shows no remaining GPU time, and no network call was made. `GPU_QUOTA` means Kaggle itself refused a GPU send for quota. That run is `REJECTED`, and later GPU submissions are refused locally. CPU submissions are not affected.

**Diagnose.** `kgr slots --cached --json` and read `gpu_quota.availability`, `source`, `refresh_at`, `exhausted_by` and `last_read_error`.

**Action.** Wait until the provider-reported `refresh_at`. The next GPU submission after that time performs one recheck automatically, or you can run `kgr slots --quota` yourself. See [When a GPU submission rechecks quota](resource-management.md#when-a-gpu-submission-rechecks-quota).

**Avoid.** Expecting the Runner to reopen GPU submission on a schedule. Replenishment is recognized only from a new provider observation.

### Unknown or stale quota

**Meaning.** `availability: unknown` means quota was never observed or Kaggle omitted total or used time. `freshness: stale` means the observation is older than 300 seconds. Neither blocks GPU submission; Kaggle remains authoritative when the workload is saved.

**Action.** `kgr slots --quota` records a current observation when you want one.

### Failed quota refresh: `MALFORMED_QUOTA`, `REMOTE_SERVICE`, `REFRESH_DEADLINE` (exit 7)

**Meaning.** The quota read failed. The failure is recorded as `last_read_error`, and availability is unchanged.

**Action.** Retry `kgr slots --quota` later. After a failed automatic recheck, GPU submissions wait at least 300 seconds before rechecking again.

### Outdated quota observation: `OUTDATED_QUOTA` (exit 7)

**Meaning.** Kaggle returned a `quotaRefreshTime` earlier than one already recorded, which means the reply describes an older quota window. It was recorded as a failed read and not applied.

**Action.** Retry later. If it persists, keep the JSON result as evidence. It indicates inconsistent provider data, not a local defect.

### Concurrent quota read failed

`slots --quota` may return the failure code of a concurrent read made by another process. That is reported as `Concurrent quota read failed; observation retained.` Retry later.

## Provider rate limiting: `RATE_LIMIT` (exit 7)

**Meaning.** Kaggle returned HTTP 429. The Runner recorded an account-wide provider backoff, so every Kaggle request from this installation is refused locally until `not_before`. If the 429 came from a send, that run is `REJECTED` (`RATE_LIMIT`) and its hold is released.

**Diagnose.** `kgr slots --cached` shows `provider_throttle.not_before` and `active`.

**Action.** Wait until `not_before` and then retry. The backoff expires on its own. Reduce how often you poll with `status`, `refresh` or `report`.

**Avoid.** Loops that call the Runner repeatedly during the backoff. Later 429 responses can only extend it.

## Submission and execution state

### Uncertain submission (exit 6)

**Meaning.** The send may or may not have been accepted: a lost or malformed response, a transport failure, or a 5xx after sending. Codes include `UNCERTAIN_RECEIPT`, `LOST_RECEIPT`, `REMOTE_SERVICE` and `UNATTRIBUTED_RECEIPT`. The run is `UNCERTAIN` and keeps its hold.

**Diagnose and act.**

```powershell
kgr recover RUN_ID --json
```

If Kaggle holds exactly version 1 of the run's unique kernel with identical source and settings, the run becomes `TRACKED`. Otherwise it stays `UNCERTAIN` with `read_error = EXACT_VERSION_UNRESOLVED`. Kaggle may publish the kernel with a delay, so repeat after a few minutes. Also check `https://www.kaggle.com/code/OWNER/run-<hex>` in a browser, using the run's `expected_slug`.

**Avoid.** Resubmitting with the same inputs, which is blocked anyway with `UNRESOLVED_INTENT`, or resubmitting with altered inputs to bypass that protection.

### Queued workloads

**Meaning.** `raw_status: QUEUED` means Kaggle accepted the version but has not started it. The hold is kept. Kaggle has kept accepted GPU versions queued for more than an hour.

**Action.** Wait and run `kgr status RUN_ID` periodically. `--timeout-seconds` does not limit queue time, and the Runner cannot cancel. If you cancel the session in the Kaggle UI, the hold is released only after a terminal status is observed or after an operator disposition.

### Interrupted local process

A run left `RESERVED` by a crashed process becomes `NOT_SENT` (`INTERRUPTED_BEFORE_DISPATCH`) at the next reconciliation, and its hold is released. A run left `DISPATCHING` becomes `UNCERTAIN` (`INTERRUPTED_DISPATCH`) and follows the uncertain procedure above. Run `kgr refresh`.

### Missing kernel version: `NO_VERSION` (exit 6)

**Meaning.** `logs` or `output` was requested for a run without an attributed version, such as an uncertain, rejected or not-sent run.

**Action.** Check `kgr status RUN_ID --cached`. For `UNCERTAIN` runs, use `kgr recover RUN_ID` first.

### Contract mismatch: `CONTRACT_MISMATCH` (exit 9)

**Meaning.** Kaggle accepted the workload but reported invalid dataset, model or other sources. The run is `TRACKED` with `mismatch: true` and is tracked to completion.

**Action.** Inspect the attachment references; the workload may be running without the attachment. Fix the references for the next submission.

### Status reads fail

**Meaning.** `status` or `refresh` exits 7 with `errors[]` entries such as `REMOTE_SERVICE`, `MALFORMED_STATUS` or `REFRESH_DEADLINE`. The run keeps its phase and hold, gains a `read_error`, and its `observation_freshness` becomes `stale_after_read_error`.

**Action.** Retry later. A single pass is limited to 30 seconds, and runs that were not reached are listed with `skipped: true`.

## Logs and artifacts

### Unavailable logs: `LOG_ABSENT` (exit 7)

**Meaning.** Kaggle's response for the exact version contained no log field. This is different from an empty log, which succeeds with `empty: true`.

**Action.** If the run is still active, wait for a terminal status and retry. Absence does not show whether the run succeeded.

### Artifact retrieval failures

| Code | Meaning | Action |
|---|---|---|
| `FRESH_DESTINATION_REQUIRED` | The destination already exists | Choose a new `--out` path |
| `UNSAFE_PATH` | UNC, relative-drive or `..` destination, a link in the path, or an unsafe remote filename | Use a plain local path. If a remote name is unsafe, the outputs cannot be retrieved safely with the Runner. |
| `OUTPUT_COLLISION` | Remote names collide on a case-insensitive file system | As above |
| `UNSAFE_DOWNLOAD_URL` | Kaggle supplied a download URL outside the allowed HTTPS hosts | Retry later. Keep the result as evidence. |
| `DOWNLOAD_FAILED`, `PARTIAL_DOWNLOAD` | Transfer failed or was truncated | Retry into a new destination |
| `OUTPUT_LIST_ABSENT`, `MALFORMED_OUTPUT`, `MALFORMED_PAGINATION` | Unexpected listing from Kaggle | Retry later |
| `ARTIFACT_IDENTITY_MISMATCH` | The run's identity changed during retrieval | Retry |

A failed retrieval publishes nothing at the destination. A temporary staging directory is removed automatically.

## Local state

### Corrupted local state: `STORAGE_INTEGRITY` (exit 10)

**Meaning.** The ledger, installation marker or a run payload is missing, unreadable, inconsistent, or reached through a symbolic link or junction. The Runner stops rather than guessing.

**Action.** Stop all `kgr` processes. Copy the entire state directory before doing anything else. Then follow [Backup, restore and orphan inspection](maintainer-checklist.md#backup-restore-and-orphan-inspection).

**Avoid.** Deleting the ledger or marker, or starting a new installation while runs may still be outstanding.

### State root problem: `STORAGE_ROOT` (exit 10)

`LOCALAPPDATA` is missing or not absolute in this process's environment. Run from a normal Windows user session.

### Missing or changed snapshots: `SNAPSHOT_CHANGED`, `INVALID_SNAPSHOT`, `INVALID_MANIFEST` (exit 10)

**Meaning.** A run's stored source or `kernel-metadata.json` is missing or no longer matches its recorded SHA-256 and fingerprint.

- **Before sending:** the run is recorded as `NOT_SENT` and its hold is released. Nothing was sent.
- **During recovery:** the run keeps its hold with `read_error = SNAPSHOT_CHANGED`. It cannot be attributed automatically.

**Action.** Restore the snapshot from a consistent backup, if one exists. Otherwise use an operator disposition backed by evidence from the Kaggle UI.

## Windows installation

### Obsolete or conflicting `kgr` launcher

**Meaning.** `kgr` runs an older or unrelated program, or behaves differently from `python -m kaggle_runner`. Earlier development builds and unrelated packages may also install a `kgr.exe` or a `kaggle_runner` module.

**Diagnose.**

```powershell
Get-Command kgr -All
python -m pip show kaggle-cli-runner
python -m pip list | Select-String -Pattern 'kaggle'
python -c "import kaggle_runner, sys; print(kaggle_runner.__file__, sys.executable)"
```

**Action.** Exactly one `kgr.exe` should appear, in the `Scripts` folder of the environment where `kaggle-cli-runner` 1.0.0 is installed. Uninstall the conflicting distribution from its own environment, or reorder `PATH`. Use `python -m kaggle_runner` from the intended environment as a reliable fallback.

**Avoid.** Deleting `.exe` files by hand inside environments that you did not create.

### Other installation issues

- **Python version:** 3.11 or later is required (`requires-python >= 3.11`).
- **Dependency pins:** the Runner requires `kagglesdk==0.1.38`. Installing it into an environment that needs a different `kagglesdk` version creates a conflict, so use a dedicated environment.
- **Non-Windows systems:** the ledger uses Windows file locking (`msvcrt`). Other operating systems are not supported.

## Operator-only actions

These actions change hold accounting based on **your** evidence rather than Kaggle's. They require explicit operator decisions, and each one is recorded permanently in the event history.

| Action | Command | Use only when |
|---|---|---|
| Fence a pool | `kgr recover --pause gpu --reason TEXT` | You need to stop new admissions while you investigate |
| Resume a pool | `kgr recover --resume gpu --fenced-at TIME --evidence-at TIME --evidence TEXT` | The pool has zero holds and you have dated evidence after the fence |
| Resolve a stranded run | `kgr recover RUN_ID --disposition ended-in-ui\|not-submitted\|pool-drained --evidence-at TIME --evidence TEXT --reason TEXT` | Reconciliation fails in that same invocation, and you have dated external evidence |

Disposition meanings:

- `ended-in-ui`: the Kaggle UI shows the exact kernel version ended.
- `not-submitted`: you have evidence that Kaggle never created the kernel. This is refused for runs whose acceptance was recorded.
- `pool-drained`: the fenced pool has no other active sends or healthy tracked runs.

A disposition is refused (`RECOVERY_CONFLICT`) unless the same invocation's reconciliation failed. If a resolved run is later observed still active, it returns to `TRACKED` and the pool is fenced automatically. The full preconditions are in the [CLI reference](cli-reference.md#recover).

> [!WARNING]
> An incorrect disposition can cause over-admission against Kaggle's real capacity, or hide a running workload. Never use elapsed time, an empty listing or a not-found response as evidence.
