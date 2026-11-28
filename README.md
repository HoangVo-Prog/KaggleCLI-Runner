# Kaggle Notebook Agent

A small Windows CLI for preparing and managing notebook executions through the installed official Kaggle CLI. Codex CLI is the operator: the project stores configuration and evidence, but does not run an independent scheduler.

## Environment and authentication

Use the existing interpreter and run from the repository root:

```powershell
$py = 'D:\Miniconda\envs\python_311\python.exe'
& $py -m pip install -e .
& $py -m kaggle_agent.cli --help
```

Copy `.env.example` to `.env`, then provide `KAGGLE_OWNER` and `KAGGLE_API_TOKEN`. Kaggle CLI 2.2.5 receives the token through its supported `KAGGLE_API_TOKEN` environment variable. Credentials are not part of experiment files or account state. `.env` is ignored by Git.

## CLI reference

All commands emit JSON except `runs`, which prints one summary line per local run. Exit code `0` indicates a successful operation; `2` represents partial, stale, unavailable, or uncertain account/experiment information; `1` indicates an operational failure. A Kaggle push can return process exit code `0` and still include a submission error in stdout, so the run record and parsed response are authoritative.

| Command | Purpose |
| --- | --- |
| `prepare <notebook> --kernel <owner/slug> --title <title>` | Create a private execution copy and a `prepared` run record. Supports `--compute cpu|gpu`, `--gpu-type`, `--internet`, `--dataset`, `--model`, and `--queue-timeout-seconds`. |
| `prepare-experiment <file.toml> [--recovery-note TEXT]` | Validate configured Kaggle resource URLs and prepare a traceable attempt from TOML. |
| `submit <run-id> [--local-timeout seconds]` | Persist submission intent and push the prepared run. Do not repeat unresolved submissions. |
| `status <run-id>` | Query status for the confirmed kernel version. |
| `cancel <run-id> [--session-id N --identity-source authenticated_kaggle_ui --confirm-target owner/kernel@version]` | Refresh status and cancel only the exact queued run when its session ID was verified in the authenticated Kaggle UI; poll until a terminal remote state or report uncertainty. |
| `logs <run-id> [--follow]` | Retrieve logs, optionally following live output. |
| `output <run-id>` | Download outputs and verify expected filenames, sizes, and SHA-256 digests. |
| `validate <run-id> --outcome success|failure --notes TEXT ...` | Record Codex's explicit inspection of logs, artifact contents, resources, and environment after execution. Success requires a fresh `COMPLETE` status and the corresponding evidence. |
| `reconcile <run-id> [--version N]` | Inspect an uncertain push; record a version only after confirming it from Kaggle evidence. |
| `runs` | List locally recorded attempts. |
| `experiment show <file.toml>` / `experiment refresh <file.toml>` | Inspect generated runtime projection or refresh the latest confirmed remote status. |
| `progress <file.toml> [...] [--refresh]` | Aggregate the two completion phases for the listed research experiments. Exit `2` while any phase is incomplete. |
| `account refresh` | Refresh authenticated account and quota observations. Returns partial status when account-wide session inventory is unavailable. |
| `account show|quota|sessions|commits` | Show the saved account, GPU quota, session-inventory limitations, or local commit observations. |
| `account task-budget show [task-id]` / `account task-budget set <task-id> --cap-device-hours N` | Inspect or explicitly authorize a cumulative GPU device-hour task budget. |

Examples:

```powershell
& $py -m kaggle_agent.cli prepare-experiment .\experiments\resource-smoke.toml
& $py -m kaggle_agent.cli experiment show .\experiments\resource-smoke.toml
& $py -m kaggle_agent.cli submit <run-id>
& $py -m kaggle_agent.cli status <run-id>
& $py -m kaggle_agent.cli logs <run-id>
& $py -m kaggle_agent.cli output <run-id>
& $py -m kaggle_agent.cli account commits
```

## Configuration and state ownership

