# KaggleCLI-Runner (`kgr`)

**KaggleCLI-Runner** is a standalone, cross-platform (**Windows & Linux**) CLI for submitting Python scripts (`.py`) and Jupyter notebooks (`.ipynb`) to Kaggle and tracking each run to its exact remote kernel version.

Built directly on `kagglesdk==0.1.38` with a durable local SQLite ledger, it handles concurrent submissions, CPU/GPU admission pools, GPU quota checks, rate-limit backoff, conservative recovery, and exact-version log/output downloads.

> [!WARNING]
> **Every submission is public and internet-enabled.** `kgr` always requests `is_private = false` and `enable_internet = true`. Never submit secrets, private data, or code you cannot publish.

## Quick start (4 steps)

**1. Install** (Python 3.11+ on Windows or Linux)

```bash
git clone https://github.com/HoangVo-Prog/KaggleCLI-Runner.git
cd KaggleCLI-Runner
python -m pip install .
```

**2. Configure & authenticate** (reads only `KAGGLE_API_TOKEN`, never `kaggle.json` or `.env`)

```bash
# Configure once
kgr configure --owner your-kaggle-username

# Linux / macOS bash
read -rsp "Kaggle API token: " KAGGLE_API_TOKEN; echo; export KAGGLE_API_TOKEN

# Windows PowerShell (use instead of the line above)
# $env:KAGGLE_API_TOKEN = Read-Host -Prompt 'Kaggle API token' -MaskInput

kgr auth check
```

**3. Submit a script or notebook**

```bash
kgr submit train.py --compute cpu --key exp-001 --timeout-seconds 600 --json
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
- **Independent resource pools:** Default **5 CPU** and **2 GPU (`NvidiaTeslaT4`)** transactional holds across concurrent shells/processes.
- **GPU quota & rate-limit guards:** Tracks Kaggle GPU quota observations (`kgr slots --quota`) and persists HTTP 429 `Retry-After` backoffs.
- **Replay & crash safety:** `--key` prevents accidental duplicate sends; uncertain receipts (`UNCERTAIN`, exit `6`) are never auto-resubmitted and recover via `kgr recover`.
- **Exact-version artifacts:** Downloads logs and output files strictly for the attributed kernel version (`v1`), with SHA-256 and size manifests.

## Commands at a glance

Every command accepts `--json` **after** the command name (`python -m kaggle_runner` is equivalent to `kgr`).

| Command | Purpose |
|---|---|
| `configure` | Register the account (`--owner`) or adjust `--cpu-limit` / `--gpu-limit` |
| `auth check` | Verify `KAGGLE_API_TOKEN` is active and belongs to the configured owner |
| `validate` | Offline-validate `.py` / `.ipynb`, attachments, and timeout (never executes code) |
| `submit` | Admit and submit one public, internet-enabled CPU or GPU workload |
| `slots` | Show CPU/GPU holds, backoff, and GPU quota (`--cached` offline; `--quota` live read) |
| `list` | List recent runs from the local ledger only (always offline) |
| `report` | Reconcile outstanding runs and summarize history & pools (`--cached` offline) |
| `status` | Reconcile and inspect one run by `RUN_ID` or `--key` (`--cached` offline) |
| `refresh` | Reconcile one run or all outstanding runs against Kaggle |
| `logs` | Retrieve exact-version execution logs (`--out` saves to a new file) |
| `output` | Download exact-version output files into a new directory |
| `download` | Download logs (`logs/`) and output files (`outputs/`) separately for one or more runs |
| `recover` | Reconcile an uncertain run, record an operator disposition, or fence/resume a pool |

## Documentation

- **Guides:** [Linux Guide](docs/guide-linux.md) · [Windows Guide](docs/guide-windows.md)
- **Reference:** [CLI Reference](docs/cli-reference.md) · [Concepts & Lifecycle](docs/concepts.md) · [Troubleshooting](docs/troubleshooting.md)
- **Engineering:** [Architecture](docs/architecture.md) · [Kaggle Behavior & Validation](docs/kaggle-behavior.md) · [Maintainers](docs/maintainers.md) · [Changelog](CHANGELOG.md)

## Limitations (v1.1.0)

- Single Kaggle account per installation; foreground CLI commands only (no daemon/scheduler).
- Public + internet-enabled workloads only; no remote cancellation or automatic resubmission.
- Tested on native Windows 11 and Linux (Ubuntu 22.04 / WSL2); macOS is not officially verified.
- Local holds track only submissions sent through this installation, not Kaggle browser sessions.

## License

MIT — see [LICENSE](LICENSE).
