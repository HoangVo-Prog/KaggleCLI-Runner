# Kaggle Behavior & Live Validation

This document records how Kaggle's APIs behave with `kgr`, quirks in `kagglesdk==0.1.38`, and empirical results from live concurrency tests. Provider observations reflect one test account at specific times and are **not** Kaggle SLA guarantees.

## Provider contracts (`kagglesdk==0.1.38`)

All RPCs target `https://api.kaggle.com/v1/<service>/<rpc>` with a bearer token:

| Purpose | RPC | Relied-on fields |
|---|---|---|
| Token check | `security.OAuthService/IntrospectToken` | `active`, `username` |
| Submit | `kernels.KernelsApiService/SaveKernel` | `ref`, `url`, `versionNumber`, `kernelId`, `error`, `invalid*Sources`, `invalidTags` |
| Status | `kernels.KernelsApiService/GetKernelSessionStatus` (`version_label=vN`) | `status` |
| Recovery | `kernels.KernelsApiService/GetKernel` (latest & `vN`) | `currentVersionNumber`, `ref`, `id`, metadata fields, `machineShape`, `blob.slug`, `blob.source` |
| Logs & output | `kernels.KernelsApiService/ListKernelSessionOutput` (`version_label=vN`) | `log`, `files[].fileName`, `files[].url`, `nextPageToken` |
| GPU quota | `kernels.KernelsApiService/GetAcceleratorQuotaStatistics` | `quotaRefreshTime`, `gpuQuota.{totalTimeAllowed, timeUsed, timeReserved, minimumTimeAllowed}` |

### Observed SDK & API quirks

- **Ambient auth on `kaggle.api`:** Importing `kaggle.api` triggers credential discovery on import; `kgr` uses only the generated service clients.
- **`TimeDeltaSerializer` day-truncation bug:** `kagglesdk 0.1.38` corrupts durations $\ge 24\text{ h}$ (`108000s` became `21600s`; `99017.006s` became `12617.6.0s`). `kgr` parses raw proto3 duration strings directly.
- **Omitted proto3 defaults:** Empty repeated fields and zero/false values are omitted in raw JSON (`GetKernel` omits empty `datasetDataSources`); `kgr` avoids SDK model defaults that invent states like `QUEUED`.
- **Path-form `ref` & CPU `machineShape`:** `SaveKernel` returns `ref: "/code/OWNER/SLUG"` (stripped by `kgr`), and CPU `GetKernel` returns `machineShape: "None"`.
- **Normalized model frameworks:** Kaggle normalizes framework casing (e.g. `tensorFlow2` $\to$ `TensorFlow2`), so `kgr` compares attachment refs case-insensitively.
- **No timeout readback:** `GetKernel` does not return `sessionTimeoutSeconds`. Timeout cannot be verified after submission.
- **Proto3 omitted `QUEUED` status:** Right after `SaveKernel`, `GetKernelSessionStatus` returns HTTP `200 {}` (proto3 omits default enum `0 == KernelWorkerStatus.QUEUED`). `Adapter.status()` maps empty non-error status replies to `'QUEUED'`.
- **`CancelKernelSession` vs `DeleteKernel` (verified live `2026-12-11`):**
  - `CancelKernelSession` (`POST /v1/kernels.KernelsApiService/CancelKernelSession`) requires a numeric `kernel_session_id` absent from all public lookup RPCs (`SaveKernel`, `GetKernel`, `ListKernels`, `ListKernelSessionOutput`) and returns **HTTP `403 PERMISSION_DENIED`** (`Permission 'kernelSessions.cancel' was denied`) on standard API tokens.
  - Because every `kgr` run uses a unique per-run slug (`run-<uuid>`), calling **`DeleteKernel`** on an active `RUNNING`/`QUEUED` run returns **HTTP `200 {}`** and immediately frees Kaggle's concurrency slot (verified live with 5+1 CPU saturation: `Maximum batch CPU session count of 5 reached.` cleared within `3.36 s` of `DeleteKernel`, accepting a replacement `SaveKernel` at `version 1`). Subsequent `DeleteKernel` or status reads on a deleted kernel return `403 PERMISSION_DENIED`.