- `experiments/*.toml` is the human-readable entry point. `[experiment]`, `[[datasets]]`, and `[[models]]` contain user settings; resource attachments use full Kaggle URLs. The generated `[runtime]` table is a summary and should be refreshed with the CLI rather than edited manually. `experiments/resource-smoke.toml` is the successful CPU dataset/model example.
- `queue_timeout_seconds` is an optional maximum wait for a remote start; it defaults to `runtime_limit_seconds`. `queue_retry_limit` defaults to three recovery retries. These are separate from Kaggle's notebook runtime and each local status API request timeout.
- `gpu_budget_device_hours` authorizes a cumulative per-experiment GPU device-hour cap; optionally set `gpu_budget_task_id` to spend from an explicitly authorized shared task cap. An absent experiment cap may inherit only a named authorized task cap. Missing both means GPU submission is denied.
- `.kaggle-agent/runs/<run-id>.json` is the detailed record for one attempt: immutable settings and notebook hashes, attempt links, command results, remote statuses, queue timing, budget reservation/settlement, logs and output observations, validation, and correction history. It is the source for attempt-level evidence.
- `.kaggle-agent/account-state.json` contains credential-free account, quota, local queued/running/terminal session observations, empirical capacity, mixed-compute evidence, and GPU budget accounting. Local tracked-run counts are not a complete account-wide inventory.
- `.kaggle-agent/work/` contains prepared execution copies. `.kaggle-agent/outputs/` contains downloaded logs and artifacts while they are retained locally.

The entire `.kaggle-agent/` directory is ignored by Git and remains on the workstation. Completed artifacts may be archived or removed; a run record then states their local availability while retaining download manifests and verification evidence. Do not remove unresolved run records or their recovery inputs.

An experiment runtime value of `verified_archived` means expected files were downloaded and verified at the recorded time, but their local bytes have since been removed. Empty local path lists in that state are intentional.

### Per-notebook GPU budgets

Each GPU attempt reserves its maximum configured exposure before submission:

`runtime_limit_seconds × accelerator_device_count ÷ 3600`

This is a conservative GPU **device-hour** estimate. A T4x2 attempt with a 900-second runtime limit reserves 0.5 device-hours. A terminal attempt settles that full bound, including failed execution; an explicit rejection known not to have started releases it. Accepted queued and uncertain attempts keep their reservation until a terminal outcome is reconciled. Reservations are locked across local submission processes, so concurrent attempts cannot spend the same remaining budget twice.

Kaggle reports account-level quota-hours. Those hours are recorded separately: current APIs do not provide reliable per-notebook quota consumption, and account-wide quota deltas cannot be attributed during concurrent or external activity. The Runner does not claim that quota-hours equal device-hours or provide a guaranteed remote spend cap. The research-task authorization remains cumulative across Kaggle quota resets.

Example: two independent T4x2 notebooks can have different experiment caps while drawing from one task allowance:

```toml
# experiments/embedding-small.toml
[experiment]
name = "Embedding small"
notebook = "../notebooks/embedding-small.ipynb"
compute = "gpu"
gpu_type = "NvidiaTeslaT4"
gpu_device_count = 2
runtime_limit_seconds = 3600
gpu_budget_device_hours = 2.0
gpu_budget_task_id = "paper-reproduction-01"
queue_timeout_seconds = 3600
queue_retry_limit = 3
visibility = "private"
internet = false
expected_outputs = ["metrics.json"]
```

```toml
# experiments/embedding-large.toml
[experiment]
name = "Embedding large"
notebook = "../notebooks/embedding-large.ipynb"
compute = "gpu"
gpu_type = "NvidiaTeslaT4"
gpu_device_count = 2
runtime_limit_seconds = 1800
gpu_budget_device_hours = 1.0
gpu_budget_task_id = "paper-reproduction-01"
queue_retry_limit = 3
visibility = "private"
internet = false
expected_outputs = ["metrics.json"]
```

Authorize the shared cap once in local account state, for example `kaggle-notebook account task-budget set paper-reproduction-01 --cap-device-hours 3.0`. The two experiment caps and task cap all apply; available quota is checked separately before each GPU submission.

## Two-phase Definition of Done

Codex CLI owns the research workflow and remains the only orchestration brain. It may prepare, monitor, diagnose, recover routine technical problems, and schedule independent authorized experiments without a separate scheduler. It must maintain progress across Codex sessions using the experiment TOML projections, per-attempt run JSON, and account state.

**Phase 1 — execution establishment.** Every required experiment must have evidence that a confirmed remote attempt actually entered `KernelWorkerStatus.RUNNING`, or a downloaded execution artifact proves the start. A push accepted by Kaggle, a version number, or a queued status is insufficient. The projection preserves the establishing run ID and observation/artifact timestamp. For independent experiments, Codex should establish concurrent execution when capacity and budgets allow; otherwise it can use successive batches. A completed run that had previously been verified running satisfies establishment.

