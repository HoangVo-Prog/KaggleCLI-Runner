# V5 objective contract and orchestration (candidate)

The registered objective is desired scope, not a second remote ledger. Runner run JSON remains the source of observed execution; account-state and existing GPU accounting remain authoritative. The Python planner derives both DoDs for the complete inventory. Codex inspects scientific source, establishes and revises the contract, diagnoses unfamiliar failures, and explicitly inspects outputs. Registration is not independently authenticated user consent: Codex must record actual authorization, never manufacture it.

## Commands

From the repository root, native Windows PowerShell, with the existing environment:

```powershell
$py = 'D:\Miniconda\envs\python_311\python.exe'
$env:PYTHONPATH = 'src'
& $py -m kaggle_agent.cli objective list
& $py -m kaggle_agent.cli objective register .kaggle-agent/objectives/ID/objective.toml
& $py -m kaggle_agent.cli objective status ID
& $py -m kaggle_agent.cli objective next ID
& $py -m kaggle_agent.cli objective step ID
# Only after actual authorization:
& $py -m kaggle_agent.cli objective run ID --execute --max-steps 20 --poll-seconds 30
```

`show` and `validate` inspect the registered contract; `status` and `next` derive all actions. `resume` is one step; `run` emits newline-delimited JSON for bounded steps and yields when only agent/operator actions remain. Without `--execute`, no remote requests are issued. `step --action-id ID` rejects obsolete actions. A timeout is local, not a remote cancellation. Remote jobs may continue after the active process stops. Exit 2 indicates incomplete or blocked; inspect actual JSON. The planner reports 5 CPU / 2 T4x2 locally tracked planning slots, never verified account-wide occupancy. GPU quota refresh (`account refresh`) and shared cap registration (`account task-budget set ID --cap-device-hours N`) remain explicit operations. Do not change a shared cap without actual approval. No other accelerator capacity or dependencies are modeled.

## Contract

Place the original source snapshot, notebook variants and configs inside the ignored `.kaggle-agent/objectives/ID/` directory. Paths are relative to that directory. Use quoted UTC timestamps. A complete illustrative CPU contract follows; do not copy fictional authorization into real work. For GPU use `compute="gpu"`, `gpu_type="NvidiaTeslaT4"`, `gpu_device_count=2`, explicit `gpu_budget_device_hours` in both config and authorization. If shared authorization is used, set `shared_gpu_device_hours` and `gpu_budget_task_id=ID` in every GPU config. The authorized table must match effective settings exactly, including attachments and queue policy. Pending contracts do not allow preparation or submission. The snapshot SHA-256 must be calculated from real bytes.

```toml
[objective]
schema_version=5
id="example-objective"
revision=1
request="Run the required conditions"
description="Example only"
created_at="2026-11-29T00:00:00Z"
[source]
origin="local notebook"
revision="immutable-copy"
snapshot="source/original.ipynb"
sha256="REPLACE_WITH_ACTUAL_SHA256"
[protocol]
invariants=["Preserve original protocol"]
allowed_technical_changes=["Dependency compatibility repairs"]
[validation]
criteria=["Inspect required output and scientific protocol"]
[authorization]
status="pending"
revision=1
scientific_changes=false
# For approved: supply approval_reference and approved_at, and real authorized settings.
[[experiments]]
condition="Condition A"
config="experiments/a.toml"
max_attempts=2
observation_retry_limit=2
requested={compute="cpu"}
estimated={runtime_seconds=600}
authorized={compute="cpu", internet=false, visibility="private", runtime_limit_seconds=900, queue_timeout_seconds=900, queue_retry_limit=3, datasets=[], models=[]}
```

Every required experiment has a `[[experiments]]` entry. Required outputs must be nonempty safe relative filenames. Registration writes an immutable revision snapshot and chain hash under `revisions/`; source, settings and notebook hashes are checked on resume. First registration also checks the latest matching legacy attempt: if its captured notebook hash differs from the proposed notebook, migration requires the same complete audited repair record used by later revisions. Edit and explicitly register the next revision; changing permissions or inventory requires an increased authorization revision. Removing/renaming required historical identities is rejected. Changes to scientific contract require newly authorized scientific changes. Same-science notebook repairs require `repair={previous_run_id=...,old_sha256=...,new_sha256=...,root_cause=...,description=...,modified_files=[...],invariants_affected=...,verification=...,uncertainty=...}`. A stale never-submitted prepared run may be explicitly abandoned with `objective abandon-prepared ID RUN --reason TEXT`; do not use it on uncertain submissions. Revisions preserve history and do not reset retry/accounting limits.

## Agent actions and validation

