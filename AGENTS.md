# Kaggle Notebook Agent

## Mission

Provide a small, reliable way for Codex CLI to run and manage Jupyter notebooks on one Kaggle account. Codex owns planning, submission decisions, monitoring, diagnosis, and recovery; this project supplies the CLI and durable evidence.

Codex is responsible for establishing remote execution and completing log, artifact, and technical validation; submission alone is never completion.

## Local environment

- Use native Windows PowerShell for all local commands. Do not use WSL, Linux containers, or another machine.
- Use `D:\Miniconda\envs\python_311\python.exe`; do not create or silently switch environments.
- Keep `KAGGLE_OWNER` and `KAGGLE_API_TOKEN` in the repository root `.env`. Never print, commit, upload, or copy credentials into experiment or account state.

## Operations and state

- Preserve source notebooks; prepare execution copies under `.kaggle-agent/`.
- Default to private CPU kernels, internet disabled, and explicitly configured resources. Use GPU only when authorized.
- A run JSON in `.kaggle-agent/runs/` is the detailed record for one attempt. Never repeat a `submitting` or `uncertain` attempt until its remote outcome is reconciled.
- Experiment TOML owns user execution settings and exposes generated runtime status. The per-run JSON records remain the detailed evidence source.
- `.kaggle-agent/account-state.json` owns local account observations. Tracked runs are not a complete account-wide inventory, and quota is distinct from commit capacity.
- `.kaggle-agent/`, credentials, downloaded artifacts, logs, execution copies, and caches are machine-local and ignored by Git. Do not remove unresolved run records or recovery inputs.
- Preserve sanitized diagnostics and never treat a successful process exit alone as proof that Kaggle accepted a submission.
- Treat accepted-but-queued sessions separately from verified `RUNNING` execution. Preserve queue deadlines and GPU reservations; retry only after safe reconciliation and within authorization.
- Codex owns both execution establishment and successful completion/validation. Diagnose and recover routine technical failures within authorization. Never replace an unresolved queued run. Cancel only after a fresh exact-target status check and verified session identity; require remote terminal evidence before releasing resources.

## Project references

- [README.md](README.md) documents the CLI, experiment format, account state, empirical capacity observations, and limitations.
- Run the offline regression suite with the canonical interpreter: `D:\Miniconda\envs\python_311\python.exe -m unittest discover -s tests -v`.
