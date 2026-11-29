# Research execution workflow

**V5 candidate:** for registered objectives, use [objective orchestration](objective-v5.md). The legacy manual workflow and primitive reference below apply to unregistered work; the V5 contract supersedes their manual inventory and scheduling instructions. Verify the candidate on the canonical Windows environment before operational use.

This is the operational playbook for Codex. It uses the current Runner CLI; it is not a second orchestration engine or a list of new commands to implement. Consult [AGENTS.md](../AGENTS.md) for binding completion and authorization rules, [CLI reference](cli-reference.md) for syntax, and [Kaggle behavior](kaggle-behavior.md) for platform limitations.

## 1. Start or resume the objective

Take a natural-language request, a local notebook or GitHub notebook URL, and the desired experiment conditions. Do not ask the user to generate configurations. First look for an existing objective with the same intent; if it exists, inspect its manifest and all attempt records before creating anything. Do not start another task merely because the conversation was reset.

For a new objective, inspect the actual notebook, relevant source code, README/dependencies, training/evaluation arguments and resource references. Identify the required experimental conditions and the outputs that demonstrate successful execution. Resolve essential ambiguity (which dataset, research protocol or resource authorization), not routine implementation choices. A request for an estimate is not permission to submit GPU work.

Persist a small objective manifest at `.kaggle-agent/objectives/<objective-id>/objective.toml` before the first submission. The objective ID must be stable and unique. The manifest is an agent-maintained plan, **not a Runner CLI input or a second runtime ledger**. It records:

- User objective and all required experiment configurations (paths relative to the manifest, in a complete, non-empty list); record dependencies if applicable.
- Source notebook/repository URL or original local path, resolved commit or snapshot/hash, and intended scientific settings. Keep the original source unchanged. For external repositories, pin the actual code revision used by remote execution, not just the notebook download.
- Authorized compute/accelerator, per-experiment and optional cumulative task GPU budgets, internet, visibility, runtime and attempt/retry constraints, and the evidence of user approval. Record pending authorizations explicitly; never treat an unset value as unlimited.
- Any essential validation criteria not expressible as expected output filenames, such as the required dataset split, epochs and final metric/checkpoint semantics.

Use the generic contract example in [the V5 objective reference](objective-v5.md) as a structural guide. Create objective-specific manifests, notebooks and configs under the ignored objective directory. Update the manifest when the user changes scope/authorization and preserve that change in a dated note or revision. Never drop a required experiment merely to obtain a green progress report. Do not put live statuses in the manifest; derive them from experiment and run evidence.

Suggested machine-local layout (already covered by the `.kaggle-agent/` ignore rule):

```text
.kaggle-agent/
  account-state.json
  objectives/<objective-id>/
    objective.toml
    source/                 # original notebook or pinned source snapshot/reference
    notebooks/              # editable per-condition notebook variants
    experiments/            # one stable TOML per condition, with generated runtime
    report.md               # optional milestone/final report, not authoritative state
  runs/<run-id>.json         # authoritative attempt evidence
  work/<run-id>/             # prepared execution copy and Kaggle metadata
  outputs/<run-id>/          # downloaded version-specific logs and artifacts
```

Keep the experiment TOML at the same absolute path across retries and resumes for predictable runtime projections. The Runner keeps condition identity by its unique experiment name and adopts matching legacy path identities from existing run records after relocation. Do not rename, copy or move an experiment to evade a budget, retry limit or unresolved attempt. Back up the ignored objective and run evidence together; a Git checkout is not an execution backup. See the [maintainer checklist](maintainer-checklist.md) before migrating older paths.

## 2. Inspect and prepare experiment variants

For each independent research condition, create one editable notebook variant and one TOML. Use unique experiment names (and therefore unique Kaggle kernel slugs) across objectives and conditions. The current CLI normalizes and truncates names to 50 characters; check the actual derived kernel reference, including against existing local runs and remote notebooks. Keep distinct variants distinct. Never target an unrelated existing kernel. Use the same experiment TOML and kernel for authorized replacement attempts only after the old attempt is conclusively inactive.

Preflight the notebook before spending remote resources:

