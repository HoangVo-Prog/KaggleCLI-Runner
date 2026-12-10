# Capacity observations

This is the empirical record of capacity and concurrency experiments. It describes what one Kaggle account returned at specific times. It is not a Kaggle contract and does not predict current availability. The resulting admission rules are in [Resource management](resource-management.md), and provider behavior is summarized in [Kaggle behavior](kaggle-behavior.md).

## What is being measured

Several different things are easily confused:

| Measure | Meaning | Who controls it |
|---|---|---|
| Local holds | Runs that the Runner counts against a pool | Runner |
| Overlapping outbound requests | `SaveKernel` HTTP requests in flight at the same moment | Runner and network |
| Provider acceptance | Kaggle returned a kernel version for the request | Kaggle |
| Remote execution overlap | Kernels actually executing at the same time, measured from in-kernel timestamps | Kaggle |
| Terminal completion | Kaggle reported `COMPLETE` or `ERROR` | Kaggle |

A count for one measure does not establish the others. For example, seven accepted workloads do not prove seven-way execution overlap.

## Summary

| Experiment | Evidence type | Result |
|---|---|---|
| CPU limit test (2026-11-27) | Live, historical, official CLI | 5 CPU executing together; the sixth was refused by Kaggle |
| GPU limit test (2026-11-27) | Live, historical, official CLI | 2 T4x2 GPU executing together; the third was refused by Kaggle |
| Mixed test A (2026-11-28) | Live, historical, official CLI | 7 accepted; **6-way** execution overlap verified (5 CPU + 1 GPU) |
| Seven-process transport test | **Offline**, mocked HTTP | 7 concurrent `SaveKernel` requests from 7 processes; local admission correct |
| Runner 1.0.0 stress test (2026-12-10) | Live, current Runner | 5 of 7 accepted; **5-way** execution overlap (4 CPU + 1 GPU) for about 88.8 s |

Seven simultaneous remote executions have **not** been verified in any experiment.

## Historical live experiments (official Kaggle CLI 2.2.5)

These tests ran before the standalone Runner existed. They used the official Kaggle CLI with private notebooks and 600-second heartbeat workloads.

### CPU limit (2026-11-27)

- Five CPU notebook commits were observed running concurrently.
- A sixth push was refused at `2026-11-27T16:09:26Z` with `Kernel push error: Maximum batch CPU session count of 5 reached.` (sanitized fixture: `tests/fixtures/kaggle_cpu_commit_limit_stdout.txt`). The CLI exited with code 0, and no version was returned.

### GPU limit (2026-11-27)

- Two T4x2 submissions were accepted at about `17:03:36Z` and `17:03:43Z`. Their in-kernel timestamps overlap from `17:04:03Z` to `17:14:03Z`. Each notebook detected two Tesla T4 devices and completed its 600-second workload.
- A third push was refused at `17:03:49Z` with `Kernel push error: Maximum batch GPU session count of 2 reached.` (sanitized fixture: `tests/fixtures/kaggle_gpu_commit_limit_stdout.txt`).
- One T4x2 notebook is one GPU session, not two.
- The account reported 30 GPU hours in total, 2.29 used, with a reset at `2026-11-28T00:00:00Z`. The observed usage increase during the experiment was 0.55 hours.

### Mixed test A (2026-11-28)

- Five CPU and two GPU commits were all accepted as version 1. Kaggle returned no capacity refusal.
- Execution artifacts show five CPU and one GPU executing together from `04:57:54.754Z` to `05:03:52.085Z`. This is the **maximum verified historical overlap: six notebooks**.
- The second GPU run stayed `QUEUED` from acceptance (about `04:55:49Z`) until it started at about `06:23:30Z`, despite a 900-second requested timeout. It then completed normally, and its log and artifact were verified (artifact SHA-256 `30de556e514972bded866fb36517a5d9d4b6c614b41de4018dd04a70dc07c3f1`). No cancellation or resubmission was made.
- The reverse-order test B was not run.
- The quota reading after the test showed 30 hours in total, 0.17 used, with a reset at `2026-12-05T00:00:00Z`. Account-wide quota changes cannot be attributed to individual runs.

The downloaded artifact files from these experiments are no longer in the repository; the retained records and fixtures preserve the measured intervals and hashes.

## Offline evidence

### Seven-process transport concurrency

`tests/test_runner_transport_concurrency.py` starts seven independent `python -m kaggle_runner submit` processes (5 CPU, 2 GPU) against one ledger. Only the HTTP send is replaced by a synthetic provider. The real adapter, SDK client and transport all run, and sockets are denied.

Verified offline:

- Seven distinct run IDs and process IDs, with seven `SaveKernel` requests in flight at the same time.
- Exactly one `SaveKernel` per admitted run. A sixth CPU and a third GPU submission were refused with `LOCAL_CAPACITY` and sent nothing.
- The ledger stayed writable while all seven requests were blocked, which proves no SQLite transaction spans a send.
- Independent pool saturation in both orders, persistent holds across restarts, and exactly one replacement admitted after one terminal release.

This shows that the Runner itself admits and sends a 5 + 2 mix correctly. It says nothing about whether Kaggle will accept or execute that mix.

## Runner 1.0.0 live validation (2026-12-10)

All submissions were public and internet-enabled. They used short heartbeat workloads (about 100 seconds) with a requested timeout of 300 seconds. The full record is in the [release report](archive/STANDALONE-RUNNER-RELEASE-REPORT.md#e-live-stress-validation) (historical).

### Stress wave

Seven independent `kgr submit` processes (5 CPU, 2 GPU) started at `08:30:21.8Z`.

| Measure | Result |
|---|---|
| Overlapping outbound `SaveKernel` requests | 6, within a common window of 0.33 s |
| Peak local holds | 6 (4 CPU + 2 GPU) |
| HTTP 429 | 1, on a GPU `SaveKernel` (`Retry-After` 5 s). That run became `REJECTED` (`RATE_LIMIT`) and its hold was released. |
| Withheld submission | 1 CPU process was refused locally with `RATE_LIMIT` during the recorded provider backoff, and sent nothing |
| Provider acceptance | 5 (4 CPU + 1 GPU), all version 1 |
| Remote execution overlap | **4 CPU + 1 GPU for about 88.8 s** (`08:30:43.908Z` to `08:32:12.702Z`, in-kernel clocks) |
| Terminal completion | All 5 `COMPLETE`; exact-version logs and outputs retrieved with SHA-256 |
| Restart persistence | A new process read the same holds (CPU 4/5, GPU 1/2) from the ledger without remote calls |

In-kernel timestamps come from different Kaggle hosts, so the edges of the overlap window have some clock uncertainty. The 88-second overlap is far larger than any plausible skew. The Runner did not retry the rate-limited request, so this wave did not test seven-way execution.

### Slot reuse

After all holds were released (CPU 0/5, GPU 0/2), one CPU and one GPU submission were sent concurrently at `08:55:02Z`. Both were accepted as new kernels at version 1, executed (the GPU run with two Tesla T4 devices) and completed. Their artifacts were retrieved.

These two submissions omitted `--key` and `--timeout-seconds` because of a mistake in the validation procedure, not a Runner defect. Kaggle's default session limit therefore applied. Both workloads ran for less than 50 seconds.

### Not observed in this validation

- A Kaggle capacity refusal (`Maximum batch ... session count`).
- A live `LOCAL_CAPACITY` refusal, because the pools never reached 5/5 and 2/2 at the same time. This is covered offline.
- Remote queueing delays.
- Seven-way remote execution.
