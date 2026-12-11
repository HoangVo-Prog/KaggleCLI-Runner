# Troubleshooting

Quick diagnosis by symptom and reason code. For full command syntax, see [CLI Reference](cli-reference.md).

## Safe first diagnostics

Run these read-only checks first (no submissions or state changes):

```bash
kgr slots --cached --json
kgr report --cached --limit 10 --json
kgr status <run-id> --cached --json
```

> [!CAUTION]
> Never manually delete `ledger.sqlite3`, `installation.id`, or `runs/` directories to "clear" stuck runs, and never resubmit an `UNCERTAIN` run before running `kgr recover`.

## Authentication & identity

| Code / Symptom | Exit | Cause & Fix |
|---|---|---|
| `TOKEN_REQUIRED` | `3` | `KAGGLE_API_TOKEN` is unset or contains whitespace. Export/set it in the current shell and run `kgr auth check`. |
| `AUTH_FAILED` / `PERMISSION_DENIED` | `3` | Token is expired, revoked, or lacks access. Generate a fresh Kaggle API token and update `KAGGLE_API_TOKEN`. |
| `PRINCIPAL_MISMATCH` | `3` | Token belongs to a different Kaggle user than `kgr configure --owner`. Use the configured user's token. |
| `NOT_CONFIGURED` | `2` | No account registered in the local ledger yet. Run `kgr configure --owner <username>`. |

## Inputs & caller keys

| Code / Symptom | Exit | Cause & Fix |
|---|---|---|
| `INVALID_INPUT` | `2` | Invalid syntax/notebook, bad `--dataset`/`--model` ref, negative limit, or `--json` placed before the subcommand. Run `kgr validate ...` to isolate input issues. |
| `INVALID_KEY` | `2` | `--key` is empty/whitespace or longer than 200 characters. |
| `KEY_CONFLICT` | `5` | `--key` was already used with a different source file, settings, or timeout. Pick a new `--key`. |

## Capacity, quota, and rate limits

| Code / Symptom | Exit | Cause & Fix |
|---|---|---|
| `LOCAL_CAPACITY` | `4` | Local CPU (`5`) or GPU (`2`) pool is full. Run `kgr refresh` so finished runs release holds, or check `kgr slots --cached`. |
| `CAPACITY_CPU` / `CAPACITY_GPU` / `CAPACITY_GATE` | `4` | Kaggle refused a send for batch session count; the pool is gated for at least 60 s (`retry_at`). Wait until `retry_at` and send one trial run. |
| `GPU_QUOTA_EXHAUSTED` / `GPU_QUOTA` | `4` | Kaggle GPU quota is exhausted (`remaining_seconds <= 0` or `SaveKernel` refused). CPU submissions still work. Check `refresh_at` via `kgr slots --cached`; after `refresh_at` passes, run `kgr slots --quota` (or submit GPU once). |
| `OUTDATED_QUOTA` | `7` | Provider returned an earlier `quotaRefreshTime` than already recorded; ignored to preserve newer exhaustion evidence. |
| `RATE_LIMIT` | `7` | Kaggle returned HTTP 429. Wait until `provider_throttle.not_before` shown by `kgr slots --cached`. |
| `POOL_PAUSED` / `POOL_BLOCKED` | `5` | Pool was fenced via `kgr recover --pause`. Drain holds and run `kgr recover --resume`. |
| `UNRESOLVED_INTENT` / `DISPATCH_IN_PROGRESS` | `5` | An identical workload is currently `DISPATCHING` or `UNCERTAIN`. Reconcile that `run_id` with `kgr recover <run-id>` instead of resending. |
| `BUSY` / `STALE_REVISION` | `5` | Another `kgr` process holds a lock or updated the run concurrently. Re-run `kgr status <run-id>`. |

## Uncertain runs, status reads, and artifacts

| Code / Symptom | Exit | Cause & Fix |
|---|---|---|
| `UNCERTAIN_RECEIPT`, `LOST_RECEIPT`, `REMOTE_SERVICE` on submit | `6` | Network or process failed during `SaveKernel`. **Do not resubmit.** Run `kgr recover <run-id>` to check `GetKernel` v1 attribution. |
| `EXACT_VERSION_UNRESOLVED` / `NO_VERSION` | `6`/`7` | Version `v1` could not be attributed yet. Retry `kgr recover <run-id>` later; only use `--disposition` if you have dated Kaggle UI evidence. |
| `CONTRACT_MISMATCH` | `9` | Kaggle accepted the run but flagged invalid datasets, models, or tags. Inspect the run on Kaggle; it still holds a slot until terminal. |
| `LOG_ABSENT` | `7` | Kaggle returned no log field yet (run may still be `QUEUED` or initializing). Wait and retry `kgr logs <run-id>`. |
| `FRESH_DESTINATION_REQUIRED` | `7` | `--out` path (or default `output/` dir) already exists. Supply a new non-existent path to `--out`. |
| `UNSAFE_PATH` / `UNSAFE_DOWNLOAD_URL` | `7` | Destination contains symlinks, `..`, reserved characters/names, or download URL is outside allowed GCS/Kaggle domains. |

## Storage & platform-specific issues

### Storage root & integrity (`STORAGE_ROOT`, `STORAGE_INTEGRITY`, exit `10`)

- **Windows:** Ensure `LOCALAPPDATA` points to an existing absolute path without junctions/symlinks.
- **Linux:** Ensure `XDG_DATA_HOME` (if set) or `HOME` is an absolute path on a local filesystem supporting `fcntl.flock()` and `os.link()`. Do not use symlinks inside the state path or `--out` path.
- **`SNAPSHOT_CHANGED` / `INVALID_SNAPSHOT`:** Staged files under `runs/.../package/` were modified or corrupted on disk.

### Windows launchers

If `Get-Command kgr -All` shows more than one `kgr.exe` (for example from a previous installation in another Python environment), check `kgr --help` and remove the stale `Scripts\kgr.exe` or activate the intended environment:

```powershell
Get-Command kgr -All
python -m kaggle_runner --help
```

### Operator-only pool recovery

Use `kgr recover <run-id> --disposition ...` **only** when `kgr refresh` / `kgr recover <run-id>` repeatedly fails to reach Kaggle and you have verified the exact `ref` and `v1` status in the Kaggle UI:

```bash
kgr recover <run-id> --disposition ended-in-ui \
  --evidence-at 2026-12-11T10:00:00Z \
  --evidence "Kaggle UI shows user/run-... v1 Complete" \
  --reason "Repeated status read timeouts"
```