Each action contains objective/revision/experiment/run IDs, confirmed target if available, evidence path, authorization, precondition and action ID. Existing Runner handles kernel locking, prepared integrity, version observations, push intent, reservation and settlement. Windows file locks retry transient contention until the owner releases the byte lock; the CLI acquires the objective lock before target and GPU budget locks. `RECONCILE_ATTEMPT` means inspect actual evidence and use existing guarded reconciliation/cancellation commands; never adopt a guessed version or session ID. Queue deadline is not terminal. After exact-target terminal cancellation evidence, the planner may prepare another attempt within both the objective attempt limit and Runner's persisted `queue_retry_limit`; queue recovery does not require a scientific notebook repair. If either limit is exhausted, the planner reports a blocker. `WAIT_FOR_RESOURCE` means refresh quota, verify authorization or wait for new evidence; no indefinite spin. `DIAGNOSE_AND_REPAIR` requires a structured repair revision. Unrelated ready conditions remain eligible.

`INSPECT_AND_VALIDATE`: read actual version-specific logs and outputs, verify environment/attachments and scientific conditions. Create a local JSON response (outside Git) including exact action ID, run ID, objective revision, output hash returned in action, outcome `success` or `failure`, substantive `notes`, explicit boolean `logs_inspected`, `outputs_inspected`, `environment_verified`, `resources_accessible`, and a `criteria` object keyed by the exact acceptance criterion strings with inspection observations. Run `objective attest ID RUN --evidence PATH`. Success invokes existing `validate_run`, not a generic status write. A completed run without observed RUNNING requires a trustworthy execution-start artifact; inspect it and include `start_file` (relative path in output manifest) and `start_notes` describing actual proof, using `--start-only` if only Phase 1 is outstanding. An agent attestation is not machine proof of scientific correctness. The planner checks the bytes, exact version and observation hash, while Codex is responsible for the content assessment. DoD1 persists historical applicable start evidence; DoD2 requires latest applicable COMPLETE, inspected logs/outputs/environment, current hashes, scientific attestation and no competing unresolved attempts. Both are mandatory.

## Legacy and safe cleanup

Legacy commands remain for unregistered experiments. Register only an explicit complete inventory. List all legacy run IDs for each matching entry with `legacy_attempts=[...]`. Existing legacy records continue to count toward retry and budget accounting; V5 deliberately does not assume they satisfy its stronger DoDs. Shared-budget history that cannot be mapped without changing accounting is rejected; use a separately audited migration, not new identities. Resolve active legacy records with the existing guarded CLI. No automatic migration of validated legacy evidence is provided.

Inspect only, from repository root: `git status --short --ignored`, `git ls-files`, `Get-ChildItem -Force .kaggle-agent`, and Runner `runs`/`objective list`. Review credential-free summaries; never print .env. Classify tracked examples and fixtures, ignored caches, and operational state. Do not delete .env, credentials, .kaggle-agent, account-state, runs, work, outputs, active objective manifests or any evidence referenced by them. Make a secure local backup of all state before operator-authorized destructive activity. This candidate recommends no destructive cleanup at all; use a fresh **logical** objective directory only when the operator has explicitly approved a truly separate test and no historical collision exists. Never run `git clean -fdx`. Existing ignore rules already cover the state tree.

## IRRA stress test

Inspected notebook: https://github.com/HoangVo-Prog/tbps/blob/fa5e0192e937603edb3e02001bb3ba09aec98414/irra/notebooks/kaggle_baseline.ipynb (Git blob cbe9a2c93e475eff78998499e9c9843263d45b0c). It clones tbps, installs requirements with uv, then invokes `irra/train.py` with `--name irra --img_aug --batch_size 64 --dataset_name CUHK-PEDES --loss_names itc --num_epoch 60 --root_dir /kaggle/input/datasets/hoanggv/tbps-benchmark/benchmark`. Inspect the pinned training code, requirements and evaluation before selecting runtime and outputs; these have not been fully verified here. Make two independent variants changing the dataset condition to CUHK-PEDES or ICFG-PEDES, pin checkout, preserve scientific flags, make commands fail-fast, identify actual outputs and log evidence. Verify real dataset accessibility, environment, and whether both T4 devices are used; do not silently change training parallelism. Obtain explicit cumulative GPU/internet/resource authorization and reconcile any equivalent existing objective before running. Rehearse with `objective status`, `objective next`, `objective step` (without execute) and offline tests. Use offline simulated faults only. No live experiment was executed during patch creation.

Verification boundary: the complete offline regression suite passes on the canonical Windows interpreter. It includes real independent Windows processes contending on isolated file locks and the two-condition lifecycle with mocked Kaggle responses. This verifies local behavior only; no live Kaggle request or experiment was run. Remote behavior still requires a separately authorized operational run. There is no background daemon, automatic cancellation discovery, general dependency DAG, multi-account pooling, or automatic scientific judgment.
