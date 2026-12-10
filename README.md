# KaggleCLI-Runner

KaggleCLI-Runner (the Runner) is a standalone, Windows-first command-line utility for submitting Python scripts and Jupyter notebooks to Kaggle and tracking each submission to its exact remote kernel version. Its console command is `kgr`.

The Runner is built directly on Kaggle provider APIs through the `kagglesdk` package. It is **not** the official Kaggle CLI, does not wrap it, and does not replace its dataset, competition or model-management commands. It focuses on one task: execution management. That means admitting, submitting, observing and retrieving Kaggle workloads with durable local state.

It is intended for individual developers and scripts that run several Kaggle workloads from one Windows machine and need reliable answers to these questions: what was submitted, which exact version is it, is it still holding capacity, and where are its logs and outputs?

**Scope of version 1.0.0:** one Kaggle account per local installation, native Windows, foreground commands only. There is no background service or scheduler.

> [!WARNING]
> **Every submission is public and internet-enabled.** The Runner always requests `is_private = false` and `enable_internet = true`, and there is no private or offline mode. Submit only code, attachments and outputs that you are authorized to publish. The Runner does not scan your program for secrets.

## Core capabilities

- Submit Python scripts (`.py`) and Jupyter notebooks (`.ipynb`, nbformat 4) to CPU or GPU (`NvidiaTeslaT4`) execution.
- Attach Kaggle datasets and versioned Kaggle models.
- Validate a submission offline before sending it. Source is parsed, never executed locally.
- Run concurrent submissions from independent shells or scripts against one local ledger.
- Assign each submission a persistent run ID, and optionally a caller key that protects against replays.
- Authenticate with one bearer token that must belong to the configured account.
- Admit work through independent CPU and GPU resource pools (default 5 CPU and 2 GPU holds).
- Record GPU quota observations reported by Kaggle and refuse GPU submissions locally while quota is confirmed exhausted.
- Apply a persistent provider backoff after Kaggle rate-limit responses.
- Reconcile status for the exact kernel version, including conservative recovery of uncertain submissions.
- Retrieve exact-version logs and output artifacts with SHA-256 and size metadata.
- Produce human-readable or structured JSON reports.

## Installation

**Requirements**

| Requirement | Value |
|---|---|
| Operating system | Native Windows (the ledger uses Windows file locking) |
| Python | 3.11 or later |
| Runtime dependencies | `kagglesdk==0.1.38`, `requests>=2.32.5,<3` (installed automatically) |

The package is distributed from this Git repository. It is not published on PyPI.

Install it into an existing Python environment of your choice:

```powershell
git clone https://github.com/HoangVo-Prog/KaggleCLI-Runner.git
cd KaggleCLI-Runner
python -m pip install .
```

For development, use an editable installation instead: `python -m pip install -e .`

Verify the installation:

```powershell
kgr --help
python -m kaggle_runner --help
Get-Command kgr -All
```

