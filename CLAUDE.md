# CLAUDE.md

Read and follow [AGENTS.md](AGENTS.md) for all rules, exit-code actions, security invariants, and canonical `kgr` workflows.

Quick reminders:
- Always pass `--json` (and `--env-file <path>` when credentials live in a dotenv file).
- Every Kaggle submission is public with internet enabled; never push secrets or private files. The only private path is `kgr submit --api <key-files|dataset-url>` (keys live in a private dataset, never in source).
- Never resubmit on exit code `6` (`UNCERTAIN`) — run `kgr recover <run_id> --json`.
- Verify changes with `python tools/offline_tests.py` and `python tools/verify_wheel.py`.
