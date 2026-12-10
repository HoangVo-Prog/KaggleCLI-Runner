# Maintainer checklist

This guide is for people who change, test or release KaggleCLI-Runner. User-facing behavior is defined in the [CLI reference](cli-reference.md); internal structure is in [Architecture](architecture.md).

## Development setup

Requirements: native Windows, Python 3.11 or later, Git.

```powershell
git clone https://github.com/HoangVo-Prog/KaggleCLI-Runner.git
cd KaggleCLI-Runner
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
kgr --help
```

Any environment manager works. Use an environment dedicated to this project, because the Runner pins `kagglesdk==0.1.38`.

Keep development and production state apart. A development `kgr` uses the same `%LOCALAPPDATA%\KaggleCLI-Runner` ledger as any other installation for your Windows user. Do not run experimental code against a ledger that tracks real runs. Tests always use temporary state roots.

## Source layout

```text
pyproject.toml            package metadata (name kaggle-cli-runner, version, dependencies, kgr entry point)
src/kaggle_runner/        the eight production modules (see architecture.md)
tests/
  test_*.py               offline regression suite (unittest)
  runner_cli_fake.py      child-process CLI driver with a fake adapter
  runner_cli_http.py      child-process CLI driver with a synthetic HTTP transport
  bench_runner_store.py   synthetic ledger benchmark (not part of the suite)
  fixtures/               sanitized provider responses from historical tests
tools/
  offline_tests.py        isolated, network-denied test runner
  offline_guard.py        sitecustomize guard installed by offline_tests.py
  verify_wheel.py         offline wheel build and content check
docs/                     maintained documentation; docs/archive/ holds historical reports
```

## Offline testing

### Isolated suite (release gate)

```powershell
& 'C:\path\to\python311\python.exe' tools\offline_tests.py
```

`tools\offline_tests.py` does the following:

- Requires native Windows and Python 3.11, and requires that the interpreter running it is the one in its `PYTHON` constant. That constant currently holds the original maintainer's path. On another machine, change it locally to your Python 3.11 interpreter, and do not commit the change. Making the path configurable is a candidate improvement for a later release.
- Copies `pyproject.toml`, `src/kaggle_runner`, `tests` and the three fixtures into a temporary directory.
- Sets temporary `HOME`, `USERPROFILE`, `LOCALAPPDATA`, `APPDATA`, `KAGGLE_CONFIG_DIR`, `TEMP` and `TMP`, and a minimal `PATH`. No real token or production state is visible.
- Installs `offline_guard.py` as `sitecustomize`, which denies sockets in the test process and in every Python child, allows only guarded child processes, and blocks imports of the removed legacy package.
- Confirms that socket creation is denied in the parent and in a child before running the tests.
- Runs `python -m unittest discover -s tests -v` and prints `discovered=N exit=X wall=Ys`. It exits non-zero if any test fails or if no tests were discovered.

`--pattern test_runner_quota.py` limits discovery while you iterate. `--baseline` exists only to compare against the historical pre-removal commit and is not a release check.

The guard protects against mistakes in reviewed test code. It is not a sandbox for untrusted programs.

### Quick in-place run