- Identify runtime dependencies, source checkout, external downloads, framework/CUDA expectations, GPU usage, dataset/model paths and actual arguments. Attach full Kaggle dataset/model URLs in TOML. Distinguish a Kaggle resource attachment from the logical dataset selected inside the notebook. Verify intended files inside the remote environment as well as attachment access at prepare time.
- Inspect subprocesses, shell commands and notebook cell error handling. Use fail-fast execution (`subprocess.run(..., check=True)` in Python or equivalent); shell magic that prints a failure without raising is not sufficient. Preserve actual scientific settings, including seeds, data splits, losses, epochs, batch size, and evaluation protocol. Do not silently change the experiment to fit an estimated timeout.
- Match dependencies to the Kaggle runtime. Check package installation, import and device compatibility, explicit internet authorization, model access, and the effective training device(s). Two attached T4 devices do not establish that the training code uses both. Do not enable DDP or alter effective batch size without checking scientific implications and authorization.
- Determine expected outputs before submission. Write required artifacts under `/kaggle/working` with identifiable, stable relative paths or a checked manifest. Include useful execution evidence (condition/variant, source revision, actual dataset, device, start/end timestamps, success and required output identities). Emit success only after the intended workload and output checks succeed. Do not create a fake success marker, hide exceptions or treat an empty output list as adequate for a research result.
- Use cheap local syntax/structure checks and available static checks. A separate CPU/GPU smoke run is optional, only when justified and within the user's authorization. Local Windows is not the Kaggle Linux runtime; do not claim local checks establish remote compatibility.

