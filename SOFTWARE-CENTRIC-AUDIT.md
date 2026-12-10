# KaggleCLI-Runner — Software-Centric Audit

**Audit date:** 2026-12-10  
**Remote baseline:** `HoangVo-Prog/KaggleCLI-Runner`, `main`, `1c38ee881d6e101a90d2c6a7bb49a867a7aa32df`  
**Scope:** read-only source inspection and cleanup assessment; no implementation or live execution authorized.  
**Evidence level:** static remote-source audit; native Windows acceptance not executed.  
**Decision:** CONDITIONAL GO for the proposed cleanup direction; NO-GO for release certification or immediate unconditional deletion.

## A. Executive summary

The repository already contains a substantially independent, foreground execution manager. The new `kaggle_runner` package does not need the historical objective engine, Codex harness, workers, contracts, TOML experiments or conversation state in the inspected production call paths. It has its own input preparation, account-bound SDK transport, SQLite ledger, execution engine and CLI. The proposed cleanup does not require a new architecture or a rewrite of those components.

The two separate resource pools are implemented as account/compute-scoped rows, with limits of five CPU and two GPU by default. Occupancy is computed from persisted run phases, rather than a separate mutable counter. Reserve, claim, settle and observe use short SQLite transactions; remote calls occur outside them. The seven-process acceptance test uses a barrier at the injected adapter's `push` boundary and asserts simultaneous holds, unique process/run identities and overflow rejection. This is a meaningful concurrency test, not a sequential count test. It does not yet demonstrate seven overlapping production HTTP `SaveKernel` calls, provider acceptance or simultaneous hardware execution.

The principal remaining risks are incomplete provider backoff, error handling on corrupted snapshots or malformed reconciliation replies, untested crash windows, and insufficient transport-level concurrency proof. There are also narrower report and retrieval shortcomings. These issues are in the new package, not a reason to keep the old agent system. Retain reusable regression cases and empirical provider knowledge; remove the old execution application after those cases are independently covered.

**Important scope restriction:** the actual local Windows working tree, uncommitted changes, installed pinned SDK and native test results are unavailable. GitHub's remote tree was inspected at the pinned commit instead. No offline test pass or live validation is claimed. Legacy test and harness inventories are based on source/import/test-symbol inspection; detailed assertion review is concentrated on Runner tests, not an exhaustive semantic review of every historical function. All removal classifications below are proposed, not performed.

## B. Repository baseline

