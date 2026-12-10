# Historical engineering archive

This directory keeps engineering documents from the development of KaggleCLI-Runner 1.0.0. They are retained as evidence and are **not** the current product specification. When an archived document conflicts with the maintained documentation or the source code, the maintained documentation and the code are authoritative.

The files were moved here from their original locations during 1.0.0 documentation standardization. Apart from the identifier sanitization described below, their contents were not changed. Some internal paths, test counts and commit references inside them describe the repository at the time they were written. For example, they refer to root-level file locations, to earlier test totals (58 or 72 tests), and to removed packages such as `kaggle_agent`. These references were deliberately left as written.

**Sanitized for public distribution.** Personal and environment-specific identifiers were replaced with placeholders: `<kaggle-user>` (Kaggle username), `<account-id>` (local Runner account ID), `<python311>` (interpreter directory), `<repo>` (repository checkout), `<validation-workspace>` (location of the evidence kept outside the repository) and `<other-project>` (an unrelated local project). Nothing else was changed. Technical findings, test counts, commit identities, run IDs, timings and quota readings are reproduced as originally recorded. Earlier Git history still contains the original values. This sanitization applies only to the current tree.

Command examples in these documents describe the maintainer's validation environment. Do not use them as installation instructions. Use the [README](../../README.md) and [Getting started](../getting-started.md) instead.

| File | Original location | Written | Purpose and historical context |
|---|---|---|---|
| [KaggleCLI-Runner-Design.md](KaggleCLI-Runner-Design.md) | repository root | 2026-12-10 | Final architecture review of the account-aware execution manager. It was a proposed design, not an implementation approval. Much of it was implemented, but the current behavior is defined by the code and the maintained documentation. |
| [SOFTWARE-CENTRIC-AUDIT.md](SOFTWARE-CENTRIC-AUDIT.md) | repository root | 2026-12-10 | Static source audit of baseline `1c38ee8`. It assessed whether the legacy agent infrastructure (objective engine, workers, conversation state) could be removed in favor of the standalone `kaggle_runner` package. |
| [SOFTWARE-CENTRIC-IMPLEMENTATION-REPORT.md](SOFTWARE-CENTRIC-IMPLEMENTATION-REPORT.md) | repository root | 2026-12-10 | Report on the removal of legacy agent code, the isolated offline test harness, regression transfer, and synthetic SQLite benchmarks. This was offline work only, with no Kaggle calls. |
| [regression-transfer.md](regression-transfer.md) | `docs/` | 2026-12-10 | Method-by-method disposition of the 107 legacy regression tests: ported, replaced by an invariant test, or deliberately retired. |
| [STANDALONE-RUNNER-RELEASE-REPORT.md](STANDALONE-RUNNER-RELEASE-REPORT.md) | repository root | 2026-12-10 | Live operational validation (CPU and GPU smoke and stress runs), wire-contract defects found and fixed, GPU quota lifecycle implementation, and final release verification (Section O, commits `f9de3bf` and `54062f1`). |

## Where the current information lives

| Topic | Maintained document |
|---|---|
| Module responsibilities, storage, concurrency, benchmarks | [Architecture](../architecture.md) |
| Run phases and recovery | [Execution lifecycle](../execution-lifecycle.md) |
| Resource pools, GPU quota, provider backoff | [Resource management](../resource-management.md) |
| Provider contracts and live observations | [Kaggle behavior](../kaggle-behavior.md) |
| Concurrency experiments | [Capacity observations](../capacity-observations.md) |
| Testing and release process | [Maintainer checklist](../maintainer-checklist.md) |
