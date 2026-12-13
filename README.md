# KaggleCLI-Runner (`kgr`)

**KaggleCLI-Runner** is a standalone, cross-platform (**Windows & Linux**) CLI for submitting Python scripts (`.py`) and Jupyter notebooks (`.ipynb`) to Kaggle and tracking each run to its exact remote kernel version.

Built directly on `kagglesdk==0.1.38` with a durable local SQLite ledger (`v3`), it supports multi-account pooling, dynamic free-slot routing with safe failover, CPU/GPU admission pools, GPU quota checks, rate-limit backoff, conservative recovery, and separated exact-version log/output downloads.

> [!WARNING]
> **Every submission is public and internet-enabled.** `kgr` always requests `is_private = false` and `enable_internet = true`. Never submit secrets, private data, or code you cannot publish.
> The single exception is `kgr submit --api <key-files|dataset-url>`: the kernel is private and reads API keys from a private Kaggle dataset that `kgr` creates or verifies (see `kgr api` in [docs/cli-reference.md](docs/cli-reference.md)).

## Quick start (4 steps)

**1. Install** (Python 3.11+ on Windows or Linux)

```bash
git clone https://github.com/HoangVo-Prog/KaggleCLI-Runner.git
cd KaggleCLI-Runner
python -m pip install .
```

**2. Configure & authenticate** (reads credentials via `credential_ref`, e.g. `env:KAGGLE_API_TOKEN`)

```bash
# Single-account quick setup (or register multiple accounts with `kgr account add`)
kgr configure --owner your-kaggle-username

# Linux / macOS bash
read -rsp "Kaggle API token: " KAGGLE_API_TOKEN; echo; export KAGGLE_API_TOKEN

# Windows PowerShell (use instead of the line above)
# $env:KAGGLE_API_TOKEN = Read-Host -Prompt 'Kaggle API token' -MaskInput

kgr auth check
```

To pool multiple team accounts from `.env` (or manual `account add`) with automatic free-slot routing:

```bash
kgr account sync --env-file .env --tag team
kgr --env-file .env slots --cached
```

**3. Submit a script or notebook**

```bash
kgr --env-file .env submit train.py --compute cpu --key exp-001 --timeout-seconds 600 --json
# Or auto-watch and auto-cancel/resubmit on the same slot if queued > 5 min (300s):
kgr --env-file .env submit train.py --compute cpu --key exp-001 --watch --queue-timeout 300 --json
```

**4. Track status & download exact-version artifacts**

```bash
kgr status --key exp-001                        # reconcile and show status
kgr logs <run-id> --out ./run.log               # save exact-version log
kgr output <run-id> --out ./output              # download exact-version outputs
kgr download --all --out ./artifacts            # batch-download logs/ and outputs/ separately
```

For full walkthroughs (GPU notebooks, datasets, models, virtualenvs, WSL2), see [Linux Guide](docs/guide-linux.md) or [Windows Guide](docs/guide-windows.md).

## Key capabilities

- **Windows & Linux native:** Uses `msvcrt` + `%LOCALAPPDATA%\KaggleCLI-Runner` on Windows, and `fcntl.flock` + `$XDG_DATA_HOME/kaggle-cli-runner` (`~/.local/share/kaggle-cli-runner`) on Linux.
- **Multi-account pooling & dynamic routing:** Register multiple accounts (`kgr account add`) with `env:`, `file:`, or `keyring:` credential references; `kgr submit` automatically picks an account with free CPU/GPU slots, fails over safely on definite `CAPACITY_*`/`GPU_QUOTA`/`RATE_LIMIT` rejections, and records full routing metadata.
- **Independent resource pools:** Default **5 CPU** and **2 GPU (`NvidiaTeslaT4`)** transactional holds per account, plus optional team member fair-share quotas (`kgr quota`).
- **GPU quota & rate-limit guards:** Tracks per-account Kaggle GPU quota (`kgr slots --quota`) and persists HTTP 429 `Retry-After` backoffs.
- **Fleet management & artifacts:** Auto-routed `status`, `refresh`, `recover`, `stats` (`--csv`/`--markdown`), `audit`, and batch `download` separating `logs/` and `outputs/`.