| Item | Observation |
|---|---|
| Remote | [HoangVo-Prog/KaggleCLI-Runner](https://github.com/HoangVo-Prog/KaggleCLI-Runner) |
| Remote default/listed branch | `main`; GitHub branch listing returned only `main` |
| Pinned commit | [`1c38ee881d6e101a90d2c6a7bb49a867a7aa32df`](https://github.com/HoangVo-Prog/KaggleCLI-Runner/tree/1c38ee881d6e101a90d2c6a7bb49a867a7aa32df) |
| Inventory | Complete non-truncated recursive remote tree; 57 tracked blobs (see H) |
| Actual local root, branch, SHA, status, untracked changes | Unknown; not a local checkout |
| Audit environment | `/opt/pyvenv/bin/python`, Python 3.13.5, Linux x86-64 |
| Intended environment | Native Windows PowerShell, `D:\Miniconda\envs\python_311\python.exe`; unavailable here |
| Installed audit-environment dependencies | `requests 2.32.5`, `python-dotenv 1.2.2`, `setuptools 82.0.1`; `kaggle` and `kagglesdk` absent |
| Declared requirements | Python >=3.11; `python-dotenv>=1.0`, `kaggle==2.2.5`, `kagglesdk==0.1.38`; build `setuptools>=68` |
| Package metadata | `kaggle-notebook-agent`, version 0.1.0 |
| Entry points | `kgr = kaggle_runner.cli:main`; `kaggle-notebook = kaggle_agent.cli:main`; `kaggle-agent = kaggle_agent.harness.cli:main` |
| Changes | No remote or local repository mutation, installation, credential read, Kaggle call, commit or push; only this downloadable report created |

Evidence: GitHub repository metadata, branch listing and recursive tree at the pinned SHA; `pyproject.toml:1–18`. Direct `git ls-remote https://github.com/HoangVo-Prog/KaggleCLI-Runner.git HEAD refs/heads/main refs/heads/codex` failed with `Could not resolve host: github.com`. `git rev-parse --show-toplevel` returned not a Git repository. Read-only GitHub access supplied source files despite the clone blocker. No local changes can be inferred from remote data. Source references throughout are path and line numbers at the pinned commit; use the linked commit to reproduce them. The historical provider documentation is repository evidence, not independent verification of the currently installed client or current Kaggle availability.

## C. Actual implementation architecture

```text
kgr / python -m kaggle_runner
  cli.py (parse, dispatch, JSON/human view, exit codes)
      |-- inputs.py -> errors.py (offline preparation)
      |-- store.py  -> errors.py (SQLite, state root, OS locks)
      `-- operations.py / Engine
            |-- inputs.py (manifest)
            |-- injected Store interface
            `-- kaggle.py / Adapter (lazy online construction)
                  |-- requests.Session / explicit bearer transport
                  `-- kagglesdk generated services and request types

Legacy: kaggle-notebook -> kaggle_agent.cli <-> account_state
                                    `-> objective
        kaggle-agent -> harness.cli -> controller/dispatcher/
                         worker/contracts/context/policy/journal/fixture/
                         codex_adapter/tools/v5

Shared today: package distribution, root README, dependency declarations,
             historical docs/fixtures and unittest discovery.
No inspected production import or subprocess edge from Runner to legacy.
```

| Module | Actual responsibility and evidence |
|---|---|
| `__init__.py`, `__main__.py` | Non-authenticating import; module entry delegates to CLI. |
| `cli.py` | `build_parser` 22–75; `handle` 127–236; `run_view` 94–106; `main` 276–295. Sole-account orchestration and projections. |
| `inputs.py` | `_refs` 19–33; `_python_notebook` 36–64; `prepare` 75–106; `manifest` 109–111. Validate, preserve input bytes, SHA-256 and fingerprint. |
| `store.py` | Schema 24–56; installation 104–154; account 161–186; reserve/claim/settle 266–344; observe 346–363; report 370–390; recovery 396–466. No SDK or remote calls. |
| `operations.py` | `dispatch_guard` 18–33; snapshot 36–50; `Engine` 53 onward. Submission 92–148; refresh 156–215; retrieval 217–237; recovery 239–262. |
| `kaggle.py` | Receipt classifier 34–75; transport 78–122; source serialization 125–140; adapter 187–384. Explicit owner/token, pinned origin, versioned reads and downloads. |
| `errors.py` | Shared `RunnerError` for safe reason and exit code. |

### Execution flow

1. `validate` or `submit` calls `inputs.prepare`: input bytes and metadata are validated without importing user code. `validate` returns before opening the ledger.
2. CLI opens `%LOCALAPPDATA%/KaggleCLI-Runner`; `Store` validates the installation marker and SQLite identity. The selected account is the sole registered row. Keyed replay is checked locally before authentication.
3. `Engine.submit` verifies the configured principal, refreshes outstanding rows in the requested compute pool, generates a unique run ID and slug, creates an account/run-specific directory and acquires a per-run Windows lock.
4. It stages only `work.py`/`work.ipynb` and `kernel-metadata.json`, reserves a slot transactionally, verifies source hash and manifest, and claims the run (`DISPATCHING`). Reservation and claim commit before the remote call.
5. `Adapter.push` constructs the generated `ApiSaveKernelRequest`, uses the already verified bearer, sends once to the pinned endpoint, and classifies the response. Store commits `TRACKED`, `REJECTED` or `UNCERTAIN`; the lock is released. An uncertain send holds capacity and blocks an identical unresolved intent.
6. Foreground reads reconcile active holds by exact version or targeted unique slug/code/settings matching. `COMPLETE`/`ERROR` release a hold exactly once by phase transition; unknown/queued/cancellation acknowledgement remain held. Logs and outputs use the known version. Report reads counts, recent rows and both pools within one transaction.

No background service, LLM, account rotation, remote historical kernel scan or mandatory normal-submit quota query was found. Unkeyed identical accepted jobs may represent new intents; this is intentional. `Store.put_snapshot`/`sender_lock` and `Engine._snapshot`/`dispatch_guard` partly duplicate responsibility, but the lock location is the same account/run directory.

## D. Design compliance matrix

Status uses the requested vocabulary. Because tests were not executed, no requirement is labeled VERIFIED OFFLINE. A listed test is source evidence, not a passing result. References abbreviated I=inputs.py, S=store.py, O=operations.py, K=kaggle.py, C=cli.py; all under `src/kaggle_runner/`.

| Requirement | Implementation evidence | Test evidence (inspected) | Status | Remaining issue |
|---|---|---|---|---|
| `.py`, `.ipynb`, no local execution | I:36–106 | inputs:20,39,57 | IMPLEMENTED BUT UNVERIFIED | Notebook structural checks are intentionally partial, allow magics; not full nbformat validation. |
| Original bytes, SHA and canonical intent | I:100–106; O:36–50,118–135 | inputs:20; operations:59 | IMPLEMENTED BUT UNVERIFIED | Files are logically immutable, not protected against hostile local writes; hash/read race and crash tests. |
| Fixed public/internet settings, CPU/T4x2, attachments | I:67–72,109–111; K:234–251 | inputs:20,39; adapter:99 | IMPLEMENTED BUT UNVERIFIED | Effective provider settings, access and hardware not confirmed. Multiple models supported by list logic; add explicit multi-model test. |
| No neighboring files | O:115–119; K:125–140,245 | acceptance driver:35–38 | IMPLEMENTED BUT UNVERIFIED | Submitted source itself may contain sensitive data; no secret-scanning guarantee. |
| Sole account, immutable ID, same principal reconfigure | S:28–41,47–50,161–186 | store:36 | IMPLEMENTED BUT UNVERIFIED | Race configure test missing. Lowering limit can leave existing holds above lowered limit intentionally. |
| Explicit bearer/principal/no fallback | K:78–122,193–213 | adapter:54,61,90,99 | IMPLEMENTED BUT UNVERIFIED | Actual installed pinned SDK and live introspection not inspected/executed here. |
| Cached inspection and keyed replay without auth | C:127–146,173–185; O:94–100 | CLI:71,79,134; operations:59 | IMPLEMENTED BUT UNVERIFIED | Cached result can contain older read errors; label historical freshness. |
| Independent 5 CPU / 2 GPU / total 7 | S:24–41,249–292 | acceptance:44–78; store:60,80 | IMPLEMENTED BUT UNVERIFIED | Local budget only; reverse saturation/reuse test should be explicit. |
| Transactional reserve/claim and hard admission bounds | S:147–154,266–312 | acceptance:54–78 | IMPLEMENTED BUT UNVERIFIED | Real Windows contention not measured; direct SQL writes are outside application trust boundary. |
| Capacity refusal, cooldown, trial | K:34–55,105–118; S:334–344,356–359 | store:60,80; adapter:133 | PARTIALLY IMPLEMENTED | Resource-specific gate exists; general provider 429 backoff absent. |
| No lock across remote calls except per-run guard | O:112–145; S:148–154 | acceptance:54–78 | IMPLEMENTED BUT UNVERIFIED | Fake barrier is at Adapter.push, not real HTTP send. |
| Seven overlapping independent outbound saves | O:142; K:254 | acceptance:17–84; driver:29–47 | PARTIALLY IMPLEMENTED | Test proves overlap at fake boundary by construction; add production adapter + fake HTTP barrier. |
| Terminal release and restart | S:346–368; O:156–215 | operations:59,76; store:36,80 | IMPLEMENTED BUT UNVERIFIED | Repeat across both saturated pools with replacement and process kill. |
| Manual cancellation reconciliation | S:353–363; O:172–175 | historical cancellation; new store tests | IMPLEMENTED BUT UNVERIFIED | Only exact COMPLETE/ERROR terminal per design. No automated cancel command is required. |
| Exact version attribution and ambiguity | K:43–75,266–320; O:81–90,140–145 | adapter:125,176; operations:59 | PARTIALLY IMPLEMENTED | Malformed reconciliation schema and missing fields; timeout metadata unavailable, intentionally unresolved. |
| Crash recovery and filesystem integrity | O:36–50,112–148,177–212; S:104–154 | operations:59; store:36,107 | PARTIALLY IMPLEMENTED | Real process termination, corrupted JSON, absent directory, staged orphan handling not sufficiently covered. |
| Operator recovery and pool fencing | S:396–455; O:239–262 | store:107; CLI:147 | PARTIALLY IMPLEMENTED | Drainage evidence and CAS race hardening; unresolved restored holds tested at store boundary only. |
| Logs and outputs exact version | K:266–277,322–375; O:217–237 | adapter:142,162 | PARTIALLY IMPLEMENTED | Missing log field treated as empty; logs write path and artifact-commit races require work. |
| Report/history/pools/accepted-ever/last observation | C:94–106,173–205,239–273; S:370–390 | CLI:92,112,134,167 | PARTIALLY IMPLEMENTED | Missing URL when only ref receipt, no explicit skipped annotations, durations null (correct absent evidence). |
| Account-scoped keys, FK, storage paths | S:28–55,188–193; O:73–79 | store:89; adapter:61 | IMPLEMENTED BUT UNVERIFIED | Future selector, credential resolver and authorization still needed. |
| Safe clean package with only kgr | pyproject:6–18; README:11 onward | No clean-wheel removal acceptance | NOT IMPLEMENTED | Legacy package, entry points, dotenv and stale documentation remain. |

## E. Utility-by-utility assessment

| Public command and arguments | Behavior at pinned commit | Assessment |
|---|---|---|
| `configure --owner USER [--cpu-limit N] [--gpu-limit N]` | Registers or adjusts same principal in transaction, default 5/2; no auth | Correct V1 shape; test concurrent first configure and credential rotation. |
| `auth check` | Explicit token introspection against configured username | Strong boundary by design; pinned transport compatibility is a gate. |
| `validate FILE --compute cpu\|gpu [--dataset REF] [--model REF] [--timeout-seconds N]` | Offline, no ledger, source not executed | Good minimal utility; document notebook/UTF-8 limits. |
| `submit FILE --compute ... [--key K]` (same input flags) | Foreground verify, scoped refresh, stage, reserve, claim, single save, settle | Good core model; fail-closed handling and provider throttle need work. |
| `slots [--cached] [--quota] [--details]` | Default refresh, optional quota read, two pools and total | `--details` accepted but unused; always emits details. Quota raw SDK projection lacks explicit freshness. |
| `list [--cached] [--compute ...] [--since UTC] [--until UTC] [--limit N]` | Always cached, filter recent runs | Correct no-auth behavior. Clarify redundant cached switch. |
| `status ID` or `status --key K [--cached]` | Owner checked; optionally targeted refresh | Good identity boundary; actual status/error details not fully exercised. |
| `refresh [ID]` | Foreground reconciliation of outstanding rows or exact run | Bounded loop but not hard total deadline; errors/skip reporting incomplete. |
| `logs ID [--out PATH]` | Exact version; inline text or exclusive file and artifact record | Needs distinguish absent/malformed log and safe local path checks. |
| `output ID [--out PATH]` | Exact version, paginated, staged hashes, new destination | Strong path validation; test concurrent revision change, missing/invalid files, empty results. |
| `recover ID` or `recover --pause/--resume cpu\|gpu` | Targeted recovery, dated operator evidence, account/pool fence | Valuable software utility; test conflicting evidence, missing snapshots and races. |
| `report [--cached] [--compute ...] [--since UTC] [--until UTC] [--limit N]` | Reconciles both pools by default then single read transaction, history scope separate | Fundamentally sound. Distinguish current receipt, old status, failed/skipped observation and unknown timing. |

All subcommands accept `--json`. `main` produces schema version 1, operation/account/run ID, success, reason code, generated time and optional data/errors. `submission_result` maps auth to 3, capacity/quota to 4, reserved/conflict to 5, uncertainty to 6, contract mismatch to 9; invalid input 2, remote errors 7, storage 10 through `RunnerError`. A remote observed ERROR is an execution result, not a failed status read. `main` only catches `RunnerError`/argparse `SystemExit`; raw exceptions can bypass this contract (see J). `--help` returns argparse text, not JSON. No command depends on objective metadata.

## F. Scalability assessment

The central schema already supports an account dimension: UUID account IDs, unique canonical usernames, composite pool/run/event foreign keys, unique `(account_id,key)` and `(account_id,expected_slug)`, owner/run artifact paths, and account/time/compute indexes. Admission is scoped by `(account_id,compute)`. Synthetic second-account store test inserts B directly and exercises the same reserve path and foreign keys. This is the right foundation for future independently authorized accounts, not evidence of production multi-account support.

| Component | Future change | Scale risk |
|---|---|---|
| Inputs/manifest | Reuse; owner already parameterized | Memory for large notebooks, snapshot size |
| Account registration | Replace `LIMIT 1` in `Store.configure/account` (165,183) with explicit authorized selection; retain uniqueness | V1 intentionally singleton, not a singleton schema |
| Credential resolution | Replace `Adapter.verify`'s ambient `KAGGLE_API_TOKEN` (196) with explicit account-bound resolution; use credential_ref, currently not consumed | Same-process ambient env cannot safely select different accounts concurrently; no automatic switching |
| Reservation/claim/settle | Reuse account-keyed algorithm | SQLite one writer globally; brief writes and 4s timeout; no WAL enabled |
| Status/recovery | Owner context and per-run guard reused; authorize lookup before exposure | `Store.get` globally keyed by run ID and CLI chooses sole account then checks; future API should use account-scoped lookup |
| Report/list | Per-account scope exists; extend only selection and aggregate projections | Grouped counts scan matching historical rows; detail index helps but no keyset pagination |
| Artifact storage | Keep owner/run directories, add access controls and credential boundaries | Local disk and quiescent backups; not shared across hosts |
| Remote reads | Bounded per-account read batches in future | Sequential reads, rate limits, timeouts; no claim of linear throughput |

`S:51–55,365–390`: active query uses partial active index, orders on JSON observation timestamp; report count aggregation performs work proportional to matching history and JSON extraction. No remote scan of old terminal history. Local held rows normally bounded by per-pool configured limits, except deliberate over-limit restoration or limit reductions. Theoretical nominal holds are `7*N` across N authorized accounts (35 at 5, 70 at 10, 140 at 20), not a guarantee of remote acceptance or use entitlement. Increasing account count does not eliminate contention on a single SQLite writer. Adding a second account on the same trusted machine should be a localized extension to selector, credential context, authorization, reporting and provider throttle; multi-host execution would require a separate coordination design.

**Measurements:** none. No source-backed benchmark was executed. Proposed offline benchmark: temporary ledger with 1k/10k/100k terminal rows and 7/35/70 synthetic active holds; use real Store methods, `EXPLAIN QUERY PLAN`, p50/p95/p99 reserve/claim/settle latency, busy rate, recent report and wide-history count latency, restart/backup duration, file sizes, and 7/35 independent writers. No network. Do not certify a team-size tier until results are recorded against a defined latency target.

## G. Legacy dependency map

The production package import graph in C is independent. In particular, `kaggle_runner/kaggle.py` uses generated `kagglesdk` services and `requests`, not `kaggle_agent.cli.run_cli` or its dotenv/owner parsing. `operations.py` imports local inputs/errors/adapter; Store is local SQLite; CLI constructs these directly. No inspected Runner code references agent environment variables, `.kaggle-agent`, TOML experiment configuration, harness, objective, worker, agent contracts or Codex subprocess. `msvcrt` is a Windows standard-library platform dependency, not a legacy dependency.

Legacy `cli.py:22,214–273,461–477` implements dotenv auth and subprocess transport. `account_state.py:846,899` dynamically imports `kaggle_agent.cli`; `objective.py` uses the legacy runner interface. Harness `cli.py:11–15` imports its adapters/controller/fixture/journal/worker; controller imports contracts/context/policy/dispatcher. These are dependencies within the deletion set. The two legacy entry points in `pyproject.toml:14–15` and automatic package discovery are actual packaging couplings. `README.md:11–58`, AGENTS, docs and legacy tests make the repository agent-centric to users even though Runner's production flow is independent.

`python-dotenv` is a direct legacy dependency (`kaggle_agent/cli.py:22`). Runner directly imports `requests` and `kagglesdk` lazily but does not import the high-level `kaggle` package in the inspected path. Whether the distribution `kaggle==2.2.5` can be removed must be verified with clean install and pinned SDK metadata/API tests; do not remove it merely because no import is visible. Declare direct `requests` dependency explicitly after verifying the SDK's supported version range. No installed Kaggle source was available in this audit environment; design section 4 documents historical import/auth behavior but is not fresh verification.

## H. Complete tracked-file removal inventory

Exactly one proposed disposition per path. **EXTRACT THEN DELETE** means preserve useful behavior or evidence independently first, not keep a legacy module. **INVESTIGATE** means deletion is not authorized until evidence closes the question. Inventory refers to tracked remote files, not unknown local files. Dependency abbreviations: R = Runner, A = legacy agent CLI/account/objective, H = harness, SDK = generated SDK, std = standard library. See I for regression transfer detail.

| Path | Responsibility | Dependencies | Disposition | Reason / required action |
|---|---|---|---|---|
| `.env.example` | Old owner/token file template | A/dotenv | DELETE | Document process env token and configure owner instead; do not touch real `.env`. |
| `.gitignore` | Secrets, legacy state, build/editor exclusions | none | REWRITE | Keep `.env*`, kaggle.json, historical state, outputs/logs and cache protections; revise comments and add custom state protection as appropriate. |
| `AGENTS.md` | Binding Codex objective instructions | A/H/docs | DELETE | Remove entire agent mission; ordinary contributor notes only if needed. |
| `KaggleCLI-Runner-Design.md` | Target product contract | R | KEEP | Retain specification; separately record implementation validation and remove stale historical links only where necessary. |
| `LICENSE` | MIT license | none | KEEP | Preserve copyright/license. |
| `README.md` | New intro plus old workflow | R/A/docs | REWRITE | kgr-only setup, safety, commands, state, test and limitations. |
| `pyproject.toml` | Both packages and entry points | R/A/SDK/dotenv | REWRITE | Rename distribution; sole kgr; explicit discovery and minimal dependencies after isolation tests. |
| `docs/architecture-v6-offline.md` | Harness controller candidate | H | DELETE | Obsolete product architecture. |
| `docs/capacity-observations.md` | Empirical CPU/GPU/mixed evidence | fixtures/A historical records | REWRITE | Keep provider observations, provenance, limitations; distinguish earlier snapshot. |
| `docs/cli-reference.md` | Legacy CLI/TOML/budget reference | A | REWRITE | Replace with actual kgr command, JSON, exit/state/recovery reference. |
| `docs/kaggle-behavior.md` | Empirical status/quota/cancel behavior | A historical docs | REWRITE | Preserve facts, remove old cancellation/budget command instructions. |
| `docs/maintainer-checklist.md` | Agent readiness gates | A/H | REWRITE | Standalone offline/clean-wheel/Windows/live gates. |
| `docs/objective-v5.md` | Objective orchestration/IRRA | A | DELETE | Removed requirements. |
| `docs/workflow.md` | Research workflow, phases, experiment variants | A/H | DELETE | kgr operational quick start in README/reference instead. |
| `src/kaggle_agent/__init__.py` | Legacy package marker | A | DELETE | Remove distribution package. |
| `src/kaggle_agent/account_state.py` | Old JSON inventory, quota, budgets, lock and freshness | A/std | EXTRACT THEN DELETE | Preserve capacity evidence, terminal/unknown semantics, quota distinctions; not scientific budget system. |
| `src/kaggle_agent/cli.py` | Legacy subprocess CLI, prepare, submit, status, cancel, experiment projections | A/dotenv/Kaggle CLI | EXTRACT THEN DELETE | Preserve failure/redaction/version/log/output/Windows regression scenarios; not CLI/TOML/objective lifecycle. |
| `src/kaggle_agent/objective.py` | Registration/planning/attestation/DoD | A | EXTRACT THEN DELETE | Transfer only no-blind-retry/exact-artifact evidence cases not already covered; remove objective semantics. |
| `src/kaggle_agent/harness/__init__.py` | Harness package marker | H | DELETE | Remove package. |
| `src/kaggle_agent/harness/cli.py` | Harness CLI | H | DELETE | Remove command. |
| `src/kaggle_agent/harness/codex_adapter.py` | Codex protocol/fake/exec/app-server | H | DELETE | No LLM transport in target. |
| `src/kaggle_agent/harness/context.py` | Reasoning action context | H | DELETE | No conversation state. |
| `src/kaggle_agent/harness/contracts.py` | State/Kind/Request/validation | H | DELETE | Agent contracts obsolete. |
| `src/kaggle_agent/harness/controller.py` | Orchestrates reasoning and domain actions | H | DELETE | No controller replacement. |
| `src/kaggle_agent/harness/dispatcher.py` | Agent reasoning dispatch | H | DELETE | Not production SaveKernel dispatch. |
| `src/kaggle_agent/harness/fixture.py` | Simulated objective domain | H | DELETE | Runner has independent fixture adapter; transfer crash scenario via tests, not fixture domain. |
| `src/kaggle_agent/harness/journal.py` | Agent action journal | H/SQLite | DELETE | Runner ledger already exists. |
| `src/kaggle_agent/harness/policy.py` | Agent mode and authorization | H | DELETE | Not Runner account auth; remove old policy. |
| `src/kaggle_agent/harness/tools.py` | Evidence export reader | H | DELETE | No agent export dependency. |
| `src/kaggle_agent/harness/v5.py` | V5 reader | A/H | DELETE | Remove bridge. |
| `src/kaggle_agent/harness/worker.py` | Worker lifecycle | H | DELETE | Foreground CLI needs no worker. |
| `src/kaggle_runner/__init__.py` | Package marker | R | KEEP | Standalone import. |
| `src/kaggle_runner/__main__.py` | Module entry | R/cli | KEEP | Standalone invocation. |
| `src/kaggle_runner/cli.py` | Public CLI | R | KEEP | Fix findings, not remove. |
| `src/kaggle_runner/errors.py` | Safe typed errors | R | KEEP | Core contract. |
| `src/kaggle_runner/inputs.py` | Packaging/validation | R/std | KEEP | Core contract. |
| `src/kaggle_runner/kaggle.py` | Transport and exact-version retrieval | R/SDK/requests | KEEP | Core contract; harden. |
| `src/kaggle_runner/operations.py` | Foreground execution/recovery | R/std | KEEP | Core contract; harden. |
| `src/kaggle_runner/store.py` | SQLite and locking | R/std | KEEP | Core contract; harden. |
| `tests/fixtures/kaggle_cpu_commit_limit_stdout.txt` | Historical CPU refusal | empirical docs | KEEP | Use as sanitized provenance for SDK classification regression; no legacy import. |
| `tests/fixtures/kaggle_gpu_commit_limit_stdout.txt` | Historical GPU refusal | empirical docs | KEEP | Same; adapt payload to SDK without claiming identical transport. |
| `tests/fixtures/mixed_capacity_test_a_partial.json` | Historical execution intervals | empirical docs | KEEP | Preserve six-way overlap evidence and queued exclusion; no legacy budget requirement. |
| `tests/runner_cli_fake.py` | Fake barrier driver for Runner CLI | R | KEEP | Existing seven-process acceptance support. |
| `tests/test_runner_acceptance.py` | Mixed saturation across processes | R/driver | KEEP | Extend with real adapter transport barrier. |
| `tests/test_runner_cli.py` | CLI/report/replay | R | KEEP | Extend errors/skipped states/URL. |
| `tests/test_runner_inputs.py` | Validation, fingerprint, metadata | R | KEEP | Add malformed structure/multiple models. |
| `tests/test_runner_operations.py` | Ambiguity/recovery | R | KEEP | Add process kill, corrupt snapshot, pool reuse. |
| `tests/test_runner_store.py` | SQLite state/constraints/gates | R | KEEP | Extend symmetric races/account scope. |
| `tests/test_adapter.py` | Production Runner adapter fake HTTP | R/SDK/requests | KEEP | Already new implementation, despite generic name. |
| `tests/test_account_state.py` | Legacy account/quota/projections | A | EXTRACT THEN DELETE | Preserve quota distinction, freshness, capacity and terminal regression. |
| `tests/test_cancellation.py` | Old cancel and safety cases | A | EXTRACT THEN DELETE | Recreate no-release-on-ack/timeout, exact version, no automatic cancel. |
| `tests/test_gpu_budgets.py` | Legacy scientific budget and concurrency evidence | A | EXTRACT THEN DELETE | Transfer idempotent release, uncertainty, mixed overlap; drop research budget. |
| `tests/test_objective_v5.py` | Objective/DoD tests | A | EXTRACT THEN DELETE | Retain no-blind-retry, wrong-version, artifact integrity scenarios only. |
| `tests/test_objective_v5_process_lifecycle.py` | Objective resumes and reaches DoDs | A | DELETE | Replace objective acceptance with standalone crash/restart tests; do not retain historical DOD scenario. |
| `tests/test_v6_offline.py` | Harness controller/worker tests | H | EXTRACT THEN DELETE | Transfer crash/missing state/lock/read-only cases to Runner, remove all reasoning/approval protocol tests. |
| `tests/test_windows_process_gate.py` | Legacy process locks and reservations | A | EXTRACT THEN DELETE | Port real Windows kill/restart and contention cases. |
| `tests/test_workflow.py` | Mixed legacy prepare/submit/version/phase/TOML | A | EXTRACT THEN DELETE | Port source drift, exact receipts/output, redaction, ambiguity and status handling; drop objectives and private default. |

No tracked examples, experiments, real credential file, or `.kaggle-agent` runtime directory appears in the pinned recursive tree. This says nothing about ignored/untracked local files. Keep ignored protections even after deleting code. An external historical ledger is outside scope; do not migrate, remove or reset it. No Git history rewrite.

## I. Test audit and technical evidence preservation

### Existing Runner tests

| File | Static test methods | Meaningful assertions / weakness |
|---|---:|---|
| `test_runner_acceptance.py` | 1 | Lines 54–78 require seven distinct live processes at barrier, simultaneous holds and overflow no additional fake saves; new process observes accepted ledger. Driver 10–15 denies socket events. Does not execute `Adapter.push` or real SDK serialization. |
| `test_runner_cli.py` | 8 | Cached no-adapter construction, source nonexecution, filter vs utilization, half-open timestamps, accepted-ever, auth partial, pause/resume, exit replay, human summary. Fake provider bypasses production auth/retrieval. |
| `test_runner_inputs.py` | 3 | CRLF original bytes, hash/fingerprint changes, notebook magic, fixed metadata and invalid refs; lacks full malicious/malformed notebook cases. |
| `test_runner_operations.py` | 2 | Fake timeout creates uncertainty, keyed replay offline, targeted reconcile releases, independent accepted identical inputs, repeated terminal read. No actual process death. |
| `test_runner_store.py` | 6 | Limits/restart, ambiguous keys, cooldown/stale receipt, symmetric gate examples, B account FK isolation, operator restored hold. Direct synthetic store records use placeholder snapshot and don't prove filesystem behavior. |
| `test_adapter.py` | 9 | Real production adapter wired through patched `HTTPAdapter.send`; synthetic env, two principals, one save/no redirects, request body, exact version, pagination/hash/path safety, candidate match. Separate two-process auth test, not seven-save barrier. |
| **Total** | **29** | Static test-method count only; not a discovery or execution result. |

The barrier test's fake adapter does not call the SDK. Its seven-entry file markers are individually generated and atomically renamed, and parent asserts distinct PIDs and IDs before releasing them. It genuinely checks local cross-process concurrent dispatch and that no transaction or account lock prevents entry, if it passes on Windows. It cannot prove provider-side or production HTTP overlap. The acceptance improvement is to preserve this test and add a second independent seven-process driver with *real* `Adapter` and shared barrier inside patched HTTP transport at `SaveKernel` after successful fake introspection. Validate exact request payload, bearer, per-run call count, overflow, network isolation and bounded deadlines. No real Kaggle call.

### Historical regression transfer matrix

| Legacy test | Preserve in standalone tests | Delete with legacy |
|---|---|---|
| `test_account_state.py` | Capacity refusal by resource, old observations not current, quota distinct from occupancy, T4x2 counts one, no fabricated listing, once-only terminal release | Experiment projections and old JSON account schema, task budget authorization |
| `test_cancellation.py` | Unknown session ID never guessed; queued/running and acknowledgements not terminal; owner mismatch; ambiguous outcome not retried; exact version | Programmatic cancellation request flow; V1 has no cancel command |
| `test_gpu_budgets.py` | Atomic last-slot contention; uncertain holds; terminal/rejection idempotence; interval overlap evidence | GPU-hours authorization, cumulative task/experiment budget and quota as admission prerequisite |
| `test_windows_process_gate.py` | Terminated owner releases lock, interrupted waiter does not poison lock, two processes cannot send same run, atomic slot limits | Objective lock and scientific budget contention |
| `test_objective_v5.py` | Wrong version rejected, loss before/after send, no blind retry, exact artifact integrity | Register/plan/attest, inventory and DoD |
| `test_objective_v5_process_lifecycle.py` | Generic restart/crash test is a new Runner acceptance, not this objective workflow | Both DoDs and condition orchestration |
| `test_v6_offline.py` | Crash after push, uncertain before submit, missing state, scoped reads, lock exclusion | Reasoning protocol, approval lifecycle, worker, agent fixture, policy/budget |
| `test_workflow.py` | Snapshot and setting drift, receipt version pinning, diagnostic redaction, output hashes, exit-zero legacy refusal, exact status normalization, no timeout release | Private-by-default contract, TOML, Phase 1/2, experiment inventory and repair policies |

Prioritize reproducing the applicable behavior through public `kgr` or actual Engine/Store/Adapter; no dependency on removed packages, prior experiments or state. Do not copy old production code unless a demonstrated gap requires a small independent implementation. The historical tests were inspected for imports and test symbols; full per-assertion parity is a pre-deletion task on the native checkout.

### Historical provider evidence (not new live acceptance)

`docs/capacity-observations.md:5–27,33–37`, `docs/kaggle-behavior.md:7–42` and the three fixtures support: five CPU runs overlapped; two T4x2 GPU sessions overlapped in a separate test; the sixth CPU and third GPU historical CLI calls returned exit zero despite explicit resource-limit errors. Mixed test accepted 5 CPU + 2 GPU, but the measured execution overlap was 5 CPU + 1 GPU (2026-11-28 04:57:54.754130Z–05:03:52.085020Z). The second GPU initially queued; the later behavior doc records natural completion. Both docs agree seven-way running overlap was not machine-verified. Old private notebook evidence is not proof of the new public/internet submission contract. Retain both observations with chronology, not outdated budget or phase instructions.

Preserve queue-delay vs execution-timeout distinction; quota is not session capacity; no reliable account-wide slot inventory; exact version != kernel session cancellation ID; no cancel by guessing or deleting a kernel; public metadata request does not prove effective publication or hardware; no acceptance claim based on empty logs or COMPLETE as scientific success. The current README must not tell users to run old cancel/account/objective commands. Preserve historical exact strings in sanitized fixtures; test SDK payload classification separately from legacy stdout format. Do not claim current Kaggle availability or limits from historical observations.

### Actual execution results and blockers

| Metric | Result |
|---|---|
| Intended interpreter and OS | Windows Python 3.11, unavailable |
| Native full offline suite | NOT RUN |
| Native Runner-only suite | NOT RUN |
| Discovery count | Unknown (29 new test methods counted statically) |
| Passed / failed / skipped | Not measured / not measured / not measured |
| Duration | Not measured |
| Blockers | No local checkout; Git DNS failure; Linux 3.13 rather than native Windows; `msvcrt` Windows locks; pinned Kaggle dependencies missing; no permission to install/switch environments |

No unittest command was executed, so no test outcomes or duration are fabricated. No synthetic performance benchmark was executed either. The native audit should first inspect all subprocess invocations and confirm network-deny isolation across parent/child processes; use temporary homes and state, remove real Kaggle secrets from test child environments, and prevent socket egress at OS/sandbox level. Test driver already includes audit-hook blocking, CLI tests patch socket.connect, adapter tests patch HTTPAdapter.send. Other test files must be checked for unmocked network paths before whole-suite execution.

Proposed commands for the operator/Codex on the actual Windows checkout (not executed here; do not install dependencies or run without the isolation prerequisite):

```powershell
$py = 'D:\Miniconda\envs\python_311\python.exe'
git rev-parse --show-toplevel
git branch --show-current
git rev-parse HEAD
git remote get-url origin
git status --short --untracked-files=all
git ls-files
& $py --version
& $py -m pip show kaggle kagglesdk requests python-dotenv setuptools
$env:PYTHONPATH = (Join-Path (Get-Location) 'src')
# Only inside a network-denied, credential-free test environment:
& $py -m unittest discover -s tests -p 'test_runner_*.py' -v
& $py -m unittest discover -s tests -p 'test_adapter.py' -v
& $py -m unittest discover -s tests -v
```

Capture stdout/stderr, exit code and stopwatch duration for each command. Do not print environment token values, real credentials or local uncommitted file contents. Test failures in old objective code are not a reason to retain that product; failures exposing actual software defects must be independently replicated and resolved.

## J. Findings and defects

Severity reflects release impact, not proof of a live incident. P0 = fundamental operation/security/correctness blocker; P1 = important reliability/design issue; P2 = maintenance/usability; P3 = optional. The local environment gate is an audit blocker rather than an implementation defect. No confirmed P0 security exploit is claimed.

### P1-01 — Provider backoff is not durable or enforced across invocations

**Evidence:** `kaggle.py:100–118,256–262` classifies RATE_LIMIT and captures integer Retry-After; `operations.py:100–104,197–214` stops the current pass; `store.py:334–344` persists only resource capacity feedback. A general rate-limit response does not persist a principal-scoped not-before time. Subsequent CLI processes can immediately authenticate/refresh/save again. The design explicitly requires applicable provider backoff (design:124). A quota rejection is correctly distinct from slot capacity.

**Correction:** persist a sanitized per-principal provider throttle with exact scope and expiry, enforce before applicable calls, surface cached reason and freshness. Keep CPU/GPU capacity gates independent; do not repurpose quota/rate limits into fake capacity facts. Add deterministic clock, long Retry-After, restart and two-account isolation tests. Do not introduce automatic resend.

### P1-02 — Corrupt/missing snapshot and malformed reconciliation paths bypass safe error handling

**Evidence:** `_can_read_source` (`operations.py:47–50`) uses filesystem reads and JSON parsing. Submit catches ValueError at 136 but reraises it after NOT_SENT; refresh catches only RunnerError/OSError at 197. Invalid manifest JSON raises ValueError, invalid remote metadata types can raise AttributeError/TypeError in `kaggle.py:286–307`; a missing run folder can prevent acquiring dispatch_guard. `cli.py:288–295` does not handle these exceptions. A malformed response can terminate a foreground report without the JSON envelope or partial results. The held run is not necessarily released (good), but evidence/error recording and recovery are incomplete.

**Correction:** validate response shapes and snapshot references explicitly; map corruption to safe integrity errors, keep uncertain holds, distinguish preclaim NOT_SENT from postclaim uncertain, allow auditable recovery when original bytes are missing, test each case. Never manufacture a new ledger or resend.

### P1-03 — Production transport mixed-concurrency gate is not satisfied by current fake

**Evidence:** `tests/test_runner_acceptance.py:54–78`, `runner_cli_fake.py:29–47` prove entry overlap only at fake adapter; `test_adapter.py:37–51,99–140` checks production HTTP serialization individually. Design:203 specifies barrier inside SaveKernel. The current tests are valuable but cannot exclude a future serializing lock within the real adapter or demonstrate real generated SDK send concurrency. No runtime pass is available at this baseline.

**Correction:** add production Adapter + isolated fake HTTP barrier across seven independent processes, assert no real socket, correct auth, unique exact SaveKernel body and no overflow; repeat CPU-full/GPU-free and reverse, terminal release/replacement and restart. Production source currently shows no account-wide lock spanning a push; no confirmed serialization defect is asserted.

### P1-04 — Crash/recovery evidence and stale-revision handling need stronger gates

**Evidence:** `operations.py:112–148,177–212`; `store.py:104–154,314–344,420–442`. Marker-before-DB creation fails closed on an interrupted bootstrap; there is no tested restore procedure here. Crash after staging but before reserve can leave orphan directories. Receipt settlement in `_receipt` does not supply the optional expected revision, although per-run lock normally excludes competing senders. In refresh's exception path, `current` is reread and `recovery_failed` uses that latest revision rather than the revision of the failed observation, allowing an older failure to be attached to a newer uncertain revision in a race. Separate receipt and observation commits can temporarily leave a newly tracked row without remote status. For `pool-drained`, the pre-check at `operations.py:245–249` is outside the final write transaction, and `_resolve` rechecks only RESERVED/DISPATCHING globally in that pool, not all positive tracked observations. These are static risk findings requiring targeted interleaving tests; they are not evidence of an observed duplicate send.

**Correction:** use expected revision from attributable observation throughout; verify fresh drainage conditions atomically and retain hold when evidence conflicts; test process death at each stage/claim/send/receipt/observation boundary; document orphan cleanup and full-root backup/restore. Do not treat a 404 or elapsed queue time as nonacceptance. Preserve fail-closed behavior when timeout was requested but provider cannot read it back (`kaggle.py:295–298`).

### P1-05 — Reconciliation may accept an incomplete attachment contract

**Evidence:** `kaggle.py:299–308` validates scalar fields strictly but uses `actual.get(k, [])` for all attachment fields and `(actual.get('machineShape') or None)` for shape. Missing lists become evidence of an empty list; malformed values may throw. If the original contract requires explicit absence of attachments, omission is not positive readback evidence unless the pinned provider schema guarantees omission means empty. `test_adapter.py:176–186` itself relies on omitted kernel/competition list fields.

**Correction:** determine actual pinned API response/default semantics and require affirmative or documented equivalent evidence for each relevant field; malformed/incomplete responses remain unresolved; add tests. Keep conservative exact ref/version/source checks. Separate a documented schema default from an assumption about the provider.

### P1-06 — Snapshot hash verification is not bound to the bytes sent

**Evidence:** `operations.py:133–142` hashes source and compares manifest before claim; `kaggle.py:125–140,245` later reopens and reads source. No final comparison to persisted SHA immediately at the payload read, and `_snapshot` uses `replace` rather than a guaranteed no-clobber publish. A concurrent local modification in that window could cause the stored fingerprint and transmitted source to differ. V1 assumes a trusted local user, so this is a robustness/integrity issue, not a demonstrated hostile-user exploit.

**Correction:** verify and serialize from one read of exact snapshot bytes, with manifest checked against ledger, no links/reparse points, safe generated names and no-clobber staging. Test deliberate mutation between validation/claim/dispatch and missing source. Keep original notebook snapshot unchanged while normalizing its transport payload.

### P1-07 — Read failure and retrieval contract can be misleading

**Evidence:** `kaggle.py:330–334` treats absent log as empty; `operations.py:223–236` writes an arbitrary log destination with no equivalent reparse/path checks and records only file path/available, not hash. CLI may fail on raw OSError if the destination already exists, permission denied, or path invalid. Output stages and hashes correctly but a concurrent run revision change at `store.py:461–466` can reject manifest recording after file publication, leaving an unrecorded artifact. The 30-second refresh deadline (`operations.py:160,168`) is checked only before each row, not enforced across network calls/reconciliation; five-second requests timeout is not a hard overall deadline. After rate-limit/auth break, subsequent rows are not explicitly annotated as skipped.

**Correction:** use typed retrieval errors, safe path policy for logs, content hash/size when saved, explicit empty/absent distinction and retryable registration of exact-version artifacts. Apply bounded remaining-time budget through transport and mark skipped IDs/reasons without changing their holds. Test failure, collisions, pagination, old-read retention and concurrent artifact registration.

### P2-01 — Report URL and observation semantics incomplete

**Evidence:** `_classify` (`kaggle.py:60–75`) permits a ref/version receipt with no URL; `store.py:327–329` derives canonical URL only when a URL already exists. Reconciled receipt (`kaggle.py:319`) has ref/version but no URL. `run_view` (`cli.py:94–106`) then exposes null URL. Report provides last observed and read-error timestamps and appropriately null duration; it does not consistently label freshness/skipped observations or show explicit timing provenance when unknown. `store.py:381–388` creates only present status buckets, so callers cannot assume all keys are present. `accepted_at` for lost-reply recovery is time of local attribution, not necessarily actual provider acceptance time.

**Correction:** distinguish confirmed identity-derived link from provider-returned receipt URL; document missing URL otherwise, use explicit observation/timestamp provenance, stable bucket schema and observation freshness. Preserve last good values after read error. Do not derive runtime from receipt/status observation timestamps. `--details` currently has no behavioral effect (`cli.py:49,188–191`); document it as compatibility or make it meaningful.

### P2-02 — Duplicate storage primitives and weak schema boundary around payload

**Evidence:** `store.py:188–210` and `operations.py:18–50,73–75` independently implement paths, locks and snapshot publication. `store.py:47–50` enforces run identity columns but JSON payload carries source hash, metadata, snapshot and receipt; SQLite does not separately constrain each payload field. `store.py:294–300` updates payload via internal methods. No external arbitrary payload edit is part of the supported interface.

**Correction:** consolidate into existing Store/Engine boundary, not new layers. Validate invariants through store API and test restore/integrity. Keep caller account and run UUID validation in the one path. Preserve per-run (not account) dispatch lock.

### P2-03 — Mixed package identity and obsolete documentation

**Evidence:** `pyproject.toml:6–18`, `README.md:11–58`, `AGENTS.md`, old CLI/reference/workflow docs. Installation still exposes historical commands and packages. `python-dotenv` is directly used by legacy only; `requests` is a direct Runner import but not directly declared. Legacy `.env.example` suggests configuration not read by new Runner.

**Correction:** implement the cleanup inventory after approval; verify wheel contents and dependency graph from clean environment. No compatibility shim or parallel agent package required.

### P3-01 — Future scaling enhancements should remain deferred

Account selection, aggregate reporting, WAL, keyset paging and bounded read parallelism may become justified by measurements. No evidence now supports a distributed scheduler, agent worker, account rotation, vault framework or service rewrite. Benchmark first; preserve local state and explicit authorization boundaries.

## K. Proposed final repository structure

The following is the intended post-cleanup tree, not an accomplished change. New tests may be grouped into existing files; the names shown are suggested standalone regression modules for clarity. Keep sanitized fixtures because they preserve provider evidence, not agent architecture.

```text
KaggleCLI-Runner/
  .gitignore
  LICENSE
  README.md
  pyproject.toml
  KaggleCLI-Runner-Design.md
  src/kaggle_runner/
    __init__.py
    __main__.py
    cli.py
    errors.py
    inputs.py
    kaggle.py
    operations.py
    store.py
  tests/
    runner_cli_fake.py
    test_adapter.py
    test_runner_acceptance.py
    test_runner_cli.py
    test_runner_inputs.py
    test_runner_operations.py
    test_runner_store.py
    test_runner_recovery_windows.py     # proposed process/crash regressions
    test_runner_transport_concurrency.py # proposed real-adapter fake HTTP barrier
    fixtures/
      kaggle_cpu_commit_limit_stdout.txt
      kaggle_gpu_commit_limit_stdout.txt
      mixed_capacity_test_a_partial.json
  docs/
    capacity-observations.md
    kaggle-behavior.md
    cli-reference.md
    maintainer-checklist.md
```

Suggested distribution name `kaggle-cli-runner`; sole project script `kgr = "kaggle_runner.cli:main"`; restrict package discovery to `kaggle_runner*`. Keep Python >=3.11 and explicit Windows support. Final dependency set is conditional on clean install of pinned generated SDK and requests; do not prematurely drop `kaggle` or invent a requests version pin. State remains under local app data; no historical state migration. This audit report may be retained separately as review evidence; it is not a runtime dependency.

## L. Ordered cleanup execution plan (approval required)

1. **Rebaseline actual checkout.** Record root/branch/SHA/status/tracked and untracked files; if different from this remote SHA, review delta before applying inventory. Preserve user changes and external state. Verify pinned dependencies and native interpreter without installing. Stop if not the intended environment. Capture safe offline baseline results with network isolation.
2. **Make reusable behavior independent.** Port cases in I into Runner tests, using temporary directories, synthetic account IDs and credential-free fakes. Preserve empirical docs/fixtures. Include source drift, exact version, status/cancellation distinctions, no retry after uncertainty, hash and path validation, Windows locks and process death. Review each legacy assertion before deletion; where behavior is already covered, document equivalent test names.
3. **Close P1 gaps and verify.** Implement small changes to existing modules only, separate provider throttling from capacity gating, harden parsing, snapshot and recovery transitions, exact-version retrieval and bounded reads. Add targeted regression tests before fixes. Run Runner subset and full baseline; record actual outcomes. Do not submit workloads.
4. **Prove standalone operation before deleting.** Run both the existing seven-process test and real-adapter fake HTTP barrier. Test CPU-full/GPU-free and reverse, once-only release/replacement, local denial, restart, key replay, uncertain recovery, multi-account synthetic isolation and cached no-auth. In a disposable copy with legacy imports deliberately denied, execute all retained tests. This is stronger than relying only on a static grep.
5. **Delete obsolete code and tests.** Remove the entire tracked `src/kaggle_agent/` tree, `AGENTS.md`, `.env.example`, `docs/architecture-v6-offline.md`, `docs/objective-v5.md`, `docs/workflow.md`, and the eight legacy test files listed in I only after transfer/verification. Retain all Runner modules and sanitized fixtures. Do not delete ignored `.kaggle-agent`, `.env`, notebooks, datasets, historical run records, user changes or unrelated files. Do not rewrite history.
6. **Rewrite packaging and docs.** Apply K's package identity and discovery, remove both old script entry points, remove python-dotenv as direct dependency if clean install/import graph confirms it; verify whether high-level kaggle can be dropped. Explicitly declare requests compatible with pinned SDK. Rewrite README and docs reference/checklist; preserve provider history and update stale links/legacy commands. Maintain secret/state ignore rules.
7. **Post-removal offline acceptance.** Scan tracked code, docs, tests and built package for old imports/entry points/agent instructions; allow only clearly historical provider provenance where necessary. Build/install clean wheel in an isolated Windows Python 3.11 environment once explicitly authorized; `kgr --help`, module invocation, cached operations and all offline tests must pass without agent package, LLM, `.env`, examples or old state. Verify wheel metadata and dependency resolution. Capture results and compare against pre-deletion tests. No remote work.
8. **Separate live approval gate.** Only after offline gates pass, request explicit authorization for the design's bounded public CPU/GPU smoke then stress tests. Verify exact-version acceptance, public/internet settings, effective attachments/device, safe retrieval, and record six distinct concurrency measurements. No automatic account switching or retry under another credential. The present audit authorizes none of this.

**Rollback:** preserve the pre-cleanup commit and user changes; execute the approved cleanup as reviewable changes on the intended branch/worktree (no automatic switch). If a retained behavior fails, restore the particular removed file from the baseline or revert only the cleanup change, reproduce the regression independently and retry. Do not use destructive reset or clean commands. Keep state-root backup/restore separate from source rollback; stop writers before backup, preserve database plus installation marker/snapshots/artifacts, fence after suspected stale restore. Never free capacity by deleting state. No Git commit/push without authorization.

## M. Final acceptance criteria

| Gate | Required objective evidence |
|---|---|
| Repository purity | No production `kaggle_agent`, harness, objective/DoD, Codex adapter, workers, agent instructions, legacy CLI entries or obsolete tests/docs. No dynamic imports/subprocess/path dependency on removed code. |
| Clean installation | Isolated Windows Python 3.11 installation from clean checkout/wheel; metadata only exposes kgr; imports work without agents; dependency versions recorded. |
| Offline suite | Discovery count, passed/failed/skipped, duration and commands recorded; zero unexpected failures; network denied; retained behavior tests run without historical state/experiments. |
| Input/public contract | Script/notebook original SHA and immutable snapshots; fixed public and internet-enabled request; exact CPU/T4x2 metadata and multiple attachments; no neighboring files. |
| Authentication | Explicit selected token, verified principal, no ambient fallback; cached reads/replay no network; rotation same owner keeps state. |
| Independent capacity | Default five CPU and two GPU holds; both saturation orders; local overflow no SaveKernel; separate gates and terminal release/replacement; persistent state, no counters drifting. |
| Concurrency | Seven distinct native CLI processes at production fake HTTP SaveKernel barrier, no network-held SQL transaction, exactly one send per intent; post-restart report 5/2 tracked and no free capacity. |
| Recovery | Kill before/after claim/send/receipt, no duplicate sends; uncertain holds preserved, exact-version positive evidence or audited operator disposition; corrupt storage fails closed; no reset. |
| Reporting/retrieval | Filtered history vs unfiltered occupancy, same snapshot counts, accepted-ever distinct, explicit stale/partial/error and safe URLs/timing, exact version/hash artifacts. |
| Future scale | Synthetic two-account keys/FKs/capacity/credential tests, no cross-account leaks/retry; local performance measured separately; V1 still one configured account. |
| Live readiness | All offline evidence passes and operator separately approves bounded public tests; local admission vs actual HTTP overlap vs accepted vs queued vs simultaneously executing vs terminal distinguished. |

All gates are prospective except static evidence for existing implementation. No claim of fulfilled live, Windows offline or clean-install acceptance is made here.

## N. Recommendation

| Decision area | Decision | Evidence and blockers |
|---|---|---|
| Software-centric implementation correctness | CONDITIONAL GO | Substantial correct architecture is present. Resolve P1 findings and execute native offline tests before production confidence. |
| Safe removal of legacy architecture | CONDITIONAL GO | No inspected Runner production dependency on legacy package; packaging/docs/test coupling remains. Transfer regression knowledge first. |
| Repository cleanup readiness | CONDITIONAL GO | Complete tracked-file proposal available; actual working tree and full legacy assertion parity must be checked, and explicit approval received before changes. |
| Offline acceptance | NO-GO | 29 static new test methods, but no execution on intended Windows interpreter; clone and dependency blockers. |
| Live Kaggle validation readiness | NO-GO | Native offline/real-adapter concurrency gates and P1 fixes unresolved; no authorization for live public workloads. |

**Recommended decision:** approve the *direction and phased plan* only, not unconditional deletion or release. The practical objective is to keep the eight-module standalone Runner, preserve behavior through independent tests, remove the old agent product completely, and demonstrate the software's operation without any coding assistant. The next execution belongs on the actual Windows checkout under the specified interpreter, after approval. No code, repository or Kaggle resource has been changed during this audit.
