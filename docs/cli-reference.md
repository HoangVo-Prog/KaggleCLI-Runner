# Runner CLI and state reference

**V5 candidate:** for registered objectives, use [objective orchestration](objective-v5.md). The legacy manual workflow and primitive reference below apply to unregistered work; the V5 contract supersedes their manual inventory and scheduling instructions. Verify the candidate on the canonical Windows environment before operational use.

Commands and fields below describe the implementation at the reviewed baseline, not proposed new APIs. Run from the repository root; the current implementation resolves `.env` and `.kaggle-agent/` relative to the current directory. Use native Windows PowerShell:

```powershell
$py = 'D:\Miniconda\envs\python_311\python.exe'
& $py -m kaggle_agent.cli --help
```

The editable installation in README makes `kaggle-notebook` available; prefer the explicit interpreter in automation. If not installed, set `$env:PYTHONPATH = 'src'` from the root. Do not invoke a different Python environment.

## Commands

Each row is the argument suffix after `& $py -m kaggle_agent.cli`. Use actual run IDs and paths rather than literal angle-bracket placeholders. Check `--help` for the installed interface.

| Command | Contract |
| --- | --- |
| `account refresh` | Refresh authenticated identity, quota and account observations; no submission. Partial inventory is expected. |
| `account show`, `account quota`, `account sessions`, `account commits` | Inspect persisted observations, freshness, and local occupancy. |
| `account task-budget set TASK --cap-device-hours N` | Set an explicitly authorized named cumulative cap. Never invoke to fabricate/increase authorization. |
| `account task-budget show [TASK]` | Inspect task budget. |
| `prepare-experiment FILE [--recovery-note TEXT]` | Resolve TOML, validate resource listings and create an attempt record and execution copy; does not push. Returns run ID. |
| `experiment show FILE` | Regenerate local runtime projection from run records. This can write the TOML. |
| `experiment refresh FILE [--timeout SECONDS]` | Refresh latest confirmed version, then regenerate projection. Does not submit. |
| `budget check RUN_ID` | Inspect prepared GPU attempt's budget decision. Submission rechecks it. |
| `submit RUN_ID [--local-timeout SECONDS]` | Persist intent and GPU reservation, then push; default local subprocess timeout 900 s. Inspect the returned state, outcome and version. |
| `status RUN_ID [--timeout SECONDS]` | Observe exact confirmed kernel version, update state and budget as appropriate. |
| `logs RUN_ID [--follow] [--timeout SECONDS]` | Fetch version-specific logs. Live one-shot may be empty; follow is bounded by the local command timeout. |
| `output RUN_ID [--timeout SECONDS]` | Download version-specific output into the run directory; record expected-name presence, sizes and SHA-256. |
| `validate RUN_ID --outcome success/failure --notes TEXT` | Record Codex's explicit inspection; pass relevant flags below. The actual value of `--outcome` is either `success` or `failure`. |
| `reconcile RUN_ID [--version N] [--timeout SECONDS]` | Inspect a submitting/uncertain attempt. Adopt a version only when independently verified as that exact attempt. |
| `cancel RUN_ID [--session-id N --identity-source authenticated_kaggle_ui --confirm-target owner/slug@version]` | Guarded cancellation path; automatic identity discovery and real cancellation not verified. See below. |
| `runs` | List local attempt summaries; not an account-wide inventory. |
| `progress FILE [FILE ...] [--refresh]` | Aggregate explicitly supplied configs for Phase 1 and Phase 2. Use the objective's entire inventory. |

`prepare NOTEBOOK --kernel OWNER/SLUG --title TITLE` also exists for direct preparation, with compute, internet, resource, visibility and budget arguments; prefer `prepare-experiment` for real objectives so retries and config projections are linked. Direct GPU preparation requires a runtime limit, device count and authorized budget. The direct `--dataset` and `--model` arguments are references, whereas TOML uses full URLs.

Most commands print JSON; `runs` is text. Do not assume one universal exit-code contract. In particular the JSON-printing `submit`, `status`, `logs`, `output` and `validate` handlers may return process exit 0 even when their record reports an unsuccessful remote operation. Exceptions generally exit 2. Account/experiment commands report their own partial/stale/error codes; `progress` exits 0 for Phase 2 complete and 2 for incomplete; `cancel` reports its own result. Inspect JSON fields, process diagnostics and actual observations. A successful local CLI invocation does not prove successful execution.

## Experiment TOML

Use one file per scientific condition and keep its path stable. A minimal illustrative GPU configuration (values and authorization must be established for the actual objective):

```toml
[experiment]
name = "example-objective-condition-a"
notebook = "../notebooks/condition-a.ipynb"
compute = "gpu"
gpu_type = "NvidiaTeslaT4"
gpu_device_count = 2
runtime_limit_seconds = 3600
gpu_budget_device_hours = 4.0
gpu_budget_task_id = "example-objective"
queue_timeout_seconds = 900
queue_retry_limit = 3
visibility = "private"
internet = false
expected_outputs = ["execution-result.json"]

[[datasets]]
url = "https://www.kaggle.com/datasets/OWNER/DATASET"

[[models]]
url = "https://www.kaggle.com/models/OWNER/MODEL/FRAMEWORK/VARIATION/1"
```

Remove attachment tables when not needed; the URLs above are placeholders, not available resources. Do not copy this budget as authorization. A named task budget must already be authorized and registered. A CPU config uses `compute = "cpu"` and omits GPU-only budget fields. The example research templates deliberately omit unresolved authorization and runtime estimates.