For fast iteration only, not as release evidence:

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'src')
python -m unittest discover -s tests -p "test_*.py"
```

This runs in your own environment and without the network guard. Never run it with a real `KAGGLE_API_TOKEN` in the environment.

### Synthetic fixtures and accounts

- Tests use synthetic usernames and tokens, temporary state roots and injected adapters (`cli.main(root=..., adapter_factory=...)`) or a synthetic HTTP transport.
- `tests/test_runner_accounts.py` inserts extra synthetic account rows directly into a test ledger to verify account isolation. Those rows cannot be reached through the CLI.
- Fixtures in `tests/fixtures/` are sanitized texts from historical provider responses. Add new fixtures only after removing tokens, signed URLs, private identifiers and personal paths.

### Regression requirements

- Every change keeps the full isolated suite passing with zero failures, errors and skips. Record the count.
- A bug fix comes with a test that fails before the fix.
- Changes to admission, phases, recovery or quota need tests for concurrency (multiple processes or threads), restart (new process, same ledger) and stale observations.
- Never weaken an existing assertion only to make a change pass. Document any deliberate tightening or loosening in the commit message.

## Wheel verification

```powershell
python tools\verify_wheel.py
```

This builds the wheel offline in a temporary directory, with sockets denied and `PIP_NO_INDEX=1`. It checks that the wheel contains exactly the eight `kaggle_runner` modules, that the distribution name is `kaggle-cli-runner`, and that the only console script is `kgr = kaggle_runner.cli:main`. It then runs `kgr --help` from the wheel. It prints the wheel name and `Requires-Dist`, and exits 0 on success. A wheel build is not a clean installation test.

## Changing provider contracts safely

- Keep all provider calls in `kaggle.py`. `store.py` must not import the SDK or make network calls.
- Read raw response bodies. Do not trust SDK model defaults, and confirm that a missing field stays missing (unknown) rather than becoming a default value.
- Never add automatic retries, redirects or a second `SaveKernel` call site. If a send's outcome is unclear, it must become `UNCERTAIN`.
- Never make a provider call inside a SQLite write transaction.
- A change to the `kagglesdk` pin requires re-checking every behavior in [Kaggle behavior: installed SDK behavior](kaggle-behavior.md#installed-sdk-behavior), and updating that section.
- New provider observations go to [Kaggle behavior](kaggle-behavior.md) with their date and evidence category. Do not turn a single observation into a guarantee.

## Credential redaction

- The token may appear only in the `Authorization` header of the adapter's session.
- Do not log request headers, raw provider bodies or signed URLs, and do not add them to error messages, events or JSON output.
- Error messages are fixed strings, and argument parse errors never echo values. Keep both properties.
- Documentation, fixtures and issue reports use synthetic usernames (`example-user`) and placeholder tokens.
- Never commit `.env`, `kaggle.json` or a copy of the production state directory. `.gitignore` excludes the first two.

## Production state protection

The production state directory is `%LOCALAPPDATA%\KaggleCLI-Runner`. It is the only record of submitted runs and their holds.

- Never delete, reset or hand-edit `ledger.sqlite3`, `installation.id`, snapshots or lock files.
- Schema version 1 has no migration mechanism. Any schema change needs an explicit migration design, an upgrade test against a copy of a real ledger layout, and a version change.
- Inspect a live ledger only through `kgr ... --cached` or by opening a **copy** read-only.

### Backup, restore and orphan inspection

1. **Stop all writers.** Make sure no `kgr` process, script or scheduled task uses the installation for the entire backup. A copy taken while a send or download is in progress is not consistent.
2. **Copy everything together.** Copy the whole `%LOCALAPPDATA%\KaggleCLI-Runner` directory as one unit: marker, `ledger.sqlite3` and any `-journal` or `-wal` files, `runs\`, `locks\`, snapshots and default outputs. Back up explicit `--out` destinations separately. Record hashes outside the installation, and protect the backup, because it contains workload sources and outputs.
3. **Restore only as a deliberate maintenance decision.** Restore the whole unit, and never mix a ledger and snapshots from different times. Keep a copy of the damaged state. On a **copy**, check the installation identity, `PRAGMA integrity_check`, `PRAGMA foreign_key_check` and the snapshot hashes before restoring.
4. **After restoring older state,** keep writers stopped, fence affected pools (`kgr recover --pause`), and reconcile against Kaggle (`kgr refresh`, `kgr recover RUN_ID`) before admitting new work. Restoring local state cannot undo a remote submission.
5. **Orphan inspection.** A crash before a reservation commits can leave a staged `runs\<account>\<run>` directory with no ledger row. With all writers stopped and a backup taken, compare the exact account and run UUIDs with the ledger. Quarantine (move, do not delete) only directories that are unreferenced and contain no links. Never remove `dispatch.lock` to break a lock, and never touch directories of referenced runs. If anything is uncertain, leave the directory alone. Orphan cleanup never releases a hold.

## Live testing

Offline tests are the release gate. Live tests against Kaggle create public kernels and consume account quota, so they require separate, explicit authorization with a stated budget.

- Use a dedicated test account or an agreed budget.
- Use only synthetic, publishable workloads.
- Use a unique `--key` and an explicit `--timeout-seconds` for every submission.
- Never retry or resubmit an uncertain run; reconcile it.
- Record run IDs, references, timestamps and artifact hashes, and sanitize them before committing any evidence.

## Release process

1. **Source.** All intended changes are committed. `git status` is clean, apart from ignored files.
2. **Version.** Update `version` in `pyproject.toml`. It is the only version source; `kgr` has no version command.
3. **Offline gate.** Run `tools\offline_tests.py` and `tools\verify_wheel.py`, and record test count, failures, errors, skips, exit codes and the wheel name.
4. **Install check.** In a fresh environment, run `python -m pip install .`, then `kgr --help` and `python -m kaggle_runner --help` from outside the checkout, and confirm that `Get-Command kgr -All` shows exactly one launcher.
5. **Documentation.** Complete the synchronization checklist below and add a `CHANGELOG.md` entry.
6. **Live validation,** only if authorized and needed for the change.
7. **Review and approval.** Get the release commit explicitly approved.
8. **Tag.** Create an annotated tag on the approved commit, for example `git tag -a v1.0.0 -m "KaggleCLI-Runner 1.0.0"`, and push it. Never move, overwrite or delete a published tag, and never rewrite published history.

The package is distributed from the Git repository. Publishing to PyPI or any other index would be a separate, explicit decision.

## Documentation synchronization

When behavior changes, update its single authoritative document and check the summaries that link to it:

| Change | Authoritative document | Also check |
|---|---|---|
| Command, option, JSON field, exit or reason code | [CLI reference](cli-reference.md) | README CLI table, [Troubleshooting](troubleshooting.md) |
| Phase, transition, recovery rule | [Execution lifecycle](execution-lifecycle.md) | [Troubleshooting](troubleshooting.md) |
| Pool, quota, backoff, admission rule | [Resource management](resource-management.md) | README resource overview |
| Input, attachment, timeout, retrieval rule | [Inputs and artifacts](inputs-and-artifacts.md) | [Getting started](getting-started.md) |
| Module, schema, lock, transaction | [Architecture](architecture.md) | — |
| Provider observation | [Kaggle behavior](kaggle-behavior.md), [Capacity observations](capacity-observations.md) | README limitations |
| Release | [CHANGELOG](../CHANGELOG.md) | — |

Also:

- Verify every documented command against `kgr COMMAND --help`.
- Check relative links and anchors.
- Never edit documents in [docs/archive](archive/README.md) to match newer behavior. They are historical records.

## Maintainer checklist

- [ ] Changes are limited to the intended scope; no unrelated refactoring.
- [ ] New or changed behavior has tests, and a fixed bug has a test that failed before the fix.
- [ ] `tools\offline_tests.py` passes: 0 failures, 0 errors, 0 skips; count recorded.
- [ ] `tools\verify_wheel.py` passes: 8 modules, the expected requirements, one `kgr` entry point.
- [ ] No provider call inside a write transaction; no new `SaveKernel` call site; no automatic retry.
- [ ] No token, header, signed URL or raw provider body in output, events, logs, fixtures or docs.
- [ ] No schema change without a migration plan and a version change.
- [ ] Authoritative documents updated; links and anchors checked; CHANGELOG entry added.
- [ ] Live testing, if any, was separately authorized, and its evidence was sanitized.
- [ ] Release commit approved before tagging; existing tags untouched.