## Commands at a glance

Every command accepts `--json` **after** the command name (`python -m kaggle_runner` is equivalent to `kgr`).

| Command | Purpose |
|---|---|
| `configure` | Register the primary account (`--owner`) or adjust `--cpu-limit` / `--gpu-limit` |
| `account` | Manage multi-account pool (`add`, `sync`, `list`, `show`, `check`, `update`, `rotate`, `drain`, `remove`) |
| `quota` | Manage per-member fair-share hold/GPU limits (`set`, `list`, `remove`) |
| `auth check` | Verify token is active and belongs to the configured owner (`--account` optional) |
| `validate` | Offline-validate `.py` / `.ipynb`, attachments, and timeout (never executes code) |
| `submit` | Dynamically pick an eligible free-slot account (or `--account`) and submit (`--watch` optional) |
| `cancel` | Cancel an active tracked run on Kaggle (`DeleteKernel`) and free its slot (`--resubmit` optional) |
| `watch` | Poll runs until terminal, auto-cancelling `QUEUED` runs past limit (`300s`) and resubmitting on same slot |
| `slots` | Show fleet headroom + per-account CPU/GPU holds, backoff, and GPU quota |
| `list` | Filter and list runs across the fleet from the local ledger only (always offline) |
| `report` | Reconcile fleet and summarize runs / grouped analytics (`--csv` / `--markdown`) |
| `stats` | Summarize aggregated fleet/user/account run & failover analytics |
| `status` | Auto-route and inspect one run by `RUN_ID` or `--key` (`--cached` offline) |
| `refresh` | Reconcile one run or all active accounts (`--max-queue-seconds` optional) |
| `logs` | Auto-route and retrieve exact-version execution logs (`--out` saves to a new file) |
| `output` | Auto-route and download exact-version output files into a new directory |
| `download` | Batch-download `logs/` and `outputs/` separately across one or many accounts |
| `recover` | Auto-routed run reconciliation/disposition, or per-account / fleet `--pause`/`--resume` |
| `audit` | Query fleet routing, failover, queue retry, cancel, quota, throttle, and recovery events |
| `info` | Offline self-discovery of paths, aliases, cached slots, contracts, and exit codes (for agents) |
| `doctor` | Non-destructive check of Python/SDK, SQLite integrity, credentials, stuck runs, and locks |
| `schema` | Emit machine-readable CLI argument and JSON envelope schema |
| `ledger gc` | Safely prune stale `dispatch-*.lock` files for terminal runs (`--dry-run` supported) |

*(All commands also accept opt-in `--env-file PATH` to load `.env` variables for that invocation only.)*

## Documentation

- **Guides:** [Linux Guide](docs/guide-linux.md) · [Windows Guide](docs/guide-windows.md)
- **Reference:** [CLI Reference](docs/cli-reference.md) · [Concepts & Lifecycle](docs/concepts.md) · [Troubleshooting](docs/troubleshooting.md)
- **Engineering & Agents:** [Architecture](docs/architecture.md) · [Kaggle Behavior & Validation](docs/kaggle-behavior.md) · [Agent Contract (`AGENTS.md`)](AGENTS.md) · [Portable Skill](skills/kaggle-cli-runner/SKILL.md) · [Changelog](CHANGELOG.md)

## Limitations (v2.2.0)

- Local SQLite pool is scoped to one host (distributed multi-laptop teams require a shared coordinator host/CI runner). Foreground CLI commands only.
- Public + internet-enabled workloads only; cancelling (`kgr cancel`) uses `DeleteKernel` on `kgr`'s per-run slug so it removes remote kernel artifacts while freeing the concurrency slot (never auto-resubmits on `UNCERTAIN`).
- Tested on native Windows 11 and Linux (Ubuntu 22.04 / WSL2); macOS is not officially verified.
- Local holds track only submissions sent through this ledger, not Kaggle browser sessions.

## License

MIT — see [LICENSE](LICENSE).