**Phase 2 — completion and technical validation.** The final attempt must be remotely `COMPLETE`; logs must be retrieved and inspected; expected files must be downloaded, hash-verified, and inspected against the execution objective; required resources and intended environment must be verified; and unresolved execution, submission, cancellation, or output errors must be absent. Kaggle `COMPLETE` alone is not enough. Scientific interpretation remains Codex's responsibility, and an unexpected result is not automatically a technical error. The `validate` command stores Codex's explicit assessment:

```powershell
kaggle-notebook validate <run-id> --outcome success `
  --logs-inspected --outputs-inspected --environment-verified `
  --notes "Inspected the execution log and metrics.json; expected schema and deterministic values are present."
kaggle-notebook progress .\experiments\exp-a.toml .\experiments\exp-b.toml --refresh
```

Pass `--resources-accessible` when configured dataset/model attachments were confirmed inside the remote environment. It is not required when the run has no external attachments. A failed validation records unresolved diagnostics; a corrected attempt links to the prior run and retains its notebook/settings hashes, failure evidence, and cumulative GPU accounting. Use `--recovery-note` when preparing a corrected experiment attempt.

The runtime projection records both milestones, supporting run IDs/timestamps, attempt and failure counts, queue state, recovery links, log/output inspection, blockers, and remaining budget. `progress` aggregates only the TOML files explicitly listed; it does not invent an account-wide research objective.

Routine syntax, import, dependency, resource path, and output-generation errors should be diagnosed from real logs and corrected with minimal changes that preserve research semantics. Do not change scientific methodology, internet, resources, accelerator, visibility, or authorized budget without approval. Retry output retrieval on a confirmed completed run rather than rerunning needlessly. New execution attempts preserve all previous attempt records and consume the same experiment/task budget.

## Queues, cancellation, and recovery

The installed Kaggle status enum includes `QUEUED`, `RUNNING`, `COMPLETE`, `ERROR`, `CANCEL_REQUESTED`, `CANCEL_ACKNOWLEDGED`, and `NEW_SCRIPT`. Run records retain the exact remote enum and a separate normalized local state. Queue elapsed time uses the accepted submission timestamp conservatively; the actual queue-entry time is not exposed. When a configured queue deadline is exceeded, the runtime state becomes `queue_timeout_reached`; this is neither quota exhaustion nor capacity rejection. The Test A GPU run accepted at `04:55:49Z` was still queued at `06:21:32Z`, then Kaggle reported it `RUNNING` at `06:27:39Z`, after roughly 92 minutes waiting despite a 900-second session timeout. This shows that the remote runtime timeout did not bound its queue wait. Queued sessions are excluded from verified execution concurrency but conservatively treated as possibly occupying batch capacity and keep their GPU reservation.

Kaggle CLI 2.2.5 has no `kernels cancel` subcommand. The official SDK exposes `CancelKernelSession`, which requires an integer `kernel_session_id`; version-specific status returns no session ID, and `kernel_id`/version is not a session identity. `kaggle-notebook cancel <run-id>` refreshes the exact version status, checks the configured owner/kernel/version, and persists cancellation intent. Without a UI-verified session identity it records `blocked_identity_unavailable`, sends no request, returns exit code 2, and retains the GPU reservation. If an authenticated Kaggle UI inspection has verified the session ID against the exact notebook/version, pass that ID with `--identity-source authenticated_kaggle_ui --confirm-target owner/kernel@version`; the Runner uses the official SDK and polls the version-specific remote status. A request response or `CANCEL_REQUESTED` is not confirmation. Only `CANCEL_ACKNOWLEDGED`/`CANCELLED` counts as acknowledged cancellation; another terminal state is recorded as terminal without cancellation acknowledgement. An ambiguous dispatched request is never blindly repeated. Do not use kernel deletion as cancellation.

