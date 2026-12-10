# Kaggle batch capacity observations

These are empirical results from the configured account and Kaggle CLI 2.2.5. They describe the account responses at the observation times; they are not a permanent Kaggle API contract or a guarantee of future capacity.

## CPU

- Five private CPU notebook commits were observed running concurrently.
- A sixth push for run `12251b1b-0713-4fac-802b-e53cc0da6d6f` was rejected at `2026-11-27T16:09:26.767625Z`.
- The process exit code was `0`; stdout was exactly `Kernel push error: Maximum batch CPU session count of 5 reached.` (sanitized fixture: `tests/fixtures/kaggle_cpu_commit_limit_stdout.txt`). No kernel version was returned. Versionless status returned HTTP 404, and a later kernel listing had only a placeholder private row with an empty reference.
- Result: five overlapping CPU executions were verified, and Kaggle reported a CPU batch session count limit of five at rejection time.

## T4x2 GPU

- Two private T4x2 submissions were accepted at `2026-11-27T17:03:36.183328Z` and `2026-11-27T17:03:43.638Z` (accepted run records: `8a5820f8-6f0d-49f0-91df-e63870376e7b` and `db3584b8-e3e4-4209-8370-7d88328d6a6e`).
- Their notebook artifacts record intersecting execution from `2026-11-27T17:04:03.105Z` to `2026-11-27T17:14:03.336Z`. Each notebook verified two Tesla T4 devices, completed the 600-second workload, and emitted 20 heartbeat messages. Both version-specific logs and expected JSON artifacts were downloaded and verified.
- A third push, run `6d44d14c-8c37-4b67-845a-ff66ace07314`, was rejected at `2026-11-27T17:03:49.775985Z`. The process exit code was `0`; stdout was exactly `Kernel push error: Maximum batch GPU session count of 2 reached.` (sanitized fixture: `tests/fixtures/kaggle_gpu_commit_limit_stdout.txt`). No version was returned. The list endpoint showed only a placeholder row, so remote existence of the rejected kernel is unconfirmed.
- Result: two overlapping T4x2 notebook executions were verified, and Kaggle reported a GPU batch session count limit of two at rejection time. Each T4x2 notebook counts as one session, not two slots.

## Mixed CPU/GPU Test A (2026-11-28, partial)

- Five CPU and two T4x2 GPU private commits were accepted as version 1 with Kaggle CLI exit code `0`. Each push response returned its unique kernel reference. There was no explicit capacity rejection.
- All five CPU notebooks and GPU run `4f0ef120-2483-4a4d-a9e5-fe561f828fe0` completed. Their logs and expected JSON artifacts were downloaded and verified. Each CPU log has 20 heartbeats and 600 seconds of workload. The GPU log has 20 heartbeats, verified two Tesla T4 devices, completed a GPU computation, and recorded 606.13 seconds of workload.
- The downloaded execution artifacts establish five CPU plus one GPU execution from `2026-11-28T04:57:54.754130Z` through `2026-11-28T05:03:52.085020Z` (six concurrent notebook sessions). The T4x2 run is one notebook session despite its two physical devices.
- GPU run `2b8ca6dc-f96b-4a51-90f3-9e96d45258b8` was accepted as version 1 but remained `KernelWorkerStatus.QUEUED` at its latest observation, `2026-11-28T05:56:53.664852Z`, 3,664 seconds after acceptance. Its locally configured 900-second queue deadline passed at `2026-11-28T05:10:49.574525Z`. At that observation no execution artifact or terminal outcome was available. It was excluded from the concurrent-execution count; no retry was made. It later completed naturally, as documented in [the follow-up](kaggle-behavior.md#queue-incident-and-cancellation).
- Therefore Test A has **not** established five CPU plus two GPU overlap. The reverse-order Test B was not run. The sanitized mixed-session fixture preserves the measured interval; historical local records are not required to use or test Runner.
- Kaggle quota refresh at `2026-11-28T05:16:50.285936Z` reported 30 total GPU quota-hours, 0.1739667 used, 29.83 remaining, and reset at `2026-12-05T00:00:00Z`. The preceding pre-test observation was 0.0 used at `2026-11-28T04:47:48.503678Z`, so the account-wide observed delta is 0.1739667 quota-hours. This is not an exact per-run attribution; external activity and delayed accounting are not observable. It is recorded separately from the conservative GPU device-hour test budget.
- A later refresh at `2026-11-28T05:48:26.017676Z` reported the same quota values. The installed Kaggle CLI has no `kernels cancel` command. Although its SDK exposes `CancelKernelSession`, that operation requires an integer `kernel_session_id`; the supported per-kernel/version status response contains only `status` and `failure_message`, and the save response exposes a separately named `kernel_id`. No supported response supplies a verified mapping to the cancellation session ID. The Runner records the timeout and blocks replacement rather than guessing or calling cancellation on an unverified ID.

## GPU quota snapshot

At the post-test refresh around `2026-11-27T17:15:24Z`, Kaggle reported 30 total GPU hours, 2.2944 used, and 27.71 remaining, with reset at `2026-11-28T00:00:00Z`. The observed usage delta from the experiment baseline was 0.5523 hours. Conservative booked usage for the authorized staged tests was 1.6667 hours of a 5.0-hour ceiling. Quota is time allowance, not a session count or accelerator provisioning guarantee.

## Scope and confidence

The limits above are directly reported in Kaggle CLI submission responses and corroborated by observed running notebooks. The saved run JSON files retain sanitized command results, status history, output download manifests and hashes. Downloaded files from this experiment have since been removed from the active workspace during repository consolidation; the records preserve that they were retrieved and verified, but the actual local artifact bytes are no longer present.

The installed CLI/SDK does not expose a reliable account-wide inventory of active sessions. Interactive browser sessions and external notebook activity may be absent from local records. Mixed execution is verified at five CPU plus one T4x2 GPU; five CPU plus two GPU, Test B order effects, complete pool independence, and any combined account-wide ceiling remain unverified. Do not infer current availability from these historical limits.
