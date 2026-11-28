import argparse
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from kaggle_agent import cli


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.old_runs, self.old_work, self.old_data, self.old_root, self.old_env = cli.RUNS, cli.WORK, cli.DATA, cli.ROOT, cli.ENV_FILE
        cli.DATA = root / ".kaggle-agent"
        cli.RUNS = cli.DATA / "runs"
        cli.WORK = cli.DATA / "work"
        cli.ROOT = root
        cli.ENV_FILE = root / ".env"
        self.source = root / "input.ipynb"
        self.notebook = {
            "cells": [{"cell_type": "code", "source": ["print('ok')"], "outputs": ["kept"]}],
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
        }
        self.source.write_text(json.dumps(self.notebook), encoding="utf-8")

    def tearDown(self):
        cli.RUNS, cli.WORK, cli.DATA, cli.ROOT, cli.ENV_FILE = self.old_runs, self.old_work, self.old_data, self.old_root, self.old_env
        self.temp.cleanup()

    def prepare(self):
        return cli.prepare(argparse.Namespace(
            notebook=str(self.source), kernel="tester/smoke-run", title="Smoke test",
            compute="cpu", gpu_type="NvidiaTeslaT4", dataset=["owner/data"],
            model=["owner/model/instance/version"], internet=False,
        ))

    def test_prepare_preserves_input_and_records_private_cpu_metadata(self):
        before = cli.digest(self.source)
        run = self.prepare()
        metadata = json.loads((Path(run["workdir"]) / "kernel-metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(before, cli.digest(self.source))
        self.assertEqual(run["notebook_sha256"], before)
        self.assertTrue(metadata["is_private"])
        self.assertFalse(metadata["enable_gpu"])
        self.assertFalse(metadata["enable_internet"])
        self.assertEqual(metadata["dataset_sources"], ["owner/data"])
        self.assertEqual(metadata["model_sources"], ["owner/model/instance/version"])

    @patch("kaggle_agent.cli.run_cli")
    def test_ambiguous_push_is_persisted_and_cannot_be_repeated(self, run_cli):
        run = self.prepare()
        run_cli.return_value = {
            "exit_code": None, "stdout": "", "stderr": "lost response",
            "timed_out": True, "timeout_seconds": 1,
        }
        submitted = cli.submit(argparse.Namespace(run_id=run["run_id"], local_timeout=1))
        self.assertEqual(submitted["state"], "uncertain")
        self.assertIsNone(submitted["version"])
        with self.assertRaisesRegex(ValueError, "prevent duplicates"):
            cli.submit(argparse.Namespace(run_id=run["run_id"], local_timeout=1))
        self.assertEqual(run_cli.call_count, 1)

    @patch("kaggle_agent.cli.run_cli")
    def test_confirmed_push_pins_version_for_followup(self, run_cli):
        run = self.prepare()
        run_cli.return_value = {
            "exit_code": 0, "stdout": "Kernel version 7 successfully pushed. Please check progress.",
            "stderr": "", "timed_out": False,
        }
        submitted = cli.submit(argparse.Namespace(run_id=run["run_id"], local_timeout=10))
        self.assertEqual(submitted["state"], "submitted")
        self.assertEqual(submitted["version"], 7)

    def test_diagnostics_redact_common_secret_fields(self):
        text = cli.sanitize("api_key=abc123 token: xyz authorization: Bearer bearer123")
        self.assertNotIn("abc123", text)
        self.assertNotIn("xyz", text)
        self.assertNotIn("bearer123", text)

    @patch("kaggle_agent.cli.run_cli")
    def test_interrupted_submitting_state_can_be_reconciled_but_not_retried(self, run_cli):
        run = self.prepare()
        run["state"] = "submitting"
        cli.save(run)
        run_cli.return_value = {"exit_code": 0, "stdout": "[]", "stderr": "", "timed_out": False}
        checked = cli.reconcile(argparse.Namespace(run_id=run["run_id"], version=None, timeout=5))
        self.assertEqual(checked["state"], "uncertain")
        with self.assertRaisesRegex(ValueError, "prevent duplicates"):
            cli.submit(argparse.Namespace(run_id=run["run_id"], local_timeout=5))
        self.assertEqual(run_cli.call_count, 1)

    @patch("kaggle_agent.cli.run_cli")
    def test_output_is_version_scoped_and_hashed(self, run_cli):
        run = self.prepare()
        run["state"], run["version"] = "submitted", 9
        run["expected_outputs"] = ["result.txt"]
        cli.save(run)

        def download(command, timeout):
            target = Path(command[command.index("--path") + 1])
            target.mkdir(parents=True, exist_ok=True)
            (target / "result.txt").write_text("done", encoding="utf-8")
            return {"exit_code": 0, "stdout": "Downloaded", "stderr": "", "timed_out": False}

        run_cli.side_effect = download
        fetched = cli.observe(argparse.Namespace(run_id=run["run_id"], timeout=10), "output")
        evidence = fetched["observations"][-1]
        self.assertIn("tester/smoke-run/9", run_cli.call_args.args[0])
        self.assertEqual(evidence["files"][0]["path"], "result.txt")
        self.assertEqual(evidence["files"][0]["size_bytes"], 4)
        self.assertEqual(len(evidence["files"][0]["sha256"]), 64)
        self.assertEqual(evidence["expected_outputs"], {
            "expected": ["result.txt"], "found": ["result.txt"], "missing": [], "verified": True,
        })

    def test_full_kaggle_urls_resolve_to_cli_resource_references(self):
        self.assertEqual(cli.dataset_reference("https://www.kaggle.com/datasets/owner/tiny-data/"), "owner/tiny-data")
        self.assertEqual(
            cli.model_references("https://www.kaggle.com/models/owner/demo/keras/tiny/versions/3"),
            ("owner/demo/keras/tiny", "owner/demo/keras/tiny/3", "tiny", "3"),
        )
        self.assertEqual(
            cli.model_references("https://www.kaggle.com/models/owner/demo/keras/tiny/3")[1],
            "owner/demo/keras/tiny/3",
        )
        with self.assertRaises(ValueError):
            cli.dataset_reference("https://example.com/datasets/owner/data")

    def test_queued_attempt_times_out_without_satisfying_execution_establishment(self):
        root = self.source.parent
        config = root / "queued.toml"
        config.write_text('[experiment]\nname="Queued Test"\nnotebook="input.ipynb"\ncompute="cpu"\nruntime_limit_seconds=900\n', encoding="utf-8")
        run = {
            "schema_version": 2, "run_id": "queued-run", "created_at": "2026-11-28T00:00:00+00:00",
            "updated_at": "2026-11-28T00:00:00+00:00", "state": "submitted",
            "experiment_name": "Queued Test", "experiment_config": str(config),
            "experiment": {"experiment": {"runtime_limit_seconds": 900}},
            "experiment_id": "queued-experiment", "kernel": "tester/queued-run", "version": 1,
            "notebook": str(self.source), "notebook_sha256": "hash", "compute": "cpu",
            "runtime_limit_seconds": 900, "queue_timeout_seconds": None, "queue_retry_limit": 3,
            "submission": {"accepted_at": "2026-11-28T00:00:00+00:00", "result": {"exit_code": 0}},
            "observations": [], "outputs": None,
            "queue": {"status": "not_queued", "retry_count": 0, "cancellation_status": "not_requested"},
            "expected_outputs": [], "attachments": {"datasets": [], "models": []},
            "execution_copy": str(self.source), "workdir": str(root),
            "visibility": {"requested": "private", "confirmed": "unknown"},
        }
        cli.save(run)
        response = {"exit_code": 0, "stdout": 'tester/queued-run/1 has status "KernelWorkerStatus.QUEUED"\n',
                    "stderr": "", "timed_out": False, "elapsed_seconds": 1.0}
        with patch("kaggle_agent.cli.run_cli", return_value=response), \
             patch("kaggle_agent.cli.now", return_value="2026-11-28T00:20:00+00:00"):
            updated = cli.observe(argparse.Namespace(run_id="queued-run", timeout=10), "status")
        self.assertEqual(updated["latest_remote_status"], "KernelWorkerStatus.QUEUED")
        self.assertEqual(updated["runtime_state"], "queue_timeout_reached")
        self.assertTrue(updated["queue"]["timeout_reached"])
        self.assertEqual(updated["queue"]["effective_timeout_seconds"], 900)
        document = __import__("tomllib").loads(config.read_text(encoding="utf-8"))
        self.assertFalse(document["runtime"]["phase1_execution_established"])
        self.assertEqual(document["runtime"]["phase2_status"], "incomplete")
        self.assertEqual(document["runtime"]["latest_remote_status"], "KernelWorkerStatus.QUEUED")

    def test_remote_status_normalization_preserves_distinct_kaggle_terminal_states(self):
        self.assertEqual(cli.normalized_remote_state("KernelWorkerStatus.QUEUED"), "queued")
        self.assertEqual(cli.normalized_remote_state("KernelWorkerStatus.RUNNING"), "running")
        self.assertEqual(cli.normalized_remote_state("KernelWorkerStatus.COMPLETE"), "completed")
        self.assertEqual(cli.normalized_remote_state("KernelWorkerStatus.ERROR"), "failed")
        self.assertEqual(cli.normalized_remote_state("KernelWorkerStatus.CANCEL_REQUESTED"), "cancellation_requested")
        self.assertEqual(cli.normalized_remote_state("KernelWorkerStatus.CANCEL_ACKNOWLEDGED"), "cancellation_acknowledged")

    def test_phase_two_requires_complete_status_inspected_logs_outputs_and_environment(self):
        root = self.source.parent
        config = root / "complete.toml"
        config.write_text('[experiment]\nname="Completion Test"\nnotebook="input.ipynb"\ncompute="cpu"\nexpected_outputs=["result.json"]\n', encoding="utf-8")
        output_dir = cli.DATA / "outputs" / "complete-run"
        output_dir.mkdir(parents=True)
        result_path = output_dir / "result.json"
        log_path = output_dir / "kernel.log"
        result_path.write_text('{"status":"complete"}', encoding="utf-8")
        log_path.write_text("execution completed\n", encoding="utf-8")
        run = {
            "schema_version": 2, "run_id": "complete-run", "created_at": "2026-11-28T00:00:00+00:00",
            "updated_at": "2026-11-28T00:00:00+00:00", "state": "remote_completed",
            "experiment_name": "Completion Test", "experiment_config": str(config),
            "experiment": {"experiment": {"runtime_limit_seconds": 900}}, "experiment_id": "complete-experiment",
            "kernel": "tester/complete-run", "version": 1, "notebook": str(self.source),
            "notebook_sha256": "hash", "compute": "cpu", "runtime_limit_seconds": 900,
            "expected_outputs": ["result.json"], "attachments": {"datasets": [], "models": []},
            "outputs": str(output_dir), "execution_copy": str(self.source), "workdir": str(root),
            "visibility": {"requested": "private", "confirmed": "unknown"},
            "submission": {"accepted_at": "2026-11-28T00:00:00+00:00", "result": {"exit_code": 0}},
            "observations": [
                {"at": "2026-11-28T00:01:00+00:00", "operation": "status", "status": "KernelWorkerStatus.RUNNING", "result": {"exit_code": 0}},
                {"at": "2026-11-28T00:10:00+00:00", "operation": "status", "status": "KernelWorkerStatus.COMPLETE", "result": {"exit_code": 0}},
                {"at": "2026-11-28T00:10:01+00:00", "operation": "output", "result": {"exit_code": 0},
                 "files": [{"path": "result.json", "size_bytes": result_path.stat().st_size, "sha256": cli.digest(result_path)},
                           {"path": "kernel.log", "size_bytes": log_path.stat().st_size, "sha256": cli.digest(log_path)}],
                 "expected_outputs": {"expected": ["result.json"], "found": ["result.json"], "missing": [], "verified": True}},
            ],
        }
        cli.save(run)
        response = {"exit_code": 0, "stdout": 'tester/complete-run/1 has status "KernelWorkerStatus.COMPLETE"\n',
                    "stderr": "", "timed_out": False, "elapsed_seconds": 1.0}
        with patch("kaggle_agent.cli.run_cli", return_value=response):
            validated = cli.validate_run(argparse.Namespace(
                run_id="complete-run", timeout=10, outcome="success", notes="Inspected expected artifact and log.",
                logs_inspected=True, outputs_inspected=True, environment_verified=True,
                resources_accessible=False, unresolved_error=[],
            ))
        self.assertEqual(validated["validation"]["outcome"], "success")
        document = __import__("tomllib").loads(config.read_text(encoding="utf-8"))
        self.assertEqual(document["runtime"]["phase1_status"], "complete")
        self.assertEqual(document["runtime"]["phase2_status"], "complete")
        self.assertEqual(document["runtime"]["attempt_count"], 1)

    def test_remote_complete_without_inspection_is_not_phase_two_complete(self):
        root = self.source.parent
        config = root / "uninspected.toml"
        config.write_text('[experiment]\nname="Uninspected Test"\nnotebook="input.ipynb"\ncompute="cpu"\nexpected_outputs=["result.json"]\n', encoding="utf-8")
        run = {
            "run_id": "uninspected", "created_at": "2026-11-28T00:00:00+00:00", "state": "remote_completed",
            "experiment_config": str(config), "experiment_id": "uninspected-experiment",
            "kernel": "tester/uninspected", "version": 1, "compute": "cpu", "outputs": None,
            "submission": {"outcome": "accepted"}, "observations": [
                {"operation": "status", "status": "KernelWorkerStatus.RUNNING", "at": "2026-11-28T00:01:00+00:00"},
                {"operation": "status", "status": "KernelWorkerStatus.COMPLETE", "at": "2026-11-28T00:10:00+00:00"},
            ],
        }
        document = cli.write_experiment_runtime(config, [run])
        self.assertEqual(document["phase1_status"], "complete")
        self.assertEqual(document["phase2_status"], "incomplete")

    def test_corrected_attempt_resolves_failure_without_erasing_history(self):
        root = self.source.parent
        config = root / "recovery.toml"
        config.write_text('[experiment]\nname="Recovery Test"\nnotebook="input.ipynb"\ncompute="cpu"\nexpected_outputs=["result.json"]\n', encoding="utf-8")
        output_dir = cli.DATA / "outputs" / "recovery-run-2"
        output_dir.mkdir(parents=True)
        (output_dir / "result.json").write_text('{"status":"complete"}', encoding="utf-8")
        (output_dir / "kernel.log").write_text("recovered\n", encoding="utf-8")
        base = {"experiment_config": str(config), "experiment_id": "same-experiment", "compute": "cpu",
                "expected_outputs": ["result.json"], "attachments": {"datasets": [], "models": []}}
        failed = {**base, "run_id": "recovery-run-1", "created_at": "2026-11-28T00:00:00+00:00",
                  "state": "remote_failed", "kernel": "tester/recovery-1", "version": 1,
                  "errors": ["SyntaxError: invalid syntax"], "observations": [
                      {"operation": "status", "status": "KernelWorkerStatus.ERROR", "at": "2026-11-28T00:01:00+00:00"}],
                  "submission": {"outcome": "accepted"}}
        recovered = {**base, "run_id": "recovery-run-2", "created_at": "2026-11-28T00:02:00+00:00",
                     "state": "remote_completed", "kernel": "tester/recovery-2", "version": 1,
                     "previous_attempt_run_id": "recovery-run-1", "notebook_sha256": "new-hash",
                     "correction": {"description": "Fixed the syntax error", "notebook_sha256": "new-hash"},
                     "outputs": str(output_dir), "errors": [], "submission": {"outcome": "accepted"},
                     "validation": {"outcome": "success", "logs_inspected": True, "outputs_inspected": True,
                                    "environment_verified": True, "resources_accessible": "not_applicable",
                                    "unresolved_errors": []},
                     "observations": [
                         {"operation": "status", "status": "KernelWorkerStatus.RUNNING", "at": "2026-11-28T00:03:00+00:00"},
                         {"operation": "status", "status": "KernelWorkerStatus.COMPLETE", "at": "2026-11-28T00:10:00+00:00"},
                         {"operation": "output", "at": "2026-11-28T00:11:00+00:00",
                          "files": [{"path": "kernel.log"}, {"path": "result.json"}],
                          "expected_outputs": {"verified": True}},
                     ]}
        runtime = cli.write_experiment_runtime(config, [failed, recovered])
        self.assertEqual(runtime["attempt_count"], 2)
        self.assertEqual(runtime["failed_attempt_count"], 1)
        self.assertEqual(runtime["phase1_status"], "complete")
        self.assertEqual(runtime["phase2_status"], "complete")
        self.assertEqual(json.loads(runtime["source_code_correction_history_json"])[0]["run_id"], "recovery-run-2")

    def test_progress_aggregates_all_listed_experiments_and_blocks_on_missing_work(self):
        configs = []
        for name in ("progress-a", "progress-b"):
            path = self.source.parent / f"{name}.toml"
            path.write_text(f'[experiment]\nname="{name} Research"\nnotebook="input.ipynb"\ncompute="cpu"\n', encoding="utf-8")
            configs.append(str(path))
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = cli.progress_command(argparse.Namespace(configs=configs, refresh=False, timeout=1))
        result = json.loads(stdout.getvalue())
        self.assertEqual(code, 2)
        self.assertEqual(result["experiment_count"], 2)
        self.assertFalse(result["phase1_complete"])
        self.assertFalse(result["phase2_complete"])

    @patch("kaggle_agent.cli.subprocess.run")
    @patch("kaggle_agent.cli.kaggle_executable", return_value="kaggle.exe")
    def test_dotenv_token_is_passed_only_in_environment_and_redacted(self, executable, run_subprocess):
        secret = "sample-secret-token-for-unit-test"
        cli.ENV_FILE.write_text(f"KAGGLE_OWNER=tester\nKAGGLE_API_TOKEN={secret}\n", encoding="utf-8")
        run_subprocess.return_value = SimpleNamespace(returncode=0, stdout=f"token={secret}", stderr="")
        result = cli.run_cli(["kernels", "list"], 10)
        command = run_subprocess.call_args.args[0]
        child_env = run_subprocess.call_args.kwargs["env"]
        self.assertEqual(child_env["KAGGLE_API_TOKEN"], secret)
        self.assertNotIn(secret, command)
        self.assertNotIn(secret, result["stdout"])
        self.assertIn("[REDACTED]", result["stdout"])


if __name__ == "__main__":
    unittest.main()
