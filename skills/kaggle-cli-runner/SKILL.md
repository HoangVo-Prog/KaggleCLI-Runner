---
name: kaggle-cli-runner
description: Run, monitor, cancel, and retrieve results from public Kaggle scripts (.py) and Jupyter notebooks (.ipynb) across multi-account pools using the `kgr` CLI (`KaggleCLI-Runner`).
---

# KaggleCLI-Runner (`kgr`) Skill

Use this skill whenever the user wants to execute Python code or notebooks on Kaggle GPUs/CPUs, inspect team Kaggle quota/slots, recover uncertain runs, cancel stuck runs, or download exact-version Kaggle logs and output files.

## Prerequisites & Discovery

1. Run offline discovery first (fast, zero network):
   ```bash
   kgr info --json
   ```
   If the project uses a local `.env` with `KAGGLE_OWNER[_N]` / `KAGGLE_API_TOKEN[_N]`, pass `--env-file .env`:
   ```bash
   kgr --env-file .env info --json
   kgr --env-file .env doctor --json
   ```
2. If new team members are in `.env` (`registered: false` in `info`), register them safely:
   ```bash
   kgr account sync --env-file .env --tag team --json
   ```
3. Inspect CLI argument schemas dynamically at any time via `kgr schema [COMMAND] --json`.

## Core Workflow (Run -> Protect Queue -> Download -> Report)

1. **Check privacy safety:** Every `kgr submit` forces `is_private = false` and `enable_internet = true`. Confirm the script/notebook and attachments contain zero secrets or private data. If the job needs API keys, use `kgr submit <path> --api <key-files|dataset-url> --key K --timeout-seconds N --json` (private kernel; keys read from a private dataset under `/kaggle/input/`); never paste keys into source.
2. **Validate offline:**
   ```bash
   kgr validate <path> --compute <cpu|gpu> --timeout-seconds <seconds> --json
   ```
3. **Submit and track:**
   - **Short/medium runs (1-command flow):**
     ```bash
     kgr --env-file .env submit <path> --compute <cpu|gpu> --key <unique-key> --timeout-seconds <seconds> --watch --queue-timeout 300 --download-out <out-dir> --layout by-account --manifest --tail-log 80 --json
     ```
     - `--watch` polls until completion, automatically cancels via `DeleteKernel` if stuck `QUEUED >= 300s` (5 minutes), and resubmits on the same account/slot (`--max-queue-retries 2`).
     - `--tail-log 80` returns the bounded last 80 lines (`<= 16 KB`) inline in JSON so you never overflow context windows reading multi-megabyte logs.
   - **Long/parallel sweeps (non-blocking submit + periodic refresh):**
     ```bash
     kgr --env-file .env submit <path> --compute <cpu|gpu> --key <unique-key> --timeout-seconds <seconds> --json
     ```
     Monitor without spinning shell loops (use host timer/schedule if available):
     ```bash
     kgr --env-file .env refresh --max-queue-seconds 300 --resubmit-on-queue-timeout --json
     ```
     When active holds drop to `0`, batch download everything cleanly:
     ```bash
     kgr --env-file .env download --key <k1> --key <k2> --type all --layout by-account --manifest --out <out-dir> --json
     ```
4. **Verify results & summarize:**
   - Read `<out-dir>/manifest.json` and inspect small output files under `<out-dir>/<alias>/outputs/<run_id>/`.
   - Include `run_id`, `account_alias`, `ref`, `version`, terminal `status`, and retrieved output paths/metrics in your report.

## Cancelling & Hard Safety Rules

- **Never print tokens:** Do not echo, inspect, or embed raw `KAGGLE_API_TOKEN*` values in commands or logs.
- **Cancel a stuck run:** Run `kgr cancel <run_id | --key KEY> [--resubmit] --json`.
- **Follow `next_action` and exit codes:** See [references/exit-codes.md](references/exit-codes.md) and [references/workflows.md](references/workflows.md). In particular, **exit `6` (`UNCERTAIN`) must NEVER be retried** — run `kgr recover <run_id> --json`.
