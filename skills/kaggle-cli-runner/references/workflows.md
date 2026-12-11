# Standard Multi-Account & Agent Workflows

## 1. Team Onboarding & Fleet Health Check

```bash
kgr account sync --env-file .env --tag team --json
kgr --env-file .env slots --quota --json
kgr --env-file .env ledger gc --dry-run --json
```

## 2. Parallel Multi-Account Experiment Sweep

Omit `--account` and let `--strategy balanced` (or `least-used`) route across all eligible accounts automatically:

```bash
kgr --env-file .env submit exp1.py --compute cpu --key sweep-exp1 --timeout-seconds 900 --submitted-by agent --json
kgr --env-file .env submit exp2.py --compute cpu --key sweep-exp2 --timeout-seconds 900 --submitted-by agent --json
kgr --env-file .env submit exp3.py --compute gpu --key sweep-exp3 --timeout-seconds 1800 --submitted-by agent --json
```

Refresh fleet and auto-protect against >5 minute queue stalls:

```bash
kgr --env-file .env refresh --max-queue-seconds 300 --resubmit-on-queue-timeout --json
```

Batch download all sweep results organized per account with SHA-256 manifest:

```bash
kgr --env-file .env download --key sweep-exp1 --key sweep-exp2 --key sweep-exp3 --type all --layout by-account --manifest --out ./artifacts/sweep --json
```

Aggregate analytics across team members or accounts:

```bash
kgr --env-file .env stats --cached --group-by account --format markdown
kgr --env-file .env audit --event ROUTING_SELECTED --limit 25 --json
```

## 3. Recovering an `UNCERTAIN` Run (Exit Code `6`)

```bash
kgr --env-file .env recover <run_id> --json
```

Only if remote recovery fails repeatedly and you have dated UI confirmation:

```bash
kgr --env-file .env recover <run_id> --disposition ended-in-ui --evidence-at 2026-12-11T08:00:00Z --evidence "Confirmed stopped in Kaggle UI" --reason "API timeout" --json
```