In this execution session, the browser automation connection failed before navigation (`failed to write kernel assets`), so Active Events could not be inspected and the queued attempt's session ID could not be established. The live `cancel` command refreshed run `2b8ca6dc-f96b-4a51-90f3-9e96d45258b8` as `QUEUED` at `2026-11-28T06:21:32.976811Z`, persisted intent, and sent no cancellation request. Kaggle later reported the same version `RUNNING` at `2026-11-28T06:27:39.008633Z` and then `COMPLETE` at `2026-11-28T06:34:49.525402Z`; the Runner recorded the natural queue-to-running transition and did not cancel it. Logs and the expected JSON artifact were retrieved and inspected; the artifact SHA-256 is `30de556e514972bded866fb36517a5d9d4b6c614b41de4018dd04a70dc07c3f1`. The 0.5 GPU device-hour reservation was settled conservatively; the task now has 1.0 device-hour settled and 1.0 unreserved under the 2.0 cap. Live cancellation remains unverified; the cancellation backend is not fully operational until the exact UI session identity can be resolved and a real cancellation reaches authoritative terminal status. Do not submit a replacement while the prior attempt may remain active. Do not use kernel deletion as cancellation.

The user separately confirmed five CPU plus two GPU sessions can coexist. This is stored as an operator-provided observation, not a machine-verified finding. It supplements, but does not alter, machine evidence of five CPU plus one GPU execution overlap. Test B remains unsubmitted and is not reported as run.

When a reliable session identity becomes available, the intended sequence is fresh status check, persist cancellation intent, call the official cancellation operation, and poll until `CANCEL_ACKNOWLEDGED` or another authoritative terminal status. An accepted cancel request is not proof that execution stopped. A race to `RUNNING` normally resumes monitoring. Ambiguous cancellation retains the budget reservation and blocks a replacement. Queue retry allowance is finite (three by default), cumulative across attempts, and does not itself authorize extra submissions; each retry still requires remaining user authorization and budget. The Runner does not autonomously resubmit or poll forever.

## Verified Kaggle behavior

The following observations came from private notebook batch submissions made with Kaggle CLI 2.2.5. They are empirical observations at the listed times, not permanent platform guarantees. The exact sanitized CPU and GPU responses are retained in `tests/fixtures/`; additional context and overlap evidence is in [docs/capacity-observations.md](docs/capacity-observations.md).

| Compute | Observed batch limit | Rejection observed (UTC) | Verified concurrent executions |
| --- | ---: | --- | ---: |
| CPU | 5 sessions | 2026-11-27 16:09:26.767625 | 5 |
| T4x2 GPU | 2 sessions | 2026-11-27 17:03:49.775985 | 2 |

On 2026-11-28, a separate mixed test verified five CPU notebooks plus one T4x2 GPU notebook running simultaneously for `2026-11-28T04:57:54.754130Z`–`2026-11-28T05:03:52.085020Z` (six notebook sessions). Five CPU runs and a second GPU run were accepted, but the second GPU run remained queued. Therefore five CPU plus two GPU overlap is unverified, as are Test B (GPU saturation followed by CPU submission), order effects, and complete independence of the CPU/GPU pools. This is observed coexistence, not proof of a universal seven-session limit.

Kaggle CLI returned exit code `0` for both explicit capacity errors; stdout contained `Kernel push error: Maximum batch CPU session count of 5 reached.` and `Kernel push error: Maximum batch GPU session count of 2 reached.` The classifier only treats the observed messages as explicit capacity rejection. T4x2 has two physical GPUs but consumed one notebook session slot.

Account-wide activity is not fully observable through the installed CLI/SDK. Commit state therefore combines local run records with timestamped observations and is explicitly incomplete. The mixed test shows that CPU and GPU executions can coexist at five CPU plus one GPU; it does not establish simultaneous five-plus-two capacity or independent pools. GPU quota, batch session capacity, and GPU provisioning are separate: a submission can be accepted and remain queued even when the batch limit was not explicitly rejected.

## Limitations and recovery

Kaggle's available interfaces do not provide a definitive account-wide inventory of interactive and batch sessions, nor a transactional submission identifier for correlating an interrupted push. A kernel listing is not proof that a particular attempt executed. Uncertain pushes stay unresolved until reconciled; never submit them again based only on a timeout or generic API error.

`account refresh` can verify authentication and GPU quota while reporting session availability as unavailable or incomplete. A stale or partial snapshot must not be treated as current slot availability. Experiment refresh is read-only with respect to remote execution; it never submits work.

## Offline regression suite

```powershell
$py = 'D:\Miniconda\envs\python_311\python.exe'
$env:PYTHONPATH = 'src'
& $py -m unittest discover -s tests -v
```
