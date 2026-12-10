# Kaggle behavior

This is the reference for how Kaggle behaves as the Runner's provider, and for the limits that come from Kaggle rather than from the Runner. Evidence is kept in five categories so that a single observation is never presented as a guarantee:

1. [Provider contracts used by the Runner](#provider-contracts-used-by-the-runner): the API calls and fields the implementation depends on.
2. [Installed SDK behavior](#installed-sdk-behavior): properties of the pinned `kagglesdk 0.1.38`.
3. [Historical empirical observations](#historical-empirical-observations): tests made in November 2026 with the official Kaggle CLI 2.2.5, before the current Runner existed.
4. [Live validation of 1.0.0](#live-validation-of-100): what the released Runner observed on 2026-12-10.
5. [Unverified behavior](#unverified-behavior): what has not been established.

Account-specific numbers come from one Kaggle account. Other accounts, and the same account at another time, may differ. Experiment details are in [Capacity observations](capacity-observations.md).

## Provider contracts used by the Runner

All calls go to `https://api.kaggle.com/v1/<service>/<rpc>` with a bearer token.

| Purpose | RPC | Fields relied on |
|---|---|---|
| Authentication | `security.OAuthService/IntrospectToken` | `active`, `username` |
| Submission | `kernels.KernelsApiService/SaveKernel` | Response `ref`, `url`, `versionNumber`, `kernelId`, `error`, `invalid*Sources`, `invalidTags` |
| Exact-version status | `kernels.KernelsApiService/GetKernelSessionStatus` (with `version_label = vN`) | `status` |
| Recovery attribution | `kernels.KernelsApiService/GetKernel` (latest, then `vN`) | `metadata.currentVersionNumber`, `ref`, `id`, title, type, language, privacy, accelerator, internet, data sources, `machineShape`; `blob.slug`, `blob.source` |
| Logs and output | `kernels.KernelsApiService/ListKernelSessionOutput` (with `version_label`) | `log`, `files[].fileName`, `files[].url`, `nextPageToken` |
| GPU quota | `kernels.KernelsApiService/GetAcceleratorQuotaStatistics` | `quotaRefreshTime`, `gpuQuota.{totalTimeAllowed, timeUsed, timeReserved, minimumTimeAllowed}` |

The status values defined by the installed SDK are `QUEUED`, `RUNNING`, `COMPLETE`, `ERROR`, `CANCEL_REQUESTED`, `CANCEL_ACKNOWLEDGED` and `NEW_SCRIPT`. The Runner treats only `COMPLETE` and `ERROR` as terminal. A `COMPLETE` status does not mean the program succeeded technically: notebook subprocess failures can be swallowed, and outputs can be missing or wrong. Check the logs and outputs.

Kaggle's capacity refusal is an error message on `SaveKernel`, not a distinct status code. The Runner recognizes exactly `Maximum batch CPU|GPU session count of N reached` for the pool being submitted. Messages that mention both "GPU" and "quota" are classified as `GPU_QUOTA`. All other refusals are `REMOTE_REJECTED`.

## Installed SDK behavior

These properties were found in, or observed through, `kagglesdk 0.1.38`, the pinned dependency.

- **Importing `kaggle.api` authenticates.** The Runner uses the generated service clients only.
- **Duration corruption.** The SDK's `TimeDeltaSerializer` round-trip drops whole days. In a live test, `108000s` was reported as `21600s`, and `99017.006s` as the invalid `12617.6.0s`. The Runner parses the raw proto3 duration strings itself.
- **Omitted defaults.** Raw proto3 JSON omits empty repeated fields and false or zero values. `GetKernel` therefore omits empty `datasetDataSources` instead of returning `[]`, and the Runner treats absence as an empty list. SDK model objects would instead fill in defaults such as `QUEUED`, so the Runner reads raw response bodies to avoid inventing evidence.
- **Path-form reference.** `SaveKernel` returns `ref` as `/code/OWNER/SLUG`. The Runner strips the `/code/` prefix before comparing it.
- **CPU machine shape.** `GetKernel` reports `machineShape` as the literal string `"None"` for CPU kernels.
- **Framework case.** Model references are normalized by Kaggle (for example, `tensorFlow2` becomes `TensorFlow2`). Reference comparisons are case-insensitive.
- **Missing timeout readback.** `GetKernel` does not return `sessionTimeoutSeconds`. The Runner can send a timeout but cannot confirm the value Kaggle applied, and attribution does not depend on it. When the timeout is not set, the SDK omits the field and Kaggle's default session limit applies.
- **No remaining-quota field.** Kaggle reports allowed, used, reserved and minimum time, but not remaining time. The Runner calculates remaining time as allowed minus used.
- **Quota field descriptions.** The SDK describes `timeReserved` as "reserved by currently-running sessions" and the quota as a weekly window. `isPayToScaleEnabled` exists but is not interpreted by the Runner.
- **No usable cancellation.** `CancelKernelSession` requires a numeric `kernel_session_id`. No response used by the Runner exposes it, and the kernel ID and version number are not session IDs. The Runner offers no cancellation.

## Historical empirical observations

These observations come from experiments in November 2026 that used the official Kaggle CLI 2.2.5 with **private** notebooks, before the standalone Runner existed. They remain useful planning evidence, but they do not describe the current software's submission path, and they are not provider guarantees.

### Capacity limits

| Observation | Date | Evidence |
|---|---|---|
| CPU batch limit of 5 | 2026-11-27 | Five overlapping CPU executions; the sixth push was refused with `Maximum batch CPU session count of 5 reached.` |
| GPU (T4x2) batch limit of 2 | 2026-11-27 | Two overlapping GPU executions, each with two Tesla T4 devices; the third push was refused with `Maximum batch GPU session count of 2 reached.` |
| Mixed 5 CPU + 1 GPU running overlap | 2026-11-28 | Execution artifacts overlap from 04:57:54Z to 05:03:52Z |
| Mixed 5 CPU + 2 GPU accepted | 2026-11-28 | All seven were accepted; one GPU run stayed queued, so seven-way running overlap was **not** verified |

The capacity refusals were returned by the official CLI with process exit code 0 and no version. The exact texts are kept as sanitized fixtures in `tests/fixtures/`. One T4x2 notebook counts as one GPU session, not two.

### Queueing and scheduling

In the mixed test, an accepted GPU version stayed `QUEUED` from about 04:55Z until it started at about 06:23Z on 2026-11-28. That is more than 80 minutes, despite a 900-second requested session timeout. It then completed normally, and its logs and artifact were verified. No cancellation or replacement was attempted.

Conclusions:

- Acceptance does not mean the workload has started. Kaggle decides when queued work runs.
- The requested session timeout limits execution, not time spent queued.
- Status observations lag actual transitions, so observation times are not exact execution times.

### GPU quota

Historical official-CLI observations reported 30 GPU hours in total for the test account, with resets at `00:00:00Z` (for example, at `2026-11-28T00:00:00Z` and `2026-12-05T00:00:00Z`). Account-wide quota changes over a test window cannot be attributed precisely to individual runs, because other activity and accounting delays are invisible.

## Live validation of 1.0.0

The released Runner was validated live on 2026-12-10, using public, internet-enabled submissions on one account. The full record is in the [release report](archive/STANDALONE-RUNNER-RELEASE-REPORT.md) (historical).

| Area | Result |
|---|---|
| Authentication | Token introspection succeeded in every process; the principal matched |
| SaveKernel acceptance | 9 workloads accepted as version 1 (6 CPU, 3 GPU) |
| Exact-version attribution | The two smoke-test submissions returned uncertain receipts because of the path-form `ref` (fixed since). Both were attributed by `kgr recover` through `GetKernel` without being resent. |
| Accelerator | Every GPU run received two Tesla T4 devices |
| Attachments | Public datasets and models were mounted. Datasets appeared under `/kaggle/input/datasets/OWNER/SLUG/`. |
| Queueing | No queue delay was observed. Runs started 5 to 16 seconds after acceptance. |
| Concurrent execution | 4 CPU + 1 GPU executing simultaneously for about 88.8 seconds |
| HTTP 429 | One of six simultaneous `SaveKernel` requests received HTTP 429 with a 5-second retry delay. The Runner recorded provider backoff and did not retry. |
| Status, logs, output | Exact-version status, logs and outputs were retrieved for all 9 accepted runs, with SHA-256 recorded |
| GPU quota read | `totalTimeAllowed = 108000s` (30 h), `timeReserved = 0s`, refresh `2026-12-12T00:00:00Z`. Remaining time was calculated, not reported. |

No capacity refusal (`Maximum batch ... session count`) was observed in this validation.

## Unverified behavior

The following has **not** been established, and the Runner does not depend on it:

- Seven simultaneous remote executions (5 CPU + 2 GPU) on one account.
- Whether the CPU and GPU batch limits are fully independent, and whether there is a combined account limit.
- GPU quota exhaustion, the exact text of a `SaveKernel` quota refusal, and quota replenishment at `quotaRefreshTime`. These are tested offline only.
- Whether `quotaRefreshTime` updates immediately at the boundary, and whether every account has a weekly window.
- Whether `timeReserved` is later included in `timeUsed`.
- How Kaggle's rate limits are defined (scope, windows, thresholds) beyond the single observed 429.
- Whether Kaggle applies a requested `sessionTimeoutSeconds` exactly.
- Whether every accepted version becomes visible to `GetKernel` immediately. Recovery treats "not found" as unresolved, not as proof that nothing was submitted.
- Remote cancellation of any kind.
- Visibility of account-wide activity. The documented API offers no inventory of all active sessions, so browser sessions and other tools are invisible to the Runner.