| Field under `[experiment]` | Meaning |
| --- | --- |
| `name` | Required (at least five characters); normalized to kernel slug and truncated to 50 characters. Check collisions. |
| `notebook` | Existing `.ipynb` path relative to the config directory. |
| `compute` | `cpu` (default) or `gpu`. |
| `gpu_type`, `gpu_device_count` | Explicit accelerator shape and physical device count for GPU. `NvidiaTeslaT4` and 2 were used in the verified T4x2 tests. |
| `runtime_limit_seconds` | Positive remote runtime limit; required for GPU. Not the queue waiting or API request timeout. |
| `gpu_budget_device_hours` | Positive finite cumulative per-experiment authorized device-hours, across attempts. |
| `gpu_budget_task_id` | Optional named shared budget. A GPU attempt may inherit a named authorized task cap when no individual cap is provided. Neither cap present is not authorization. |
| `queue_timeout_seconds` | Optional positive queue deadline; defaults to the configured runtime limit when available. |
| `queue_retry_limit` | Nonnegative finite queue recovery limit, default 3; not extra spending authority. |
| `visibility` | `private` default or `public` when explicitly authorized. Mapped to metadata `is_private`; remote confirmation may remain unknown. |
| `internet` | Boolean, default false. Enable only within authorization. |
| `expected_outputs` | Exact relative filenames expected in downloaded outputs. Empty list is possible but not adequate for real research when artifacts are required. |
| `[[datasets]]`, `[[models]]` | Repeated top-level URL tables; full Kaggle URLs. Model URLs include the actual variation and version. |

Generated `[runtime]` and `[runtime.gpu_budget]` are machine-managed. Do not hand-edit, copy from historical examples, or insert authorization inside runtime. New configs belong in ignored objective directories. The current implementation excludes its generated runtime block from the settings hash; retain stable paths and let the CLI regenerate projections.

## GPU budget semantics

`maximum_attempt_exposure_device_hours = runtime_limit_seconds * gpu_device_count / 3600`. Example: 900 s on T4x2 reserves 0.5 device-hours. A terminal attempt settles the full reservation, including failed or cancelled execution, using conservative accounting; a recognized explicit rejection before execution releases it. A queued or uncertain attempt retains the reservation. Do not infer actual per-run consumption from this number. Account-level Kaggle quota-hours are separately observed and may include external activity and delayed accounting. The tool does not guarantee a hard remote consumption cap.

Both experiment and shared task caps apply if present; existing reservations reduce unreserved allowance. Account quota is also checked. No reset of user authorization occurs when Kaggle quota resets. Inspect `budget check` and the run's `gpu_budget` evidence before every submission/retry. `account task-budget set` requires user authorization; its numerical value is not an estimate field.

## State ownership

| Location | Owner and authority |
| --- | --- |
| `.env` | Local authentication only; never include in artifacts or Git. |
| `.kaggle-agent/objectives/ID/objective.toml` | Codex-maintained scope/plan/authorization reference, not a new CLI input or independent runtime status. |
| Objective experiment TOML | Requested configuration and generated runtime projection. The condition name is the stable experiment identity; legacy path-based identities are adopted from matching run records when a config is relocated. Keep the path stable for predictable projections and recovery. |
| `.kaggle-agent/runs/RUN_ID.json` | Detailed attempt evidence, settings/notebook hashes, submission intent/response, confirmed version, raw statuses, correction history, queue/cancellation and budget records, validation. |
| `.kaggle-agent/account-state.json` | Credential-free account observations, local occupancy, capacity and cumulative budget accounting. Not a complete remote inventory. |
| `.kaggle-agent/work/RUN_ID/` | Immutable prepared notebook copy and metadata. Do not edit after preparing; corrections go into editable variants. |
| `.kaggle-agent/outputs/RUN_ID/` | Downloaded files and logs; manifests in run record. `verified_archived` is historical verification, not current local bytes. |

`experiment show/refresh` projects the latest attempt and history. `progress` accepts an explicit file list; it does not discover the objective or detect all competing historical attempts. Read all run records for the same experiment and kernel before allowing another push and before closeout. Preserve ignored state across sessions.

## Validation

`validate RUN_ID --outcome success --notes TEXT --logs-inspected --outputs-inspected --environment-verified` records a technical attestation after remote COMPLETE, log retrieval and expected-file verification. Add `--resources-accessible` when attachments were actually verified in the remote environment. `--unresolved-error TEXT` is repeatable for failure evidence. Retrieve outputs first, including for experiments with no expected names, so the phase projection has an output observation. Do not pass flags mechanically; read the real files, validate their identity, actual settings and contents, and ensure logs were genuinely available (an empty successful request alone is not evidence). For failure use `--outcome failure` and record actual diagnostics; if the API cannot record validation, retain the evidence separately and report the limitation.

## Cancellation and reconciliation

`cancel RUN_ID` checks target status/identity and records intent. Without a verified numeric `kernel_session_id`, it cannot send a request. Only use the optional `--session-id`, `--identity-source authenticated_kaggle_ui`, `--confirm-target owner/slug@version` together after independently verifying the session belongs to that exact attempt. Optional `--timeout`, `--poll-interval`, `--poll-timeout` bound observation/polling. The current CLI does not discover the ID or prove an operator-provided ID is authentic. Do not guess. Require fresh queued status and check actual logs/evidence for a race to running. An acknowledgement of the request is not terminal confirmation. If identity is unavailable, use the manual operator fallback and verify the terminal outcome before allowing a replacement. See [platform limitations](kaggle-behavior.md).

`reconcile RUN_ID` preserves uncertainty if listing evidence is insufficient. `--version N` is an operator adoption mechanism, not automatic proof of the remote version. Check the exact submitted notebook/attempt before adoption and refresh status afterward. Never delete a notebook as a cancellation surrogate or resubmit an ambiguous attempt.
