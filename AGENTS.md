# AGENTS.md — Agent Contract for `KaggleCLI-Runner` (`kgr`)

`kgr` (`kaggle-cli-runner`) is a cross-platform multi-account CLI for submitting `.py` scripts and `.ipynb` notebooks to Kaggle, monitoring active runs, enforcing 5-minute queue timeouts, cancelling/resubmitting runs, and downloading exact-version artifacts (`logs/` + `outputs/`).

## 1. Self-Discovery & Paths

Run `kgr info --json` (or `kgr [--env-file .env] info --json`) first for live machine paths, configured account aliases, fleet headroom, exit codes, and contracts.

- **Windows state root:** `%LOCALAPPDATA%\KaggleCLI-Runner\` (`ledger.sqlite3`, `locks/`, `runs/<account_id>/<run_id>/`)
- **Linux state root:** `$XDG_DATA_HOME/kaggle-cli-runner/` or `~/.local/share/kaggle-cli-runner/`
- **Module entry:** `kgr ...` or `python -m kaggle_runner ...`

## 2. Five Golden Rules

1. **Always pass `--json`:** Parse structured JSON envelopes and follow `next_action` hints when present.
2. **Always pass `--key <unique-id>` and `--timeout-seconds <N>` on `submit`:** Guarantees idempotent replay across restarts and prevents runaway remote kernels.
3. **Public + internet-enabled by default:** Every `kgr submit` forces `is_private = false` and `enable_internet = true`. The **only** exception is `kgr submit --api <key-files|dataset-url>`, which runs a private kernel with keys read from a private dataset. Inspect files before validating/submitting; never put secrets, `.env` files, or private data in submitted source.
4. **Zero secret exposure:** Use opt-in `--env-file .env` or `env:VAR` / `file:ABS_PATH` / `keyring:`. Never read, print, log, or echo any `KAGGLE_API_TOKEN*` value.
5. **Never edit ledger files directly:** Never touch `ledger.sqlite3`, `locks/`, or `runs/` by hand.

## 3. Exit-Code Decision Matrix

| Exit | Reason family | Agent action |
|---|---|---|
| `0` | Success (`TRACKED` or `FINISHED`) | If `run.status == "ERROR"`, inspect `log_tail` / `kgr logs` and fix inputs before resubmitting with a new `--key`. |
| `2` | `INVALID_INPUT`, `RUN_NOT_FOUND` | Fix arguments or inspect `kgr schema <cmd> --json`. |
| `3` | Auth / credential / owner mismatch | **Do NOT retry.** Run `kgr doctor --env-file .env --json` and fix token/account config. |
| `4` | `LOCAL_CAPACITY`, `CAPACITY_*`, `GPU_QUOTA*` | **Do NOT retry blindly.** Inspect `kgr slots --quota --json`; wait or switch `--compute cpu`. |
| `5` | `BUSY`, `KEY_CONFLICT`, `POOL_PAUSED`, `WATCH_TIMEOUT` | Inspect `kgr status --key ... --json` or wait; if `--key` conflicts, use a new key. |
| `6` | `UNCERTAIN`, `NO_VERSION`, `UNRESOLVED_INTENT` | **STOP. NEVER RESUBMIT.** Run `kgr recover <run_id> --json` (never auto-failover on `UNCERTAIN`). |
| `7` | `RATE_LIMIT`, remote read/delete/download failure | Respect `provider_throttle.not_before` before polling again; inspect `kgr slots --cached --json`. |
| `9` | `CONTRACT_MISMATCH` | **Do NOT resubmit.** Inspect `GetKernel` / run payload and notify user. |
| `10` | `STORAGE_ROOT`, `STORAGE_INTEGRITY` | **STOP.** Run `kgr doctor --json` and report to user. |

## 4. Canonical Playbooks

**A. Check environment & sync accounts from `.env`:**
```bash
kgr --env-file .env doctor --json
kgr account sync --env-file .env --tag team --json
```

**B. Single-command run → 5m queue protection → download → summary:**
```bash
kgr --env-file .env validate train.ipynb --compute gpu --timeout-seconds 1800 --json
kgr --env-file .env submit train.ipynb --compute gpu --key exp-01 --timeout-seconds 1800 --watch --queue-timeout 300 --download-out ./artifacts/exp-01 --layout by-account --manifest --tail-log 80 --json
```
*(Read `<download-out>/manifest.json` and only small result JSONs in `outputs/<run_id>/`; use `log_tail` instead of loading full multi-MB logs into context.)*

**C. Non-blocking submit + periodic refresh (for long runs or sweeps):**
```bash
kgr --env-file .env submit job.py --compute cpu --key sweep-01 --timeout-seconds 1800 --json
kgr --env-file .env refresh --max-queue-seconds 300 --resubmit-on-queue-timeout --json
kgr --env-file .env download --key sweep-01 --layout by-account --manifest --out ./artifacts/sweep --json
```

**D. Cancel stuck run & optionally resubmit on same slot:**
```bash
kgr --env-file .env cancel --key exp-01 --resubmit --reason "stuck in queue" --json
```

**E. Keep API keys in a private dataset (never in submitted source):**
```bash
kgr --env-file .env api add ./api-keys --compute cpu --json                       # create/reuse on an account with a free slot
kgr --env-file .env api add https://www.kaggle.com/datasets/<owner>/<slug> --json  # register an existing private dataset
kgr --env-file .env api check --json
kgr --env-file .env submit job.py --compute cpu --api ./api-keys --key <unique-key> --timeout-seconds 3600 --json  # private run, keys at /kaggle/input/<slug>/
```
*(Exit `9` `SECRET_DATASET_NOT_PRIVATE` / `API_DATASET_EXPOSED` / `VISIBILITY_MISMATCH`: STOP, tell the user to revoke and rotate those keys. Never put Kaggle tokens or the `.env` in API files. A registered key dataset can only be attached via `--api`, never `--dataset`.)*

## 5. Development & Verification

- Full offline test suite (Windows & Linux, zero network): `python tools/offline_tests.py`
- Distribution wheel verification: `python tools/verify_wheel.py`
- Reference docs: [README](README.md) · [CLI Reference](docs/cli-reference.md) · [Architecture](docs/architecture.md) · [Skill Pack](skills/kaggle-cli-runner/SKILL.md)
