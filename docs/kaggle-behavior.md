# Observed Kaggle behavior and operational limits

These are empirical observations from the project's private notebook tests using Kaggle CLI 2.2.5. Use them as planning evidence, not universal limits or current account status. Read fresh account state before resource decisions.

## Capacity and provisioning

| Observation | Evidence | Planning meaning |
| --- | --- | --- |
| CPU batch limit 5 | Five verified overlapping executions; sixth push explicitly rejected on 2026-11-27. | Plan for up to five CPU sessions subject to current feedback. |
| T4x2 GPU batch limit 2 | Two verified overlapping executions, each detecting two T4 devices; third push explicitly rejected on 2026-11-27. | Plan for up to two T4x2 notebook sessions, not four. |
| Mixed 5 CPU + 1 GPU | Artifact overlap on 2026-11-28 04:57:54.754130Z–05:03:52.085020Z. | Machine-verified six simultaneous executions. |
| Mixed 5 CPU + 2 GPU | Seven submissions accepted; the operator separately confirms coexistence of five CPU and two GPU sessions. | Use for planning; seven-way running overlap not machine-verified in the recorded test. |

The reverse-order mixed test was not submitted. Do not claim complete pool independence, a universal combined maximum, or current available slots. No further capacity probe is necessary simply to plan ordinary research work using these findings.

Observed exact push errors, retained in `tests/fixtures/`:

```text
Kernel push error: Maximum batch CPU session count of 5 reached.
Kernel push error: Maximum batch GPU session count of 2 reached.
```

Both upstream commands returned process exit code 0, with no confirmed version. The current classifier recognizes the CPU/GPU message structure with a numeric limit. Preserve the actual response and scope; generic failures are not capacity evidence.

GPU quota, batch-session acceptance and accelerator provisioning are different. The official interfaces used by this project cannot enumerate reliable account-wide session inventory or currently available slots; local runs omit external/interactive work. Accepted queued sessions may consume capacity and retain budget. Do not count them as actual running overlap. Quota observations are account-level, timestamped, and stale after the documented 15-minute window. They are not exact per-notebook accounting.

## Queue incident and cancellation

The mixed test's second GPU run (`2b8ca6dc-f96b-4a51-90f3-9e96d45258b8`) was accepted around 04:55:49Z on 2026-11-28, remained QUEUED at 06:21:32Z despite a 900-second configured remote timeout, then started naturally. The notebook log reported execution starting at 06:23:30Z; the README at the reviewed baseline recorded a RUNNING status observation at 06:27:39Z and COMPLETE at 06:34:49Z. The operator report gave a slightly different RUNNING observation time (06:27:09Z); both indicate status observation lag, not a precisely measured API latency. The run completed approximately 606 seconds of work, and logs/artifact were inspected and verified. Artifact SHA-256: `30de556e514972bded866fb36517a5d9d4b6c614b41de4018dd04a70dc07c3f1`. No cancel request and no replacement submission occurred. All seven accepted Test A runs eventually completed; only six-way overlap is verified.

The 900-second remote runtime limit did not bound queue waiting. A local queue timeout is a decision point, not a remote terminal state. The installed enum includes QUEUED, RUNNING, COMPLETE, ERROR, CANCEL_REQUESTED, CANCEL_ACKNOWLEDGED and NEW_SCRIPT. The Runner stores raw status and normalized state separately.

Kaggle CLI 2.2.5 has no `kernels cancel` subcommand. Its SDK `CancelKernelSession` needs a numeric `kernel_session_id`; version-specific status does not expose it and kernel ID/version are not session ID. The guarded Runner `cancel` command can record intent and attempt cancellation with a separately verified exact session ID. Without that ID it records a blocker, sends no request, and retains reservations. Remote cancellation has **not** been demonstrated. Browser automation is outside the current workflow. Do not introduce it for routine research, guess IDs, use undocumented editor endpoints as a dependency, or delete a notebook as a cancellation substitute. If still queued beyond the deadline and safe cancellation is unavailable, continue other work/monitor within a finite policy or ask the operator to cancel the exact run; verify remote terminal evidence before replacement.

A cancellation acknowledgement or other authoritative terminal status must be distinguished from a successful request, a UI action, or a timeout. When execution starts before cancellation, ordinarily monitor it. When a request outcome is uncertain, retain the budget reservation and block replacement until reconciliation.

## Other constraints

- Requested public/private metadata is supported; private remains the default. Remote visibility confirmation may be unknown. No live publication or no-run visibility transition is established by this documentation.
- A Kaggle COMPLETE status does not establish technical correctness. Notebook subprocess failures may be swallowed and outputs may be missing or wrong. Validate actual logs, intended environment/resources and content.
- Interrupted pushes may remain uncertain; the CLI has no transactional remote submission ID. A kernel listing is not proof of the exact version. No replacement before reliable reconciliation.
- Historical reports and original CPU/GPU evidence remain in [capacity-observations.md](capacity-observations.md) and the sanitized fixtures. That report is an earlier snapshot; its then-queued run and budget are superseded by the natural completion above. Current quota and occupancy must come from local refreshed state, not from either document.
