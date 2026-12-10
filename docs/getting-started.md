# Getting started

This guide takes a new user from installation to a first CPU script and a first GPU notebook. Exact command contracts are in the [CLI reference](cli-reference.md).

> [!WARNING]
> Every workload submitted by the Runner is **public** on Kaggle and runs with **internet access enabled**. Do not submit credentials, private data, proprietary code, or anything else you are not authorized to publish.

## Prerequisites

- Native Windows with Python 3.11 or later.
- Git, to obtain the source.
- A Kaggle account and a Kaggle API token for that account.
- Enough Kaggle GPU quota on that account if you plan to run GPU workloads. Kaggle decides the allowance.

## 1. Install

Install into an existing Python environment (a virtual environment or Conda environment that you choose):

```powershell
git clone https://github.com/HoangVo-Prog/KaggleCLI-Runner.git
cd KaggleCLI-Runner
python -m pip install .
kgr --help
```

The package is not published on PyPI. For development work, use `python -m pip install -e .` instead. `python -m kaggle_runner` is equivalent to `kgr`.

## 2. Supply the credential

The Runner reads the token only from the `KAGGLE_API_TOKEN` environment variable of the running process.

```powershell
$env:KAGGLE_API_TOKEN = Read-Host -Prompt 'Kaggle API token'
```

The variable lasts for this PowerShell session. Commands that contact Kaggle fail with `TOKEN_REQUIRED` (exit 3) when it is missing. Commands that only read the local ledger never need it.

> [!CAUTION]
> Do not put the token on the command line, in scripts under version control, or in a committed `.env` file. The Runner does not read `.env` or `kaggle.json`. A persistent user environment variable exposes the token to every process you start.

## 3. Configure the account

```powershell
kgr configure --owner example-user
```

This registers the Kaggle username that owns every run in this installation and creates the default pools: 5 CPU holds and 2 GPU holds. It does not contact Kaggle. You can lower the limits, for example with `kgr configure --owner example-user --gpu-limit 1`. Registering a different username later fails with `ACCOUNT_CONFLICT`. Version 1.0.0 supports one account per installation.

## 4. Authenticate

```powershell
kgr auth check
```

The Runner introspects the token with Kaggle and confirms that it is active and belongs to `example-user`. A token for another user fails with `PRINCIPAL_MISMATCH` (exit 3). You can replace the token for the same user at any time; the run history is unaffected.

## 5. Local state location

All local state is stored under `%LOCALAPPDATA%\KaggleCLI-Runner`:

| Path | Content |
|---|---|
| `ledger.sqlite3` | Account, pools, runs and event history |
| `installation.id` | Installation identity checked against the ledger |
| `runs\<account-id>\<run-id>\package\` | Immutable source snapshot and generated `kernel-metadata.json` |
| `runs\<account-id>\<run-id>\output\` | Default destination of `kgr output` |
| `locks\`, `install.lock`, `dispatch.lock` | Cross-process lock files |

Do not edit, reset or partially delete this directory. It is the only record of submitted runs and their holds. See [Maintainer checklist: backup and restore](maintainer-checklist.md#backup-restore-and-orphan-inspection).

## 6. First CPU script

```powershell
New-Item -ItemType Directory -Force first-run | Out-Null
Set-Content -Path first-run\hello.py -Encoding ascii -Value @'
import json, os, platform
print("hello from Kaggle")
json.dump({"python": platform.python_version(), "cpus": os.cpu_count()}, open("result.json", "w"))
'@

kgr validate first-run\hello.py --compute cpu
kgr submit first-run\hello.py --compute cpu --key first-cpu-001 --timeout-seconds 600 --json
```

`validate` checks syntax and settings without executing anything or contacting Kaggle. `submit` prints a JSON envelope. Keep its `run_id`:

```json
{"schema_version": 1, "operation": "submit", "success": true, "reason_code": "OK",
 "run_id": "<run-id>", "run": {"phase": "TRACKED", "ref": "example-user/run-<hex>", "version": 1, "...": "..."}}
