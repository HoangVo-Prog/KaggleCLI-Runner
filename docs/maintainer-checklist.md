# Maintainer checklist — before declaring agent readiness

**V5 candidate:** for registered objectives, use [objective orchestration](objective-v5.md). The legacy manual workflow and primitive reference below apply to unregistered work; the V5 contract supersedes their manual inventory and scheduling instructions. Verify the candidate on the canonical Windows environment before operational use.

This is a development checklist, not mandatory reading for routine notebook execution. The workflow design deliberately uses the current CLI; it adds no new orchestration engine, remote capability, or state backend. Apply minimal code changes only for demonstrated gaps. Do not report readiness based on documentation alone.

## Implementation verification

Review these concrete gaps against the current source and add focused regressions where needed:

1. **Cross-attempt duplicate prevention.** `prepare_experiment()` currently derives a kernel slug from a name (truncated to 50 characters); `submit()` primarily guards the selected run ID. Prove that an older submitting, uncertain, queued, running or cancellation-uncertain sibling (same experiment or kernel) cannot be bypassed by preparing a new run, by a name collision, or by competing local processes. Reject unsafe target reuse before push with an appropriate lock/check; preserve independent concurrency. Do not infer terminal state from missing observations. Verify prepared notebook/settings have not drifted before submission.
2. **Objective completeness.** The manifest is an agent-maintained inventory; `progress` accepts explicit TOML paths and does not discover it. Verify Codex passes all required configs and checks all attempts before claiming both phases complete. Prefer the existing CLI; add only a small manifest-reading helper if real usability evidence requires it, not another status ledger. Ensure local state survives session reset.
3. **Evidence and completion.** Current projections accept execution-start artifact timestamps and use latest attempt validation. Test that unrelated/stale artifacts, empty log observations, missing outputs, or an unresolved older attempt cannot be used to claim completion. Validate actual run/condition identity and check files when needed. Keep user/Codex technical attestation distinct from automatic checks. Test commands' actual result/exit contracts, including exit-zero upstream errors. Avoid changing command interfaces unnecessarily.
4. **Budget and identity.** Experiment identity is currently based on absolute config path. Test cumulative budget/retry preservation for corrected attempts and no accidental reauthorization from relocation, stale prepared copies or duplicate concurrent submissions. Keep conservative device-hour accounting separate from observed quota-hours. Validate recovery envelope and do not manufacture an authorization.
5. **Queue recovery.** Verify detection, durable deadline, exact-target checks, terminal settlement and no replacement before resolution. Autonomous remote cancellation remains unavailable without verified session identity; do not expand browser automation or claim live support. A naturally started queued run is not a cancellation success.

## Repository hygiene (local migration, not a blind delete)

The reviewed public Git tree contains historical probe notebooks and experiment TOMLs with generated runtime blocks, run IDs and absolute Windows paths, while detailed records are ignored. These are not clean starter inputs. The workflow patch intentionally leaves existing files/paths untouched so active or historical evidence and path-based identities are not broken.

- Inspect `git ls-files` and the actual ignored state. Keep `.env`, account state, all unresolved run records, original research inputs and outputs needed for recovery. Back up the objective/attempt data before any move.
- New work goes in `.kaggle-agent/objectives/`. Only settings-only reusable examples belong in Git. Do not copy a historical `[runtime]` section. Ignore patterns do not untrack files already committed.
- After confirming the legacy files are only generated probes and no active recovery depends on their tracked status, remove those specific paths from the Git index (`git rm --cached -- <exact-path>`), retaining local bytes and stable experiment paths. Review dependencies from old tests/docs before removing tracked notebooks; preserve the small fixtures and any representative reusable smoke examples. Do not run a blanket `git clean`, delete `.kaggle-agent/`, move an active config, or rewrite public Git history. If older commits contained secrets, handle credential rotation/history separately; this patch does not audit or erase history.
- If completed artifacts are removed with approval, preserve sanitized manifests and update their availability accurately. Do not represent archived bytes as currently retrievable. Keep documentation of empirical limits, not redundant probe outputs or stale quota snapshots in the normal workflow.
- Run the full offline suite in the canonical Windows environment, inspect `git diff --check` and `git status`, and report what changed versus what was retained. Do not start live capacity or publication tests solely for cleanup.

## Clean-room acceptance test

Open a fresh Codex session at the repository root, with only AGENTS.md, the linked docs and actual local state. Provide a natural-language request such as the README IRRA two-dataset example; do not give a long step-by-step command prompt.

Before live execution, verify Codex independently resolves the source revision, two scientific conditions, correct attachment(s), environment/internet requirements, output contract, runtime and per-experiment budget estimates; creates a complete objective manifest and two independent configs; requests only missing material authorization. Do not submit without authorization. Prefer a planning-only rehearsal first; the actual 60-epoch research run may be expensive.

After an explicitly authorized live task, the acceptance criteria are:

- Two distinct variants and confirmed remote identities, with original protocol preserved and actual dataset/device evidence. Concurrent execution where resources permit, or honest queued/blocked state.
- Phase 1 evidence for both required conditions; neither accepted nor queued alone counts. State can be resumed from a new session without duplicating either attempt.
- Phase 2 evidence for both: successful final attempts, inspected logs, intended environment/resources and actual training outputs. If a correctable failure happens, correct the variant and rerun only the failed condition under the same cumulative budget. Do not inject a live failure or spend extra GPU solely to force one without authorization; use an offline regression if no real failure occurs.
- Explicit budget accounting, unresolved blockers, and results for the full objective. No false success if any condition is incomplete.

Document actual results and remaining limitations. A fresh-session planning rehearsal is not proof of live orchestration, and the documentation patch itself does not demonstrate execution, cancellation, or source-code recovery.