Create the TOML using the [actual schema](cli-reference.md#experiment-toml). Use paths relative to the TOML, not the working directory. Keep the user's source notebook and each immutable prepared attempt copy. Codex edits the per-condition variant for recovery; it does not overwrite historical attempt copies.

## 3. Authorize and plan resources

Run commands from the Runner repository root using the canonical interpreter. Refresh account quota and inspect local occupancy; check earlier active/uncertain attempts and current limits. An account refresh may be partial while authentication and quota are valid. Treat missing or stale observations as unknown, not zero. Use 5 CPU and 2 T4x2 sessions as observed planning limits; the operator confirms coexistence, but external occupancy and provisioning are unknown.

Estimate runtime for each experiment using relevant evidence (previous comparable runs, model/dataset size, epoch throughput if known). Distinguish the full scientific workload from the per-attempt remote runtime limit. Report uncertainty when runtime is not established. Choose an authorized runtime limit large enough to execute the intended workload, with startup and output margin. Do not cut epochs or modify methodology to satisfy an arbitrary estimate.

Budget GPU work in **device-hours** under the current implementation. For T4x2, one session reserves `2 * runtime_limit_seconds / 3600`. A two-hour limit reserves four device-hours per attempt; a second full attempt requires another four unless previous reservation was safely released. The current Runner settles terminal attempts at the full bound, not measured notebook usage. Keep account Kaggle quota-hours separate. If a task-wide cap is authorized, register it once with `account task-budget set`, and configure each experiment's cap and task ID. Plan sufficient room for authorized corrections; do not auto-increase a budget or reset it after failure or quota reset. If only a named task cap is inherited, record that allocation explicitly in the manifest.

Schedule independent ready experiments together when budget and observed capacity permit; do not default to one GPU merely because account-wide slots cannot be enumerated. Count queued, submitting, running and uncertain sessions conservatively for planning, but not as verified running concurrency. Capacity rejection is feedback, not an invitation to spin. If budget/authorization is missing, present one concise consolidated request (per-experiment estimates, shared cap if needed, internet or other material permission) and continue non-consuming preparation where useful.

## 4. Prepare and submit safely

For the concrete examples below, `$py` is the canonical interpreter and `$a`, `$b` are the full paths to the two objective experiment TOMLs. Replace placeholders with actual values. Inspect `account refresh`, `account commits`, `runs`, and the JSON evidence before making submission decisions. These commands may report incomplete data; read the actual fields.

```powershell
$py = 'D:\Miniconda\envs\python_311\python.exe'
& $py -m kaggle_agent.cli account refresh
& $py -m kaggle_agent.cli account commits
& $py -m kaggle_agent.cli runs
& $py -m kaggle_agent.cli experiment show $a
& $py -m kaggle_agent.cli experiment show $b
& $py -m kaggle_agent.cli prepare-experiment $a
& $py -m kaggle_agent.cli prepare-experiment $b
```

Use the returned run IDs; inspect each prepared record and `kernel-metadata.json` in its `workdir`. Confirm the notebook hash, exact variant, unique kernel, compute, requested visibility, internet, resource references and runtime limit. Review all sibling attempts for the experiment **and kernel**, including older records, before preparing or submitting. The CLI's single-run state check is not a complete experiment/kernel concurrency lock; serialize submission decisions for the same target and do not permit competing operators for that target. A prepared sibling is not an authorization to push it. Do not submit a stale prepared copy after changing settings/source; prepare a traceable replacement only when safe. For GPU runs use:

```powershell
& $py -m kaggle_agent.cli budget check $runA
& $py -m kaggle_agent.cli budget check $runB
& $py -m kaggle_agent.cli submit $runA
# Inspect the actual response, refresh occupancy/quota and budget decision as needed.
# If independent and permitted, submit the next run without waiting for A to finish.
& $py -m kaggle_agent.cli budget check $runB
& $py -m kaggle_agent.cli submit $runB
```

Do not execute the second push mechanically if a scope/budget or unresolved-target check fails. `submit` persists intent and GPU reservation before the remote call. Interpret the returned run record and remote evidence:

| Outcome | Action |
| --- | --- |
| Accepted with confirmed version | Track that exact owner/kernel/version; observe status. Acceptance alone is not RUNNING. |
| Explicit CPU/GPU capacity rejection | Preserve error and rejection evidence; update capacity view; wait for a relevant change, then prepare a new authorized attempt if appropriate. Do not retry the rejected run ID. |
| Uncertain / submitting / missing confirmed version | Preserve reservation and record; run `reconcile` and investigate actual evidence. Do not create another remote attempt for the same experiment/kernel. |
| Local budget/config/resource failure before push | Diagnose and correct within authorization. Do not treat a local failure as a remote capacity rejection. |

Process exit 0 is not proof of acceptance, even for the Runner's JSON-printing commands. The observed upstream capacity errors also returned 0. Never adopt a version based solely on a matching notebook title/listing or latest version number.

## 5. Monitor all experiments; establish Phase 1

Use a fair monitoring loop controlled by Codex, not a new background scheduler. While the session is active, poll relevant runs at a reasonable bounded cadence (for example 30–60 seconds, slower for prolonged queues or long training; adjust to evidence and local tool timeouts). Do not block indefinitely in `logs --follow` while other experiments need attention. Save progress before an interruption; Codex is not guaranteed to keep running after its session ends.

```powershell
& $py -m kaggle_agent.cli status $runA
& $py -m kaggle_agent.cli status $runB
& $py -m kaggle_agent.cli logs $runA --timeout 120
& $py -m kaggle_agent.cli progress $a $b
```

A one-shot log read may be empty during execution; use a bounded follow stream when useful or retry retrieval. Read the actual logs, not just the command exit status. Check training progress and early errors as they appear. Fill freed slots with independent ready work within budget. Do not postpone correction of a known technical failure until all experiments start.

Phase 1 is established when each required condition has verified RUNNING evidence for a confirmed version, or trustworthy downloaded execution evidence with start time and matching identity. A short completed run may establish execution through its artifact even if a status poll missed RUNNING. Do not count a generic JSON timestamp without checking its origin and condition. For two independent GPU experiments with available capacity, aim for both RUNNING concurrently; with more experiments than slots, successive verified starts satisfy the milestone. Historical establishment does not hide a currently failed or blocked replacement. Report the current state alongside milestone evidence. `progress` must receive **all** manifest experiment paths, including blocked, failed and not-yet-submitted conditions.

## 6. Queue timeout and capacity handling

Use `queue_timeout_seconds` if set, otherwise the configured `runtime_limit_seconds`. Queue elapsed time is based conservatively on acceptance when actual queue entry is unknown. This is a local waiting deadline, not a server cancellation. A queued notebook may occupy a slot and retain its GPU budget reservation. Do not count it as running or infer quota exhaustion from delay.

When a deadline expires, refresh the exact attempt and inspect fresh execution/log evidence where available (status can lag). If it has started or completed, monitor or collect instead of cancelling. If it remains queued, the current cancellation primitive can proceed only with a genuinely verified matching session ID; autonomous discovery/cancellation has **not** been demonstrated. Do not add browser automation as a routine research-task dependency. Use the guarded `cancel` command only as described in [CLI reference](cli-reference.md#cancellation-and-reconciliation), within the user's authorization. Without verified identity, record the blocker, retain reservation, continue other safe work and either keep observing with a finite monitoring policy or request operator cancellation of that exact notebook/version in Kaggle UI. Refresh the remote state afterward. Never use kernel deletion, guess an ID, or start a replacement on the strength of a timeout/button click alone.

Only after reliable terminal evidence, settle budget according to the actual implementation and recheck quota, capacity, retry allowance and overall authorization. If a replacement is warranted, use a new attempt under the same experiment, with a recovery note and modest backoff. Default queue recovery allowance is three; it is not permission for unlimited submissions. Cancellation uncertainty blocks replacement, not unrelated safe work. A naturally started queued attempt is not cancellation/retry success. If repeated queues or lack of safe cancellation block completion, report the objective as blocked rather than repeatedly spending resources.

## 7. Recover technical failures and finish Phase 2

Treat each terminal or abnormal execution as a diagnostic event, not the end of the objective. Retrieve logs for the exact confirmed version even on ERROR. Classify the cause using evidence:

| Failure class | Recovery |
| --- | --- |
| Syntax/runtime/import/dependency, CUDA/environment, data/model path, output generation | Inspect source, identify root cause, minimally correct the variant or setup, run cheap checks, prepare a new attempt and rerun within existing authorization. |
| OOM or training incompatibility | Prefer semantics-preserving technical fixes; ask before changing effective batch size, data, loss, epochs, distributed protocol or other material scientific settings. |
| Queue/provisioning or explicit capacity rejection | Follow section 6; do not rewrite notebook code without evidence of a code problem. |
| Transient status/log/download failure | Retry observation/retrieval of the same confirmed version with bounded backoff. Do not rerun compute for a download failure. |
| Unknown submission or cancellation | Reconcile safely; do not create a potentially duplicate attempt. |
| Budget/authorization exhausted or persistent blocker | Stop affected resource-consuming operations; record evidence, remaining allowance and requested decision. Continue unrelated authorized work where possible. |

A correction must retain the same objective and experiment identity, original research condition, previous attempt evidence and cumulative budget. Before recovery verify the old attempt is terminal, including any competing older attempt; inspect authorization and remaining budget again. Edit the editable variant, not the historical work copy. Record the diagnosis, minimal change, checks, and prior run ID. Use `prepare-experiment <same-config> --recovery-note "..."`, inspect the new copy, check budget and submit the new run ID. Do not rerun indefinitely: respect explicit attempt/retry limits and stop on persistent or non-improving failure; if no such bound was agreed, establish a finite recovery envelope before repeated spend. Routine technical fixes within the agreed envelope do not require a separate permission prompt.

For each final attempt, refresh exact status, retrieve logs and outputs, then inspect actual content. A COMPLETE status can coexist with a swallowed subprocess error, missing artifacts, wrong dataset, wrong device or incomplete training. Check the intended environment and resource access, verify the expected files (names, sizes and hashes), confirm scientific condition and output identity, and check logs for relevant unresolved failures. Do not flag benign warnings or unfavorable scientific results as execution failures. Do not falsely attest that files/logs were inspected.

```powershell
& $py -m kaggle_agent.cli status $runA
& $py -m kaggle_agent.cli logs $runA
& $py -m kaggle_agent.cli output $runA
# Read logs and required output contents before recording success.
& $py -m kaggle_agent.cli validate $runA --outcome success `
  --logs-inspected --outputs-inspected --environment-verified --resources-accessible `
  --notes 'Actual evidence-based assessment of dataset, environment and outputs'
& $py -m kaggle_agent.cli progress $a $b --refresh
```

The validation flags are Codex's attestation, not automated scientific validation. Use `--resources-accessible` when configured attachments were verified remotely; otherwise omit when not applicable. Use `validate --outcome failure --notes ... --unresolved-error ...` for a confirmed attempt with unresolved diagnostics when the command can record them. If validation cannot be recorded because an API is unavailable, preserve evidence and report the blocker, not success. Retrieve outputs before validation even when no filenames are configured; the current progress projection requires an output observation. For actual research, require meaningful outputs and inspect them, not just any file.

Phase 2 requires every manifest condition's final attempt to be COMPLETE and technically validated, logs and outputs inspected, and no older uncertain/active competing attempt or unresolved technical issue. Verify actual files are still present when needed for the objective, even if an older manifest says they were archived. Do not rely solely on the latest projected `phase2_status` or exit code: the current `progress` is an aggregate of supplied configs and latest-attempt projections, not proof of the full objective or absence of competing attempts. Once a failed attempt has been corrected successfully, retain its history but do not treat its resolved failure as an outstanding error.

## 8. Worked example: IRRA on CUHK-PEDES and ICFG-PEDES

Input: [baseline notebook](https://github.com/HoangVo-Prog/tbps/blob/main/irra/notebooks/kaggle_baseline.ipynb), two datasets, T4x2, original protocol. The current notebook was reviewed at blob `cbe9a2c93e475eff78998499e9c9843263d45b0c`; inspect the requested revision again before real execution.

1. Resolve the repository commit and save the source notebook. The notebook currently clones `tbps`, installs `uv` and dependencies, then invokes `irra/train.py` with dataset selection, image augmentation, batch size 64, `itc` loss and 60 epochs. Preserve these unless the user explicitly requests a different scientific condition. Pin the remote checkout to the resolved commit and inspect the actual dependency and model-loading code; internet is necessary for the existing clone/install path unless a separately approved offline setup is used.
2. Create two editable variants, one selecting `CUHK-PEDES`, one `ICFG-PEDES`. Both may attach `https://www.kaggle.com/datasets/hoanggv/tbps-benchmark`; the training code's logical dataset selector determines which condition runs. Verify the actual mounted directory and expected dataset contents in Kaggle. Do not substitute a similarly named resource. Check that shell variable interpolation and working directory are correct; make failed git/install/training subprocesses fail the notebook.
3. Read `irra/train.py` and its argument/dependency code. It uses CUDA and checks `WORLD_SIZE` for distributed training; a plain `python irra/train.py` is not proof of using two GPUs. Record actual GPU utilization/configuration and preserve the original scientific protocol. If two-device training requires a material launch/protocol change, clarify before making it. Do not claim two GPUs were used simply because T4x2 was provisioned.
4. Determine real output names from training/evaluation code. `--output_dir` currently defaults to `logs`, with dataset/timestamp subdirectories. Make the required logs, metrics and checkpoint outputs retrievable from `/kaggle/working` without altering scientific results. Use a stable checked manifest if dynamic filenames are unavoidable; inspect every referenced required artifact. Do not assume `metrics.json` exists in the original notebook. An optional wrapper result file can include actual condition, source revision, run start/end and validated output paths, but only write success after training and output checks pass.
5. Build the two stable experiment configs and objective manifest using the generic V5 contract as a structural guide. Estimate separate runtime and cumulative GPU budgets; get authorization for the proposed spend, internet and any material changes before submitting. Prepare and submit both, subject to available budgets and actual capacity. If one queues, keep monitoring the other; if one fails technically, fix that condition and rerun it without restarting the successful condition.
6. Phase 1: verify execution establishment for both. Phase 2: both final attempts completed, logs inspected for real training completion/expected epochs and environment, dataset condition verified, required metrics/checkpoints retrieved and inspected, corrections resolved. Compare results only after these checks. Do not report the comparison as complete if either condition is blocked.

This is an operational walkthrough, not evidence that IRRA has already been executed successfully by this Runner.

## 9. Closeout and continuation

Report a per-condition table: name, run ID/kernel/version, current status, Phase 1 evidence, Phase 2 validation, output/log paths, corrections and remaining blockers. Include total authorized/settled/reserved/unreserved device-hours and fresh account quota separately. If the task is incomplete, report exactly which condition remains and what is needed. Keep a compact report under the objective directory if useful. Do not remove downloaded research outputs before the user has received them or approved archiving.

For a new Codex session: read the objective manifest, resolve every listed config, run `runs`, inspect *all* corresponding attempts and other potentially conflicting kernel records, refresh quota and remote status as appropriate, reconcile uncertainties and continue from the saved evidence. Use `progress` over the entire manifest, not only convenient configs. Never restart a successful condition simply because context was reset. Local state is required; if it has been lost or moved, stop and reconcile rather than claiming a clean slate.
