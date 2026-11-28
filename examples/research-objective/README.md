# Two-condition IRRA objective (settings-only templates)

These templates illustrate how Codex transforms a single notebook request into two independent conditions. They are not live run records and are deliberately not ready for submission. They do not authorize GPU time or internet access.

Copy the files into a new, uniquely named `.kaggle-agent/objectives/<objective-id>/` directory. Do not run from this tracked example directory, because the Runner writes `[runtime]` to experiment TOMLs. Resolve the source revision, preserve the original notebook and generate both variants under `notebooks/`. Use the same stable config paths for the lifetime of the objective.

Before preparation, fill in each config's measured/estimated and authorized runtime limit, authorized cumulative GPU budget (or named authorized shared cap), explicit internet setting for the chosen setup, and real expected outputs. The commented fields are intentional: preparation should fail until the required notebook and runtime are supplied. Set a unique task ID if a shared cap is used. Update the objective manifest with the real source revision and user authorization; do not copy its pending values as approval.

Both conditions use the same Kaggle attachment but select different datasets inside the notebook. See [the IRRA walkthrough](../../docs/workflow.md#8-worked-example-irra-on-cuhk-pedes-and-icfg-pedes). The `execution-result.json` example is a proposed output contract, not an existing output of the original notebook: implement and verify it or replace it with the real required output names. Verify actual logs, metrics and checkpoints, not merely this file's presence.
