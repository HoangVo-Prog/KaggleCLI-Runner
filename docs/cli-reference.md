# `kgr` CLI reference

Use `kgr COMMAND --help` for exact syntax. All commands accept `--json` **after** the command. JSON schema 1 includes `operation`, `success`, `reason_code`, `generated_at`, `account` and `run_id`; unavailable values are null. `generated_at` dates the local result, not an observation at Kaggle.

- `configure --owner NAME [--cpu-limit N] [--gpu-limit N]`: register the single principal or change that principal’s limits within 0–5 and 0–2. Lowering a limit does not terminate or release existing runs.
- `auth check`: verify the bearer for the configured username. No credential material is returned.
- `validate FILE --compute cpu|gpu`: offline validation, identity and generated execution settings. No ledger or credential required.
- `submit FILE --compute cpu|gpu`: submit once. Like `validate`, accepts repeated `--dataset OWNER/DATASET`, repeated `--model OWNER/MODEL/FRAMEWORK/VARIATION/VERSION` and a positive `--timeout-seconds N`. Timeout requests execution time, not a queue deadline. GPU requests `NvidiaTeslaT4`. All requests are public and internet-enabled. Optional `--key KEY` enables local replay; changing input under that key is a conflict.
- `slots [--cached] [--quota] [--details]`: show both pools, reservations, occupancy, cooldown and local free capacity. Details are included by default; `--details` explicitly requests the same view. `--quota` is the explicit GPU quota refresh (see below) and is incompatible with cached mode.
- `list [--compute cpu|gpu] [--since TIME] [--until TIME] [--limit N]`: local history only. `--cached` is accepted but redundant.
- `status RUN_ID` or `status --key KEY`: reconcile one run, or add `--cached` for the last local record.
- `refresh [RUN_ID]`: bounded foreground reconciliation of one run or the account’s outstanding rows. Never resubmits.
- `logs RUN_ID [--out FILE]`: exact version log text or a new saved file. Missing logs do not establish termination.
- `output RUN_ID [--out DIRECTORY]`: retrieve exact version artifacts. Use a fresh directory. Inspect the downloaded manifest; no files are executed or unpacked.
- `recover RUN_ID`: targeted reconciliation. An HTTP 404 or missing snapshot does not prove the workload was not submitted.
- `report [--cached] [--compute cpu|gpu] [--since TIME] [--until TIME] [--limit N]`: counts and recent runs for the selected history, alongside both current pools. Date range is half-open on local creation time; use ISO 8601 with a time zone. Limit applies to displayed rows only (default 10).

## GPU quota

GPU quota is account execution time, separate from GPU slots (concurrent holds) and from provider rate limiting (account-wide `RATE_LIMIT` backoff). `slots`, `report`, `list` and `refresh` (without a run ID) all return the same persisted `gpu_quota` snapshot: `account_id`, `category` (`gpu`), `total_seconds`, `used_seconds`, `reserved_seconds`, `minimum_seconds`, `remaining_seconds` (total minus used), `refresh_at` (provider `quotaRefreshTime`), `observed_at`, `age_seconds`, `freshness` (`never_observed`, `fresh` up to 300 s, `stale`), `availability` (`available`, `exhausted`, `unknown`), `source` (`GetAcceleratorQuotaStatistics`, `SaveKernel` or null), `refresh_due`, `recheck_due`, `last_read_error` and `exhausted_by`. A value Kaggle did not report is null; nothing is assumed about weekly allowance or reset day.

Only `slots --quota` queries Kaggle quota, and is how you refresh it. Concurrent `--quota` calls for one account are single-flight; waiters reuse the recorded result. `slots --cached`, `report --cached` and `list` read the ledger only; `slots`, `report` and `refresh` reconcile runs but do not read quota. A failed read is recorded in `last_read_error` and never changes availability.

`submit --compute gpu` does not query quota normally. It is rejected locally with `GPU_QUOTA_EXHAUSTED` (exit 4, no send) while the latest provider evidence says exhausted: a quota observation with zero remaining, or a SaveKernel quota refusal. After the provider-reported `refresh_at` passes, the next GPU submit makes one targeted recheck per refresh boundary; only a provider observation with remaining time reopens GPU submission. Local time never restores quota. Stale or unknown observations are reported but do not block; Kaggle remains authoritative at SaveKernel. CPU submission is never affected, and the Runner never resubmits after a refresh.

## Report and errors

`accepted_ever` overlaps later outcomes; do not add it to the disjoint phase/status counts. `attributed_at` (legacy field alias `accepted_at`) is the time acceptance became known locally. It may be much later than a provider save. `url` is the canonical link for a confirmed identity; `provider_url` is the sanitized link from a receipt when retained, not a prediction. `observed_at` dates the last good version status. `observation_freshness` distinguishes never observed, last known and stale after a read error. Neither dispatch nor observation time is an execution endpoint. Without exact execution endpoints `started_at`, `ended_at`, `duration_seconds` and provider acceptance time are null. A partial report can still contain useful local state: inspect `partial`, `errors` and their run IDs, not just the process exit.

Exit codes: **0** inspection succeeded or save confirmed (a successfully observed remote `ERROR` is still a successful inspection); **2** invalid arguments/configuration; **3** authentication/permission; **4** local or provider capacity or GPU quota, distinguished by reason; **5** busy/conflict; **6** uncertain send; **7** provider/read/retrieval error; **8** unsupported; **9** accepted with a known contract mismatch; **10** storage/integrity. Local rejection and provider refusal are different outcomes. Use `reason_code` and `run_id` when handling failures.

## Stranded holds

First run `recover RUN_ID` and inspect the exact identity, ledger and provider UI. Never use elapsed time or an empty listing as evidence. An operator disposition requires `--disposition ended-in-ui|not-submitted|pool-drained --evidence-at UTC --evidence DETAIL --reason TEXT`. Supply an actual dated observation for this run; do not put tokens or signed URLs in evidence. A disposition is an operator decision, not a provider receipt. If evidence is insufficient, keep the hold.

For exceptional drainage, `recover --pause cpu|gpu --reason TEXT` fences that pool. Exclude live senders, obtain UI/support evidence covering stranded IDs **after** the fence, reconcile and resolve individually. `recover --resume cpu|gpu --fenced-at UTC --evidence-at UTC --evidence DETAIL` requires the matching fence timestamp. Do not unfence based on a stale backup or an assumed cancellation.
