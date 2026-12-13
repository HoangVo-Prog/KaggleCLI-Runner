# `kgr` Exit Codes & Agent Remediation Rules

Always parse JSON envelopes cleanly and obey `next_action` when present.

| Exit | Typical Reason Codes | Retry Safe? | Agent Remediation |
|---|---|---|---|
| `0` | `OK` | N/A | Inspect `run.status`. If `FINISHED` + `ERROR`, check `log_tail` / `kgr logs <run_id> --json`, fix script/notebook, and submit with a **new** `--key`. |
| `1` | `INTERNAL_ERROR` | Stop | Ledger preserved. Run `kgr doctor --json` and report bug + envelope to user. |
| `2` | `INVALID_INPUT`, `INVALID_KEY`, `RUN_NOT_FOUND`, `KEY_CONFLICT` | Fix args | Run `kgr schema <cmd> --json` to check flags/types. Choose a fresh `--key` if inputs changed. |
| `3` | `TOKEN_REQUIRED`, `AUTH_FAILED`, `PRINCIPAL_MISMATCH`, `OWNER_MISMATCH` | **No** | Do not loop retries. Run `kgr doctor --env-file .env --remote --json` and notify user to refresh/rotate token. |
| `4` | `LOCAL_CAPACITY`, `CAPACITY_CPU`, `CAPACITY_GPU`, `CAPACITY_GATE`, `GPU_QUOTA_EXHAUSTED`, `MEMBER_QUOTA_EXCEEDED` | Wait | Run `kgr slots --quota --json`. Use another `--compute` pool, cancel stale queued runs, or wait for `earliest_gpu_refresh_at`. |
| `5` | `BUSY`, `POOL_PAUSED`, `CANNOT_CANCEL`, `WATCH_TIMEOUT` | Conditional | `BUSY`: retry briefly. `WATCH_TIMEOUT`: resume `kgr watch <run_id> --json` or `kgr cancel <run_id> --json`. `POOL_PAUSED`: ask operator to `recover --resume`. |
| `6` | `UNCERTAIN_RECEIPT`, `LOST_RECEIPT`, `UNATTRIBUTED_RECEIPT`, `UNRESOLVED_INTENT`, `NO_VERSION` | **NEVER** | **NEVER resubmit or fail over.** Run `kgr recover <run_id> --json`. If `GetKernel` fails permanently, ask operator for `recover --disposition`. |
| `7` | `RATE_LIMIT`, `READ_FAILED`, `CANCEL_FAILED`, `DOWNLOAD_FAILED` | After delay | Check `provider_throttle.not_before` in `kgr slots --cached --json`; wait until past `not_before` before retrying reads/downloads. |
| `9` | `CONTRACT_MISMATCH` | **NEVER** | Provider metadata did not match requested settings. Inspect remote URL/metadata and notify user. |
| `9` | `SECRET_DATASET_NOT_PRIVATE`, `API_DATASET_EXPOSED`, `VISIBILITY_MISMATCH` | **NEVER** | API keys may be public. STOP and tell the user to revoke and rotate those keys, then `kgr api remove <ref> --json`. |
| `10` | `STORAGE_ROOT`, `STORAGE_INTEGRITY`, `SNAPSHOT_CHANGED` | **No** | Run `kgr doctor --json`. Stop immediately and alert user to filesystem/SQLite condition. |
