# Linux Guide

This guide covers installing, configuring, and running `kgr` (`KaggleCLI-Runner`) on Linux (including Ubuntu/Debian, HPC shells, containers, and WSL2).

> [!WARNING]
> Every submission created by `kgr` is **public** and **internet-enabled**. Do not submit credentials, private datasets, or proprietary code.

## Prerequisites

- **Python 3.11 or later** (`python3 --version`).
- **Local POSIX filesystem** for the state directory (`ext4`, `xfs`, `tmpfs`, etc.) that supports `fcntl.flock()` advisory locks and atomic `os.link()` hardlinks. Network filesystems without flock/hardlinks (some NFS/SMB mounts) should not be used for the ledger.
- A Kaggle account and API token.

## 1. Install

Using a virtual environment (`venv`, `conda`, or `uv`) is recommended on modern Linux distros (PEP 668):

```bash
git clone https://github.com/HoangVo-Prog/KaggleCLI-Runner.git
cd KaggleCLI-Runner

python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
```

For local development, use `python -m pip install -e .`.

Verify the installation:

```bash
which kgr
kgr --help
python -m kaggle_runner --help
```

## 2. State directory (XDG)

By default on Linux, `kgr` stores its ledger, source snapshots, locks, and default outputs in:

- `$XDG_DATA_HOME/kaggle-cli-runner` when `XDG_DATA_HOME` is set (must be an absolute path), or
- `~/.local/share/kaggle-cli-runner` when `XDG_DATA_HOME` is unset or empty.

| Path | Content |
|---|---|
| `ledger.sqlite3` | Account, pools, runs, quota observations, and events |
| `installation.id` | Installation UUID checked against the ledger |
| `runs/<account-id>/<run-id>/package/` | Immutable source snapshot and `kernel-metadata.json` |
| `runs/<account-id>/<run-id>/output/` | Default destination for `kgr output` |
| `locks/`, `install.lock`, `dispatch.lock` | `fcntl.flock` lock files |

Do not symlink the state directory or edit files inside it; symlinked storage paths fail closed with `STORAGE_INTEGRITY` (exit `10`).

## 3. Configure and authenticate

`kgr` reads **only** the `KAGGLE_API_TOKEN` environment variable. It ignores `~/.kaggle/kaggle.json` and `.env` files.

```bash
# 1. Register your Kaggle username once (no network required)
kgr configure --owner example-user

# 2. Load the token into your current shell without saving it to shell history
read -rsp "Kaggle API token: " KAGGLE_API_TOKEN; echo; export KAGGLE_API_TOKEN

# 3. Verify the token matches example-user
kgr auth check
```

> [!TIP]
> Prepending a space or using `read -rsp` prevents the token from being written to `~/.bash_history` or `~/.zsh_history`. Avoid putting tokens in shell command arguments.

## 4. First CPU script

```bash
mkdir -p first-run
cat <<'EOF' > first-run/hello.py
import json, os, platform
print("hello from Kaggle")
with open("result.json", "w") as f:
    json.dump({"python": platform.python_version(), "cpus": os.cpu_count()}, f)
EOF

# Offline syntax and packaging validation
kgr validate first-run/hello.py --compute cpu

# Submit with a caller key and explicit timeout (in seconds)
kgr submit first-run/hello.py --compute cpu --key linux-cpu-001 --timeout-seconds 600 --json
```

Save the returned `run_id` (or use `--key linux-cpu-001` later).

## 5. Monitor and retrieve outputs

```bash
# Reconcile and inspect a run
kgr status --key linux-cpu-001
kgr refresh                           # reconcile all active/uncertain runs
kgr slots                             # show pool occupancy after reconciliation

# Retrieve exact-version logs and outputs (destinations must not exist yet)
kgr logs <run-id> --out first-run/run.log
kgr output <run-id> --out first-run/output
```

## 6. GPU notebooks and attachments

GPU submissions request `NvidiaTeslaT4` (observed as `2 × Tesla T4` on Kaggle) and consume 1 GPU hold plus Kaggle GPU quota:

```bash
kgr slots --quota                     # check remaining weekly GPU quota
kgr validate infer.ipynb --compute gpu \
  --dataset uciml/iris \
  --model google/mobilenet-v2/tensorFlow2/035-128-classification/2

kgr submit infer.ipynb --compute gpu \
  --dataset uciml/iris \
  --model google/mobilenet-v2/tensorFlow2/035-128-classification/2 \
  --key linux-gpu-001 --timeout-seconds 900 --json
```

Inside Kaggle kernels, attached datasets mount under `/kaggle/input/datasets/OWNER/SLUG/` and models under `/kaggle/input/models/...`.

## 7. Multi-account team pooling (`v2.0`)

Add multiple Kaggle accounts with `env:` or `0600` `file:` credential references so `kgr submit` automatically picks free slots and fails over on capacity/quota/rate-limit rejections:

```bash
export KAGGLE_TOK_1="..." KAGGLE_TOK_2="..."
kgr account add --owner user-a --alias team-a --credential-ref env:KAGGLE_TOK_1 --tag team
kgr account add --owner user-b --alias team-b --credential-ref env:KAGGLE_TOK_2 --tag team
kgr slots --cached
kgr submit first-run/hello.py --compute cpu --key batch-01 --timeout-seconds 600 --json
kgr stats --group-by account --format markdown
```

## 8. WSL2 & headless notes

- **WSL2 users:** Do **not** point `XDG_DATA_HOME` to a `/mnt/c/...` Windows DrvFs path if you expect POSIX `fcntl.flock` / hardlink guarantees under heavy concurrency — keep the Linux ledger on the native ext4 filesystem (`~/.local/share/kaggle-cli-runner`) and do not share one SQLite ledger simultaneously between Windows and WSL2 processes.
- **Headless / SSH sessions:** Set `USER` or `LOGNAME` (or rely on `pwd.getpwuid`) so `kgr recover --disposition ...` can record operator attribution.
- **Offline commands:** `kgr validate`, `kgr configure`, `kgr list`, `kgr slots --cached`, `kgr report --cached`, and `kgr status ... --cached` work completely offline with no `KAGGLE_API_TOKEN`.

## Troubleshooting on Linux

| Symptom | Cause / Fix |
|---|---|
| `STORAGE_ROOT` (exit `10`) | `XDG_DATA_HOME` is relative, or both `XDG_DATA_HOME` and `HOME` are unset/relative. Export an absolute `HOME` or `XDG_DATA_HOME`. |
| `STORAGE_INTEGRITY` (exit `10`) | A parent directory of the state path or `--out` destination is a symlink, or an old ledger is missing `installation.id`. Use a real directory path. |
| `LOG_WRITE_FAILED` / `DOWNLOAD_FAILED` (exit `7`) | `--out` resides on a filesystem that forbids `os.link()` or cross-device links. Ensure `--out` is on a standard POSIX filesystem. |
| `TOKEN_REQUIRED` (exit `3`) | `KAGGLE_API_TOKEN` is unset or contains whitespace (`export KAGGLE_API_TOKEN=...`). |

For all error and reason codes, see [Troubleshooting](troubleshooting.md) and [CLI Reference](cli-reference.md).
