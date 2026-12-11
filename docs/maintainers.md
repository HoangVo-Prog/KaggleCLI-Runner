# Maintainers Guide

Development, testing, packaging, and release workflow for `KaggleCLI-Runner`.

## Repository layout

```text
pyproject.toml              Package metadata (kaggle-cli-runner, kgr entry point)
src/kaggle_runner/          8 production modules (cli, errors, inputs, kaggle, operations, store, __init__, __main__)
tests/                      Offline unit, concurrency, transport, and CLI regression suites + fixtures/
tools/                      offline_tests.py, offline_guard.py, verify_wheel.py
docs/                       User & engineering docs (+ docs/archive/ historical reports)
```

## Development install

```bash
python -m pip install --no-deps --no-build-isolation -e .
```

## Offline regression suite (Windows & Linux)

`tools/offline_tests.py` copies the working tree into an isolated temporary directory, injects `tools/offline_guard.py` (which blocks all sockets and external non-Python processes, including child subprocesses), and runs `unittest discover` on Python 3.11+:

```bash
# Windows
python tools\offline_tests.py

# Linux / WSL2
python3 tools/offline_tests.py

# Filter to one test module
python tools/offline_tests.py --pattern test_runner_quota.py
```

All tests must pass with `0` failures, `0` errors, and `0` skips on both Windows (`msvcrt`) and Linux (`fcntl.flock` + `os.link`).

## Wheel verification

```bash
python tools/verify_wheel.py
```

Builds a wheel offline via `setuptools.build_meta`, asserts exact contents (the 8 modules in `kaggle_runner/`, `kagglesdk==0.1.38`, `requests>=2.32.5,<3`, console script `kgr`), and executes `python -m kaggle_runner --help` directly from the built `.whl` with sockets denied.

## Protecting production state

- Never point tests at `%LOCALAPPDATA%\KaggleCLI-Runner` or `~/.local/share/kaggle-cli-runner`; all automated tests use `TemporaryDirectory`.
- Back up the state directory only when no `kgr` command is running, copying `ledger.sqlite3`, `installation.id`, and `runs/` together so `installation.id` stays consistent.
- Never commit `.env`, `kaggle.json`, or token strings.

## Release checklist

1. Update version in `pyproject.toml` and `src/kaggle_runner/__init__.py` (if applicable) and add release notes to [CHANGELOG.md](../CHANGELOG.md).
2. Run `python tools/offline_tests.py` on **both** Windows and Linux, and `python tools/verify_wheel.py`.
3. Verify all relative links in `README.md`, `CHANGELOG.md`, and `docs/*.md` resolve cleanly.
4. Commit with clean `git status`, create an annotated tag (`git tag -a vX.Y.Z -m "..."`), and push branch + tag.
