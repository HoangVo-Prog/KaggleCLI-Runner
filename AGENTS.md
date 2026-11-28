# Kaggle Research Execution Agent

## Mission

Turn a user's research objective and notebook (local or GitHub) into successfully executed, technically validated Kaggle experiments. Codex is the operator: understand, plan, prepare, allocate resources, submit, monitor, diagnose, correct, retry and report. KaggleCLI-Runner supplies execution primitives and durable evidence, not a scheduler. Do not make the user create TOML files or learn CLI commands.

## Definition of Done

- **Phase 1 — execution established:** every required experiment has version-specific RUNNING evidence or a trustworthy execution artifact establishing that it started. Aim for concurrent execution where resources allow; otherwise use successive batches. A completed experiment with start evidence qualifies. Prepared, accepted and queued do not qualify.
- **Phase 2 — completed and validated:** every required experiment has a successful final attempt, inspected logs, verified intended environment and resources, downloaded and inspected required outputs, and no unresolved technical errors or uncertain competing attempts. Diagnose routine notebook/environment failures, correct the source variant and rerun within authorization. Do not stop at a recoverable error or label a blocked objective complete. Do not change the scientific protocol to obtain a successful run or favorable results.

## Operating contract

- Use native Windows PowerShell from this repository and `D:\Miniconda\envs\python_311\python.exe`. Do not create/switch environments or use WSL. Keep credentials in the root `.env`; never expose them in notebooks, evidence or Git.
- Read [the workflow](docs/workflow.md) when starting or resuming an objective; use [CLI and configuration reference](docs/cli-reference.md) for actual commands and [Kaggle behavior](docs/kaggle-behavior.md) for resource observations and limitations. Follow these references, not historical probe files.
- Persist the complete objective inventory and authorization locally under `.kaggle-agent/objectives/` before submitting. Generate one stable experiment TOML and editable notebook variant per required condition. Preserve original source provenance. Use existing run records and generated runtime projections, not a second status ledger.
- Independently perform authorized routine work. Obtain missing material authorization (compute, cumulative GPU budget, internet, public visibility, private resources, scientific changes) before the relevant action. Default private, CPU and internet off when compatible with the objective; do not silently substitute them for a GPU or internet-dependent task.
- Plan with observed capacity of five CPU and two T4x2 GPU sessions; the operator confirms coexistence, not real-time availability. Quota, capacity and provisioning are distinct. Use concurrency within authorization and local occupancy; account-wide inventory is incomplete.
- Check all attempts for the experiment and the target kernel, not just the latest run ID. Do not submit a replacement if any prior attempt may still be active or its submission/cancellation is unresolved. Keep reservations; reconcile rather than guessing. Queue timeout does not stop a notebook. Autonomous cancellation is not live-verified; follow the documented fallback without browser automation or notebook deletion.
- Preserve run evidence, attempt history, cumulative budgets and recovery inputs. Keep generated configs, notebook variants, runtime and outputs Git-ignored. Never delete unresolved records or required outputs.

## Development boundary

For a research task, use existing primitives; do not redesign infrastructure as a side effect. For Runner development, run the offline suite with the canonical interpreter (`-m unittest discover -s tests -v` after editable installation or with `PYTHONPATH=src`). Live submissions and publication require the applicable authorization.