Both help commands list the same twelve commands. `Get-Command kgr -All` should show exactly one `kgr.exe`, in the environment where you installed the Runner. See [Troubleshooting: obsolete console launchers](docs/troubleshooting.md#obsolete-or-conflicting-kgr-launcher) if more than one appears.

## Account configuration and authentication

The Runner reads exactly one credential: a Kaggle API token in the `KAGGLE_API_TOKEN` environment variable of the `kgr` process. It does not read `kaggle.json`, `.env` files or any other identity source.

```powershell
# 1. Register the account once (synthetic username shown).
kgr configure --owner example-user

# 2. Supply the token for this PowerShell session only.
$env:KAGGLE_API_TOKEN = Read-Host -Prompt 'Kaggle API token'

# 3. Confirm that the token is active and belongs to example-user.
kgr auth check
```

`auth check` sends the token to Kaggle's token-introspection endpoint. It fails with `PRINCIPAL_MISMATCH` if the token belongs to a different Kaggle user.

> [!CAUTION]
> - Never pass the token as a command-line argument, and never commit it. Keep `.env` and `kaggle.json` files out of version control.
> - A persistent user-level environment variable (`setx KAGGLE_API_TOKEN ...`) is visible to every process you start. Prefer a per-session variable or your normal secret-management tool.
> - The local state directory contains source snapshots and downloaded outputs, but no credentials. Protect it as you would protect your workload data.

## Quick start

The example below runs a small, synthetic CPU workload from start to finish. Run every command from the same PowerShell session that holds `KAGGLE_API_TOKEN`.

```powershell
# 1-3. Install, configure and authenticate (see above).

# 4. Inspect local capacity (no network for --cached).
kgr slots --cached

# 5. Create and validate a small script. Validation never executes it.
Set-Content -Path hello.py -Encoding ascii -Value @'
import json, platform
print("hello from Kaggle")
json.dump({"python": platform.python_version()}, open("result.json", "w"))
'@
kgr validate hello.py --compute cpu

# 6-7. Submit with a unique caller key and an explicit timeout; keep the run ID.
$submit = kgr submit hello.py --compute cpu --key hello-001 --timeout-seconds 600 --json | ConvertFrom-Json
$submit.reason_code
$runId = $submit.run_id

# 8. Reconcile and show the run (repeat until raw_status is COMPLETE or ERROR).
kgr status $runId

# 9. Save the exact-version log to a new file.
kgr logs $runId --out .\hello-run\run.log

# 10. Download the exact-version outputs into a new directory.
kgr output $runId --out .\hello-run\output

# 11. Produce an execution report.
kgr report --limit 5
```

Notes:

- `submit` exits `0` only when Kaggle confirmed acceptance. Exit `6` (`UNCERTAIN`) means the outcome is unknown. Do **not** resubmit; run `kgr recover $runId` instead. See [Execution lifecycle](docs/execution-lifecycle.md).
- Re-running the same `submit` with the same `--key` and the same inputs returns the original run without sending again.
- `--out` destinations must not already exist.

**GPU notebook example** (with public attachments that were verified during live validation):

```powershell
kgr validate infer.ipynb --compute gpu --dataset uciml/iris --model google/mobilenet-v2/tensorFlow2/035-128-classification/2
kgr submit infer.ipynb --compute gpu --dataset uciml/iris --model google/mobilenet-v2/tensorFlow2/035-128-classification/2 --key infer-001 --timeout-seconds 900
```

A GPU submission consumes one GPU hold and the account's Kaggle GPU quota. More examples are in [Getting started](docs/getting-started.md).

## Resource management overview

- **Five CPU holds and two GPU holds** per account by default (configurable down to zero). The combined total of seven is informational only and is not a third pool.
- Each pool admits work **independently** and transactionally. A full GPU pool never blocks CPU work, and the reverse is also true.
- A hold is retained from reservation until Kaggle reports `COMPLETE` or `ERROR` for the exact version, or until an operator resolves the run with evidence.
- `kgr slots --quota` records a **GPU quota observation**. While Kaggle's evidence says GPU quota is exhausted, GPU submissions are refused locally and CPU submissions continue.
- After a Kaggle HTTP 429 response, the Runner applies a persistent **provider backoff** to all of the account's requests.

A free local hold does **not** guarantee that Kaggle will accept or start a workload. Kaggle controls scheduling, capacity and quota, and the Runner cannot see Kaggle activity that it did not submit. The full rules are in [Resource management](docs/resource-management.md).

## CLI overview

| Command | Purpose |
|---|---|
| `configure` | Register the single account or adjust its CPU and GPU hold limits. |
| `auth` | `auth check`: verify that the token is active and belongs to the configured account. |
| `validate` | Validate a script or notebook and its settings offline, without sending anything. |
| `submit` | Admit and submit one public, internet-enabled workload. |
| `slots` | Show CPU and GPU pools, provider backoff and GPU quota. `--quota` reads quota from Kaggle. |
| `list` | List recent runs from the local ledger only. |
| `status` | Reconcile and show one run by run ID or caller key. |
| `refresh` | Reconcile one run, or all outstanding runs. |
| `logs` | Retrieve the exact-version log. |
| `output` | Download the exact-version output files. |
| `recover` | Reconcile one uncertain run, record an operator disposition, or fence/resume a pool. |
| `report` | Show history counts, recent runs and current pools. |

Every command accepts `--json` after the command name. The full contract is in the [CLI reference](docs/cli-reference.md).

## Documentation

**Using the Runner**
- [Getting started](docs/getting-started.md): installation, credentials, first CPU and GPU runs.
- [CLI reference](docs/cli-reference.md): every command, option, JSON field, exit code and reason code.
- [Inputs and artifacts](docs/inputs-and-artifacts.md): supported sources, attachments, timeouts, logs and outputs.
- [Troubleshooting](docs/troubleshooting.md): diagnosis by symptom and safe operator actions.

**How it works**
- [Execution lifecycle](docs/execution-lifecycle.md): run phases, transitions and recovery.
- [Resource management](docs/resource-management.md): resource pools, GPU quota and provider backoff.
- [Architecture](docs/architecture.md): modules, storage, concurrency and extensibility.

**Kaggle evidence**
- [Kaggle behavior](docs/kaggle-behavior.md): provider contracts, observations and limitations.
- [Capacity observations](docs/capacity-observations.md): the empirical record of concurrency experiments.

**Project**
- [Maintainer checklist](docs/maintainer-checklist.md): development, offline testing and release process.
- [Changelog](CHANGELOG.md)
- [Historical engineering archive](docs/archive/README.md): superseded design and audit reports, kept for reference.

## Limitations

**Intentionally unsupported in 1.0.0**
- More than one Kaggle account per installation, and any automatic account switching.
- Platforms other than native Windows.
- Private or internet-disabled submissions.
- Remote cancellation or deletion of Kaggle kernels.
- A background scheduler, queue or daemon. Every command runs in the foreground.
- Automatic resubmission, including after uncertain outcomes, rate limits or capacity refusals.

**Provider-dependent or unverified**
- Kaggle controls queueing, scheduling, hardware provisioning, quota and rate limits. Local capacity is not a guarantee.
- Seven simultaneous remote executions (5 CPU + 2 GPU) have **not** been verified. See [Capacity observations](docs/capacity-observations.md).
- Kaggle's GPU quota allowance and refresh schedule are account- and provider-specific. GPU quota exhaustion and the refresh-time recovery path have only been verified offline.
- Kaggle does not report back the requested execution timeout, and it does not expose exact execution start and end times.

## Development

```powershell
python -m pip install -e .
python tools\verify_wheel.py       # offline wheel build and content check
python tools\offline_tests.py      # isolated, network-denied regression suite (see note)
```

`tools\offline_tests.py` currently accepts only the interpreter path pinned in its `PYTHON` constant (Python 3.11 on native Windows). Offline tests never contact Kaggle or use real credentials. See the [Maintainer checklist](docs/maintainer-checklist.md) for interpreter requirements, isolation rules and the release process.

## License

MIT. See [LICENSE](LICENSE).
