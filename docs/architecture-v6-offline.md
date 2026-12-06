# V6 offline controller candidate — not an operational release

This is an incremental, offline-only implementation against the intended V5 main baseline
`0c19a9dd4237762a25e49d3c13aff8699a2f2751`. A Git checkout of that baseline was unavailable in the
implementation environment; the package metadata preimage was verified by GitHub blob SHA.
Existing Runner and objective logic remain untouched. The new `kaggle-agent` entry point is distinct
from `kaggle-notebook`. **Do not use this candidate for real Kaggle jobs.**

## Architecture

`Controller.tick` owns the outer loop; `Dispatcher` owns durable reasoning requests. One tick
performs at most one fixture action or result application. Journal tables store runtime, approval,
intent, reasoning, schedule and event metadata. FixtureDomain is a separately stored simulated
remote/ledger, not a copy of production V5. The real bridge `V5Reader` calls `objective.current` and
`objective.plan` for inspection only. There is no V6 cutover, V5 writes are not intercepted, and
legacy commands retain their V5 authority. Never give a live Codex process access to a real state
root based on this patch.

The controller uses an OS-owned single-writer file lock around fixture execution and a separate
dispatch lock around model calls. SQLite transactions commit intent before fixture mutation;
recovery checks exact recorded operation IDs, never repeats an ambiguous submission, and
conservatively holds submission capacity if unresolved. The OS lock is released on process exit;
the worker heartbeat is informational, not a distributed lease or fencing token. This was tested
on Linux only. No long remote waits occur inside the fixture action lock. Reasoning requests bind
immutable scope, revision, attempt, evidence hash and semantic context rather than global polling
generation. Results are proposals; the fixture independently verifies metric/protocol/version,
600-second duration, two GPUs and artifact hash before applying validation. Completion derives
both fixture DoDs, not a model's success declaration. The simulated planner is deliberately fixed to
two conditions, A and B, with a one-slot default. Its GPU accounting is a simplified fixture, not a
replacement for V5 reservations/settlement. Unknown submissions block further submissions but
independent local preparations can progress.

## Offline smoke test (PowerShell, from repository root)

```powershell
$py = 'D:\Miniconda\envs\python_311\python.exe'
$env:PYTHONPATH = 'src'
& $py -m unittest discover -s tests -p 'test_v6_offline.py' -v
& $py -m kaggle_agent.harness.cli capabilities
$root = Join-Path $env:TEMP ('kaggle-v6-offline-' + [guid]::NewGuid())
& $py -m kaggle_agent.harness.cli --state-root $root init-offline
$proposal = & $py -m kaggle_agent.harness.cli --state-root $root start 'Run two fixture conditions' --id smoke | ConvertFrom-Json
$proposal.preview | ConvertTo-Json -Depth 20
# Review the preview before approving the simulated operation.
& $py -m kaggle_agent.harness.cli --state-root $root approve smoke --preview-hash $proposal.runtime.scope
& $py -m kaggle_agent.harness.cli --state-root $root worker start --max-seconds 1800
& $py -m kaggle_agent.harness.cli --state-root $root status smoke
```

The fixture's fake clock tests complete quickly. The normal CLI uses a real clock and backoff,
so the worker may need several minutes; stop it in another shell with `worker stop`, or interrupt
with Ctrl+C and restart using the same root. `pause` prevents new fixture actions; `resume` does
not cancel or authorize new scope. `inspect ID --read-only` and `report ID` show stored state and
freshly derived fixture progress. If completed evidence later changes, status exposes an effective
blocker; a manual `tick` re-evaluates the stored state. The worker normally excludes completed
objectives. Commands write only the dedicated fixture root, except `v5-inspect`, which is intended
as local read-only V5 access and has not been executed against the real package here:

```powershell
& $py -m kaggle_agent.harness.cli --state-root (Join-Path (Get-Location) '.kaggle-agent') v5-inspect OBJECTIVE
```

## Remaining release gates

- Native V5 tests and real V5 bridge execution; integrate real deterministic prepare/observe/collect,
  configurable V5 capacity, typed outcomes, preflight receipts, and verified exact-version queue
  reconciliation. V5 `plan` currently uses 2 GPU/5 CPU local slots and emits `RECONCILE_ATTEMPT` on
  queue timeout; the fake planner does not patch these branches.
- Install/pin Codex, verify exec JSONL/result schema, timeout, interrupt and resume. Exec and App
  Server adapters are disabled; the fake is the only working adapter. No paid API invocation.
- Windows restricted identity, ACL/secret access probes and authenticated worker IPC. The current
  receipt identity is an offline operator label, not proof of cross-identity authentication. Scoped
  file reads enforce path/hash/size, but do not yet implement secret redaction or race-safe exports.
- V5 migration preview/import and legacy mutation guard, source/code receipts, real budget and
  scientific evidence integration, technical repair/cancellation, actual model planning, Harbor
  tasks and comparative benchmark. No claim of production readiness or measured model efficiency.

## Migration and rollback boundary

No migration is performed. Do not initialize a fixture in a V5 root, and do not copy real operational
state into fixture files. Preserve and back up the V5 ledger, revisions, outputs, and account-state;
this patch must not migrate historical text approvals. For this offline candidate, rollback means stop
the offline worker, retain or remove the disposable fixture root as desired, then reverse the patch.
The future operational cutover requires an independently tested read-only migration preview,
reconciliation of outstanding submissions, explicit new receipts, and prevention of concurrent legacy
writers before enabling any actual mutation.