## Live concurrency & stress validation

All Runner live tests used public, internet-enabled synthetic workloads (`--timeout-seconds 300`) on one Kaggle account.

### 7-way live stress test (`2026-12-11`, `v1.0.0` / `v1.1.0` baseline)

Seven independent `kgr submit` processes (**5 CPU + 2 GPU**) launched simultaneously at `04:13:55.9Z`:

| Measure | Observed result |
|---|---|
| Overlapping outbound `SaveKernel` RPCs | **7 of 7** in a `0.6383 s` common window (`04:14:03.994Z` – `04:14:04.633Z`) |
| Provider acceptance | **7 of 7** accepted at `version 1` (`0` HTTP 429s) |
| Peak local holds | `5/5` CPU, `2/2` GPU (`7/7` total) |
| Remote execution overlap (in-kernel clocks) | **7-way overlap (5 CPU + 2 GPU) for `77.492 s`** (`04:14:22.423Z` – `04:15:39.915Z`) |
| Execution duration per kernel | CPU: `90.691–90.913 s`; GPU: `93.457–96.385 s` |
| GPU hardware & attachments | Both GPU runs saw `2 × Tesla T4` (`torch 2.11.0+cu130`), loaded `saved_model.pb` (`serving_default`), mounted `Iris.csv` & `Titanic-Dataset.csv`, and verified outbound HTTPS |
| Mid-flight offline persistence | Fresh `kgr slots --cached` read `5/5` CPU, `2/2` GPU with zero network calls |
| Mid-flight replay protection | Re-submitting `cpu01` with `--key` returned the original `run_id` (`exit 0`) with `0` RPCs |
| Live overflow probes (`LOCAL_CAPACITY`) | 6th CPU and 3rd GPU submissions exited `4` (`LOCAL_CAPACITY`) with `0` `SaveKernel` sends |
| Terminal completion & release | `7/7` reached `FINISHED / COMPLETE`; holds returned to `0/5` CPU and `0/2` GPU |
| Exact-version artifact retrieval | Logs and output JSONs retrieved for all 7 runs with SHA-256 manifests |
| GPU quota delta (`GetAcceleratorQuotaStatistics`) | `99083.97 s` $\to$ `99315.031 s` (`+231.061 s` across both GPU runs; `8684.969 s` remaining of `108000 s`) |

### Earlier live validation (`2026-12-10`, `v1.0.0`)

During the 2026-12-10 stress wave (5 CPU + 2 GPU), one GPU `SaveKernel` received **HTTP 429** (`Retry-After: 5s`), triggering `kgr`'s persistent account backoff so a concurrent CPU process failed locally with `RATE_LIMIT` (exit `7`) without sending. The remaining **5 runs (4 CPU + 1 GPU)** overlapped for ~`88.8 s` and completed cleanly. Two smoke runs that hit `UNCERTAIN_RECEIPT` before the `/code/` `ref` fix were recovered via `kgr recover` (`GetKernel` exact match) without resubmission.

### Historical official-CLI observations (`2026-11`, `kaggle 2.2.5`)

- Observed batch refusal strings: `Maximum batch CPU session count of 5 reached.` and `Maximum batch GPU session count of 2 reached.` (preserved as fixtures in `tests/fixtures/`).
- Observed a `QUEUED` GPU notebook wait > 80 minutes before starting (`04:55Z` $\to$ `06:23Z`) despite a 900 s timeout, showing session timeout bounds execution time rather than queue wait time.

## Unverified behavior

- Cross-platform Linux live execution is architecturally identical (`kagglesdk` over HTTPS) and verified via the Linux offline/POSIX-lock test suite; live Kaggle submissions in the tables above were dispatched from Windows.
- GPU quota exhaustion, exact `SaveKernel` quota-refusal wording, and automatic post-`quotaRefreshTime` replenishment have been verified offline only.
- `timeReserved` accounting relative to `timeUsed`, `isPayToScaleEnabled`, and Kaggle's rate-limit burst thresholds are not specified by Kaggle.
- Kaggle sessions started outside `kgr` (web UI or other tools) are invisible to `kgr`.
