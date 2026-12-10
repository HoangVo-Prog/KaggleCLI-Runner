# Maintainer checklist

## Offline verification on Windows

Use the existing Python 3.11 environment. Do not import the high-level `kaggle` package to inspect its version: it can authenticate during import. Read installed distribution metadata instead. Never run regression tests with a real token, real home, or production state. Use a fresh temporary source tree, profile/config/app-data directories and synthetic credentials. Deny network in children as well as the test parent. Test fake HTTP at the transport boundary; do not authenticate against Kaggle or use a real push as a connectivity check.

From the repository root, `& 'D:\Miniconda\envs\python_311\python.exe' tools\offline_tests.py` builds that disposable standalone test tree and runs discovery. Its startup guard also denies sockets to Python children and disallows unguarded executables. This guard is for reviewed test code, not a sandbox for arbitrary programs. `tools\verify_wheel.py` builds in a separate temporary directory and inspects contents without installing.

Equivalent discovery commands **inside that isolation**:

```powershell
$py = 'D:\Miniconda\envs\python_311\python.exe'
$env:PYTHONPATH = (Join-Path (Get-Location) 'src')
& $py -m unittest discover -s tests -p 'test_runner_*.py' -v
& $py -m unittest discover -s tests -p 'test_adapter.py' -v
& $py -m unittest discover -s tests -v
```

Record counts, failures/errors, skips, duration, interpreter and exit code. Test local mixed saturation independently of production adapter serialization. Seven distinct simultaneous mocked SaveKernel requests do not establish provider acceptance. Inspect built wheel contents, entry points and dependencies; verify both help invocations from outside the checkout. A wheel build is not a clean installation test. Installation and live public CPU/GPU smoke tests require separate authorization.

## Backup, restore and orphan inspection

1. Stop all CLI invocations using the installation and exclude other writers for the entire backup. Coordinate with every local caller. A copy of the database taken while senders or downloads are active is not a consistent backup.
2. Copy the **entire** `%LOCALAPPDATA%\KaggleCLI-Runner` directory together, including marker, SQLite database and any journal/sidecar files, run directories, locks, source snapshots, metadata and default artifacts. Back up explicit external artifact destinations separately. Protect backup access; it may contain workload data. Record hashes outside the installation.
3. Restore as one unit only under an explicit operator maintenance decision. Never mix snapshots and ledgers from different points in time. Preserve a copy of damaged state; do not delete the marker, rewrite a run or initialize a replacement ledger. Check identity, SQLite integrity/foreign keys and referenced snapshot hashes on a **copy** first. If restoration could be stale, keep all writers stopped, fence affected pools and reconcile against current provider evidence before admitting new work. Local restoration cannot undo a remote submission.
4. A staged directory can outlive a crash before reservation. With all writers stopped and a consistent backup, compare its exact account/run UUID to the ledger. Quarantine only an unreferenced directory under verified, non-linked generated paths; never follow junctions. Do not remove a guard file to break a lock or remove evidence for a referenced run. If identity, backup age, or sender exclusion is uncertain, leave it alone. No orphan cleanup releases a ledger hold.
