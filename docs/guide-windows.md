# Windows Guide

This guide covers installing, configuring, and running `kgr` (`KaggleCLI-Runner`) on native Windows with PowerShell.

> [!WARNING]
> Every submission created by `kgr` is **public** and **internet-enabled**. Do not submit credentials, private datasets, or proprietary code.

## Prerequisites

- **Windows 10 / 11** with **Python 3.11 or later** (`python --version`).
- Git, to clone the repository.
- A Kaggle account and API token.

## 1. Install

Install into your active Python, Conda, or venv environment:

```powershell
git clone https://github.com/HoangVo-Prog/KaggleCLI-Runner.git
cd KaggleCLI-Runner
python -m pip install .
```

For local development, use `python -m pip install -e .`.

Verify the installation and ensure there is only one `kgr.exe` on `PATH`:

```powershell
Get-Command kgr -All
kgr --help
python -m kaggle_runner --help
```

If `Get-Command kgr -All` shows an obsolete launcher from another environment, see [Troubleshooting: Windows launchers](troubleshooting.md#windows-launchers).

## 2. State directory (`%LOCALAPPDATA%`)

On Windows, `kgr` requires `LOCALAPPDATA` to be an absolute path and stores all local state in `%LOCALAPPDATA%\KaggleCLI-Runner`:

| Path | Content |
|---|---|
| `ledger.sqlite3` | Account, pools, runs, quota observations, and events |
| `installation.id` | Installation UUID checked against the ledger |
| `runs\<account-id>\<run-id>\package\` | Immutable source snapshot and `kernel-metadata.json` |
| `runs\<account-id>\<run-id>\output\` | Default destination for `kgr output` |
| `locks\`, `install.lock`, `dispatch.lock` | Windows `msvcrt` lock files |

Do not use symlinks or NTFS junctions/reparse points in the state path; `kgr` rejects linked paths with `STORAGE_INTEGRITY` (exit `10`).

## 3. Configure and authenticate

`kgr` reads **only** `KAGGLE_API_TOKEN` from the current process environment. It never reads `kaggle.json` or `.env` files.

```powershell
# 1. Register your Kaggle username once (no network required)
kgr configure --owner example-user

# 2. Load the token for this PowerShell session only
$env:KAGGLE_API_TOKEN = Read-Host -Prompt 'Kaggle API token' -MaskInput

# 3. Verify the token matches example-user
kgr auth check
```

> [!CAUTION]
> Avoid `setx KAGGLE_API_TOKEN ...`, which exposes the token to every child process you start, and never pass the token on a command line.

## 4. First CPU script

```powershell
New-Item -ItemType Directory -Force first-run | Out-Null
Set-Content -Path first-run\hello.py -Encoding utf8 -Value @'
import json, os, platform
print("hello from Kaggle")
with open("result.json", "w") as f:
    json.dump({"python": platform.python_version(), "cpus": os.cpu_count()}, f)
'@

kgr validate first-run\hello.py --compute cpu
$sub = kgr submit first-run\hello.py --compute cpu --key win-cpu-001 --timeout-seconds 600 --json | ConvertFrom-Json
$runId = $sub.run_id
```

## 5. Monitor and retrieve outputs

```powershell
kgr status $runId                           # reconcile and inspect
kgr status --key win-cpu-001                # same, by caller key
kgr refresh                                 # reconcile all active/uncertain runs
kgr slots                                   # pool occupancy after reconciliation

# Destinations must not already exist
kgr logs $runId --out first-run\run.log
kgr output $runId --out first-run\output
kgr report --limit 5
```

## 6. GPU notebooks and attachments

GPU submissions request `NvidiaTeslaT4` (observed as `2 × Tesla T4` on Kaggle) and consume 1 GPU hold plus Kaggle GPU quota:

```powershell
kgr slots --quota
kgr validate infer.ipynb --compute gpu `
  --dataset uciml/iris `
  --model google/mobilenet-v2/tensorFlow2/035-128-classification/2

kgr submit infer.ipynb --compute gpu `
  --dataset uciml/iris `
  --model google/mobilenet-v2/tensorFlow2/035-128-classification/2 `
  --key win-gpu-001 --timeout-seconds 900 --json
```

If you call `kgr` from a script whose environment does not add `Scripts\` to `PATH`, invoke `python -m kaggle_runner` or the full path to `Scripts\kgr.exe`.

## 7. Multi-account team pooling (`v2.0`)

Pool multiple Kaggle accounts on one Windows host with automatic free-slot routing:

```powershell
$env:KAGGLE_TOK_1 = Read-Host -Prompt 'Token A' -MaskInput
$env:KAGGLE_TOK_2 = Read-Host -Prompt 'Token B' -MaskInput
kgr account add --owner user-a --alias team-a --credential-ref env:KAGGLE_TOK_1 --tag team
kgr account add --owner user-b --alias team-b --credential-ref env:KAGGLE_TOK_2 --tag team
kgr slots --cached
kgr submit first-run\hello.py --compute cpu --key batch-01 --timeout-seconds 600 --json
kgr stats --group-by account --format markdown
```

For all error and reason codes, see [Troubleshooting](troubleshooting.md) and [CLI Reference](cli-reference.md).
