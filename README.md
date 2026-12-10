# KaggleCLI-Runner

## Execution manager (`kgr`)

The account-aware execution manager uses a local SQLite ledger, not the older objective workflow. On Windows with Python 3.11 use the `kgr` entry point after installing the project, or set `$env:PYTHONPATH='src'` and invoke `python -m kaggle_runner`. `configure --owner USERNAME` creates the one-account ledger. `slots --cached`, `list` and `report --cached` work without Kaggle credentials; online operations require `KAGGLE_API_TOKEN` for the configured principal. Do not put credentials in source or on the command line.

**Every submission publishes the source and requests internet access.** Only submit content intended for publication. No live workload is authorized by the offline tests. `submit FILE --compute cpu|gpu` accepts repeatable `--dataset owner/name`, `--model owner/name/framework/variation/version`, and optional `--key`. Ordinary unkeyed submits are new execution intents. Use `status`, `logs`, `output` and `recover` with the local run ID. See the [execution contract and limitations](KaggleCLI-Runner-Design.md).

CPU (5) and GPU (2) admission are independent within an account. Their sum (7) is informative, not a shared admission pool or a guarantee of seven concurrent remote executions. Do not delete the ledger to free a slot. Back up the entire state root while CLI writers are stopped, not just the database. State is local to one Windows user and machine.

## Historical objective workflow

**V5 candidate:** for registered objectives, use [objective orchestration](docs/objective-v5.md). The legacy manual workflow and primitive reference below apply to unregistered work; the V5 contract supersedes their manual inventory and scheduling instructions. Verify the candidate on the canonical Windows environment before operational use.

Windows-first execution toolkit for Codex CLI. Give Codex a notebook and research objective; Codex plans the experiments, generates configurations, uses the Runner to execute on Kaggle, and diagnoses and recovers technical failures until the two completion milestones are met or a genuine blocker remains. No separate scheduler or agent framework.

## Quick start

From the repository root in native Windows PowerShell:

```powershell
$py = 'D:\Miniconda\envs\python_311\python.exe'
& $py -m pip install -e .
& $py -m kaggle_agent.cli --help
```

Create `.env` from `.env.example` if it does not already exist. Set `KAGGLE_OWNER` and `KAGGLE_API_TOKEN` for the intended account. Never commit the real file. The tested client was Kaggle CLI 2.2.5; verify the installed client in the same environment. Check authentication and quota without submitting:

```powershell
& $py -m kaggle_agent.cli account refresh
```

A partial account refresh can legitimately return exit 2 because account-wide session inventory is unavailable; inspect the JSON rather than treating this as an authentication failure.

## Give Codex a research objective

Open a new Codex session in this repository. A normal request can be as short as:

> Run the notebook at https://github.com/HoangVo-Prog/tbps/blob/main/irra/notebooks/kaggle_baseline.ipynb on CUHK-PEDES and ICFG-PEDES as two independent Kaggle experiments. Use T4x2, preserve the baseline protocol, and estimate the GPU budget before submission. Internet is authorized for the existing setup. Complete both phases and recover routine technical errors within the approved budget.

Codex inspects the actual notebook and dependencies, resolves necessary resource/budget questions, creates local variants and configurations, and manages the executions. No user-written TOML is required. A request to estimate a budget is not authorization to spend it.

- **Phase 1:** each required experiment has evidence that it actually started, not merely that a push was accepted.
- **Phase 2:** all required experiments complete with inspected logs, correct environment/resources, verified outputs and no unresolved technical errors. A correctable failure requires correction and an authorized new attempt.

The operator-confirmed planning capacity is five CPU plus two T4x2 sessions, subject to real availability. Queued GPU sessions may wait well beyond the remote execution timeout; automated cancellation remains unverified. Codex must not duplicate them.

## Documentation map

| File | Purpose |
| --- | --- |
| [AGENTS.md](AGENTS.md) | Binding mission, autonomy, safety and completion criteria for Codex |
| [docs/workflow.md](docs/workflow.md) | End-to-end operational playbook, including a two-dataset notebook walkthrough |
| [docs/cli-reference.md](docs/cli-reference.md) | Actual commands, config fields, state ownership and GPU budgeting |
| [docs/kaggle-behavior.md](docs/kaggle-behavior.md) | Verified capacity, provisioning, cancellation and API limitations |
| [docs/maintainer-checklist.md](docs/maintainer-checklist.md) | Outstanding implementation and clean-room acceptance checks; development only |

New objectives and generated configurations live under `.kaggle-agent/objectives/` (ignored). The V5 contract documentation provides a generic manifest example; create objective-specific source snapshots, notebooks and configs under the ignored objective directory.

## Offline tests

```powershell
$py = 'D:\Miniconda\envs\python_311\python.exe'
$env:PYTHONPATH = 'src'
& $py -m unittest discover -s tests -v
```

No live Kaggle submissions are needed for documentation or offline development. Do not infer that a capability is live-verified from a passing mocked test.