```

The Runner names each kernel `run-<run-id without hyphens>`, so every submission gets a new Kaggle kernel reference. A confirmed submission always targets version 1 of that kernel.

## 7. Run identity

| Identifier | Created by | Use |
|---|---|---|
| Run ID (UUID) | Runner, before sending | Primary key for `status`, `logs`, `output`, `recover` |
| Caller key (`--key`) | You, optional | Replay protection; `kgr status --key KEY` |
| Kernel reference | Runner-chosen, confirmed by Kaggle | `example-user/run-<hex>` |
| Kernel version | Kaggle | Exact version for status, logs and outputs |

Reusing a caller key with identical inputs returns the original run without another send. Reusing it with different inputs fails with `KEY_CONFLICT`. Keys are limited to 200 characters.

## 8. Monitor

```powershell
kgr status <run-id>            # reconcile with Kaggle, then show
kgr status --key first-cpu-001 # same, by caller key
kgr status <run-id> --cached   # local record only, no network
kgr refresh                    # reconcile every outstanding run
kgr slots                      # pools after reconciliation
```

A run holds a CPU or GPU slot until Kaggle reports `COMPLETE` or `ERROR` for its exact version, which sets the local phase to `FINISHED`. There is no background polling, so run `status` or `refresh` to observe progress. Closing the terminal does not cancel an accepted workload.

## 9. Retrieve logs and artifacts

```powershell
kgr logs <run-id>                                  # print log text in the result
kgr logs <run-id> --out first-run\logs\run.log     # save to a new file
kgr output <run-id> --out first-run\output          # download outputs to a new directory
```

Destinations must not exist yet. Each downloaded file is reported with its relative path, size and SHA-256. Details are in [Inputs and artifacts](inputs-and-artifacts.md).

## 10. First GPU notebook

Create a small notebook (nbformat 4, Python kernel) named `gpu-check.ipynb` with one code cell, for example:

```python
import subprocess
print(subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True).stdout)
```

Then:

```powershell
kgr slots --quota                       # optional: record a current GPU quota observation
kgr validate gpu-check.ipynb --compute gpu
kgr submit gpu-check.ipynb --compute gpu --key first-gpu-001 --timeout-seconds 900
```

GPU submissions request the `NvidiaTeslaT4` machine shape. Live validation observed two Tesla T4 devices per GPU run, and the whole run consumes one GPU hold. Kaggle charges GPU time against the account's quota. See [Resource management](resource-management.md#gpu-quota-management).

## 11. Attachments

Attach Kaggle datasets as `OWNER/DATASET` and models as `OWNER/MODEL/FRAMEWORK/VARIATION/VERSION`. Repeat the options to attach several resources:

```powershell
kgr submit first-run\hello.py --compute cpu --key attach-001 --timeout-seconds 600 `
  --dataset uciml/iris --dataset yasserh/titanic-dataset `
  --model google/mobilenet-v2/tensorFlow2/035-128-classification/2
```

These public references were verified during live validation. Inside the kernel, live validation observed datasets under `/kaggle/input/datasets/OWNER/SLUG/`. Treat mount paths as Kaggle behavior that may change.

## 12. Report

```powershell
kgr report                       # reconcile, then summarize history and pools
kgr report --cached --limit 20   # local only
kgr list --compute gpu           # local history only
```

## Basic troubleshooting

| Symptom | First step |
|---|---|
| `TOKEN_REQUIRED` or `PRINCIPAL_MISMATCH` | Set `KAGGLE_API_TOKEN` for the configured user, then run `kgr auth check`. |
| `LOCAL_CAPACITY` (exit 4) | Run `kgr refresh` so that finished runs release their holds. |
| Submit exit 6 (`UNCERTAIN`) | Do not resubmit. Run `kgr recover <run-id>`. |
| `GPU_QUOTA_EXHAUSTED` | Run `kgr slots` to see the quota evidence. CPU work is unaffected. |
| `RATE_LIMIT` | Wait until the `not_before` time shown by `kgr slots --cached`. |

The full guide is in [Troubleshooting](troubleshooting.md).
