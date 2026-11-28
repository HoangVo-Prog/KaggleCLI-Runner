import argparse
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from kaggle_agent import account_state as account
from kaggle_agent import cli


class AccountStateTests(unittest.TestCase):
    def test_explicitly_authorized_budget_increase_preserves_quota_delta(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state_path, runs = root / "account.json", root / "runs"
            runs.mkdir()
            account.write_state({
                "quota": {"gpu": {"status": "verified", "used_hours": 1.2,
                                   "reset_at": "2026-11-28T00:00:00+00:00", "observed_at": "now"}},
                "gpu_test_budget": {"authorized_cumulative_gpu_hours": 1.0,
                                    "quota_baseline_used_hours": 1.0,
                                    "quota_baseline_reset_at": "2026-11-28T00:00:00+00:00",
                                    "booked_worst_case_hours": 0.4},
            }, state_path)
            updated = account.update_gpu_test_budget(state_path, runs, authorized_cap_hours=5.0)
            self.assertEqual(updated["authorized_cumulative_gpu_hours"], 5.0)
            self.assertAlmostEqual(updated["observed_quota_delta_hours"], 0.2)
            self.assertEqual(updated["authorization_history"][-1]["previous_cap_hours"], 1.0)
            with self.assertRaisesRegex(ValueError, "cannot be lowered"):
                account.update_gpu_test_budget(state_path, runs, authorized_cap_hours=0.5)

    def test_quota_units_and_reset_timestamp_are_explicit(self):
        self.assertEqual(account.hours("30.00h"), 30.0)
        self.assertIsNone(account.hours("30 seconds"))
        reset = cli._iso_from_quota_row("2026-11-28T00:00:00+00:00")
        self.assertEqual(reset, "2026-11-28T00:00:00+00:00")
        self.assertIsNone(cli._iso_from_quota_row(1795824000))

    def test_unknown_inventory_does_not_count_cpu_or_t4x2_kernel_metadata_as_slots(self):
        listing = {"status": "observed", "kernel_records_returned": 2, "fields_returned": ["id", "accelerator"],
                   "records": [{"accelerator": "CPU"}, {"accelerator": "T4x2"}]}
        inventory = account.unavailable_session_inventory(listing, "now", 0.25)
        self.assertEqual(inventory["available_gpu_slots"], "unknown")
        self.assertEqual(inventory["occupied_gpu_slots"], "unknown")
        self.assertFalse(inventory["quota_reservation_is_a_slot_count"])
        self.assertFalse(inventory["interactive_sessions_observable"])

    def test_freshness_marks_old_account_observation_stale(self):
        state = {"account": {"last_refresh_at": (datetime.now(timezone.utc) - timedelta(minutes=16)).isoformat()}}
        self.assertEqual(account.freshness(state)["status"], "stale")

    def test_authentication_failure_preserves_last_verified_quota(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "account.json"
            known = {"schema_version": 1, "overall_status": "verified", "account": {"owner": "hoanggvo", "last_refresh_at": "old"},
                     "quota": {"gpu": {"status": "verified", "remaining_hours": 4}}, "sessions": {"available_gpu_slots": "unknown"}}
            account.write_state(known, path)
            with patch("kaggle_agent.cli.authenticated_owner", side_effect=ValueError("auth denied")):
                result = account.refresh_account_state(path)
            saved = account.read_state(path)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(saved["quota"]["gpu"]["remaining_hours"], 4)
            self.assertEqual(saved["account"]["last_refresh_at"], "old")

    def test_quota_api_failure_preserves_previous_observation(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "account.json"
            known = {"schema_version": 1, "account": {"owner": "hoanggvo", "last_refresh_at": "old"},
                     "quota": {"gpu": {"status": "verified", "remaining_hours": 4}}, "sessions": {}}
            account.write_state(known, path)
            with patch("kaggle_agent.cli.authenticated_owner", return_value="hoanggvo"), \
                 patch("kaggle_agent.cli.dotenv_auth", return_value=(None, "hoanggvo")), \
                 patch("kaggle_agent.cli.run_cli", side_effect=[
                     {"exit_code": 1, "stdout": "", "stderr": "API unavailable", "timed_out": False},
                     {"exit_code": 0, "stdout": "[]", "stderr": "", "timed_out": False},
                 ]):
                result = account.refresh_account_state(path)
            saved = account.read_state(path)
            self.assertEqual(result["status"], "partial")
            self.assertEqual(saved["quota"]["gpu"]["remaining_hours"], 4)
            self.assertEqual(saved["account"]["last_refresh_at"], "old")

    def test_observed_cpu_batch_limit_is_classified_without_guessing(self):
        fixture = Path(__file__).parent / "fixtures" / "kaggle_cpu_commit_limit_stdout.txt"
        diagnostic = fixture.read_text(encoding="utf-8").strip()
        classified = cli.classify_submission_error({"stdout": diagnostic, "stderr": ""})
        self.assertEqual(classified["classification"], "COMMIT_SLOT_EXHAUSTED")
        self.assertEqual(classified["capacity_scope"], "cpu_batch")
        self.assertEqual(classified["reported_session_limit"], 5)
        self.assertEqual(classified["message"], diagnostic.removeprefix("Kernel push error: "))
        gpu_fixture = Path(__file__).parent / "fixtures" / "kaggle_gpu_commit_limit_stdout.txt"
        gpu_diagnostic = gpu_fixture.read_text(encoding="utf-8").strip()
        gpu_classified = cli.classify_submission_error({"exit_code": 0, "stdout": gpu_diagnostic, "stderr": ""})
        self.assertEqual(gpu_classified["classification"], "COMMIT_SLOT_EXHAUSTED")
        self.assertEqual(gpu_classified["capacity_scope"], "gpu_batch")
        self.assertEqual(gpu_classified["compute"], "gpu")
        self.assertEqual(gpu_classified["reported_session_limit"], 2)
        self.assertEqual(gpu_classified["message"], gpu_diagnostic.removeprefix("Kernel push error: "))
        for compute, diagnostic, expected_scope in (
            ("cpu", "Maximum batch CPU session count of 4 reached.", "cpu_batch"),
            ("gpu", "Maximum batch GPU session count of 9 reached.", "gpu_batch"),
        ):
            dynamic = cli.classify_submission_error({"stdout": "Kernel push error: " + diagnostic, "stderr": ""})
            self.assertEqual(dynamic["capacity_scope"], expected_scope)
            self.assertEqual(dynamic["reported_session_limit"], int(diagnostic.split(" of ")[1].split()[0]))
        for unrelated in (
            "404 Client Error: Not Found", "503 Service Unavailable", "GPU quota exhausted",
            "Authentication failed", "connection timed out",
            "Maximum batch GPU sessions: 5", "GPU accelerator provisioning failed",
        ):
            self.assertIsNone(cli.classify_submission_error({"stdout": unrelated, "stderr": ""}))

    def test_local_commit_state_tracks_completion_without_changing_gpu_quota(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state_path, runs = root / "account.json", root / "runs"
            runs.mkdir()
            account.write_state({"schema_version": 1, "quota": {"gpu": {"remaining_hours": 8}}, "account": {}, "sessions": {}}, state_path)
            for number in range(3):
                run = {
                    "run_id": f"run{number}", "kernel": f"owner/kernel{number}", "version": 1, "compute": "cpu",
                    "submission": {"intent_recorded_at": f"2026-11-27T16:0{number}:00+00:00", "accepted_at": f"2026-11-27T16:0{number}:01+00:00", "result": {"exit_code": 0, "timed_out": False}},
                    "observations": [{"operation": "status", "at": f"2026-11-27T16:0{number}:02+00:00", "status": "KernelWorkerStatus.RUNNING"}],
                }
                (runs / f"run{number}.json").write_text(json.dumps(run), encoding="utf-8")
            state = account.refresh_local_commit_state(state_path, runs)
            self.assertEqual(state["locally_tracked_running_count"], 3)
            self.assertEqual(state["maximum_experimentally_verified_concurrency"], 3)
            self.assertEqual(state["observed_concurrent_commit_limit"], "unknown")
            saved = account.read_state(state_path)
            self.assertEqual(saved["quota"]["gpu"]["remaining_hours"], 8)
            finished_path = runs / "run0.json"
            finished = json.loads(finished_path.read_text(encoding="utf-8"))
            finished["observations"].append({"operation": "status", "at": "2026-11-27T16:10:00+00:00", "status": "KernelWorkerStatus.COMPLETE"})
            finished_path.write_text(json.dumps(finished), encoding="utf-8")
            state = account.refresh_local_commit_state(state_path, runs)
            self.assertEqual(state["locally_tracked_running_count"], 2)

    def test_t4x2_runs_count_as_one_session_each_in_gpu_concurrency_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state_path, runs = root / "account.json", root / "runs"
            runs.mkdir()
            for number in range(2):
                run = {
                    "run_id": f"gpu{number}", "kernel": f"owner/gpu{number}", "version": 1,
                    "compute": "gpu", "gpu_device_count": 2,
                    "submission": {"result": {"exit_code": 0, "timed_out": False}},
                    "observations": [{"operation": "status", "at": f"2026-11-28T00:00:0{number}+00:00",
                                      "status": "KernelWorkerStatus.RUNNING"}],
                }
                (runs / f"gpu{number}.json").write_text(json.dumps(run), encoding="utf-8")
            state = account.refresh_local_commit_state(state_path, runs)
            self.assertEqual(state["maximum_experimentally_verified_by_compute"]["gpu"], 2)
            self.assertEqual(state["maximum_concurrency_evidence_by_compute"]["gpu"]["count"], 2)
            self.assertEqual(state["maximum_concurrency_evidence_by_compute"]["gpu"]["run_ids"], ["gpu0", "gpu1"])

    def test_slot_rejection_updates_scoped_capacity_and_keeps_quota_separate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state_path, runs = root / "account.json", root / "runs"
            runs.mkdir()
            account.write_state({"schema_version": 1, "quota": {"gpu": {"remaining_hours": 7.5}}, "account": {}, "sessions": {}}, state_path)
            diagnostic = Path(__file__).parent / "fixtures" / "kaggle_cpu_commit_limit_stdout.txt"
            message = diagnostic.read_text(encoding="utf-8").strip().removeprefix("Kernel push error: ")
            run = {"run_id": "rejected", "kernel": "owner/rejected", "version": None, "compute": "cpu",
                   "submission": {"classification": "COMMIT_SLOT_EXHAUSTED", "classified_at": "2026-11-27T16:09:26+00:00",
                                  "active_local_commits_at_rejection": 5, "error_details": {"capacity_scope": "cpu_batch", "reported_session_limit": 5, "message": message}},
                   "observations": []}
            (runs / "rejected.json").write_text(json.dumps(run), encoding="utf-8")
            state = account.refresh_local_commit_state(state_path, runs)
            self.assertEqual(state["capacity_by_scope"]["cpu_batch"]["reported_limit"], 5)
            self.assertEqual(state["last_observed_commit_availability"]["status"], "no_slot_for_submission")
            self.assertEqual(state["slot_exhaustion_status"], "observed_at_timestamp")
            self.assertEqual(state["last_slot_limit_rejection_timestamp"], "2026-11-27T16:09:26+00:00")
            self.assertEqual(account.read_state(state_path)["quota"]["gpu"]["remaining_hours"], 7.5)

    def test_stale_commit_observation_is_not_current(self):
        old = (datetime.now(timezone.utc) - timedelta(minutes=16)).isoformat()
        self.assertEqual(account.timestamp_freshness(old)["status"], "stale")

    def test_rejected_attempt_is_projected_into_experiment_runtime(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old_runs, old_root = cli.RUNS, cli.ROOT
            try:
                cli.ROOT = root
                cli.RUNS = root / ".kaggle-agent" / "runs"
                cli.RUNS.mkdir(parents=True)
                config = root / "experiment.toml"
                config.write_text('[experiment]\nname="Example Experiment"\nnotebook="x.ipynb"\n', encoding="utf-8")
                run = {"run_id": "reject", "experiment_config": str(config), "created_at": "2026-11-27", "state": "rejected_commit_limit",
                       "kernel": "hoanggvo/example", "version": None, "submission": {"outcome": "explicitly_rejected", "classification": "COMMIT_SLOT_EXHAUSTED",
                       "error_details": {"message": "Maximum batch CPU session count of 5 reached."}}, "observations": []}
                attempts = [run]
                runtime = cli.write_experiment_runtime(config, attempts)
                self.assertEqual(runtime["submission_outcome"], "explicitly_rejected")
                self.assertEqual(runtime["submission_error_classification"], "COMMIT_SLOT_EXHAUSTED")
                self.assertIn("Maximum batch CPU", runtime["submission_error_message"])
                self.assertIn("explicitly rejected", runtime["resume_guidance"])
            finally:
                cli.RUNS, cli.ROOT = old_runs, old_root

    def test_experiment_projection_keeps_attempt_record_as_evidence_and_settings_hash(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old_runs, old_root = cli.RUNS, cli.ROOT
            try:
                cli.ROOT = root
                cli.RUNS = root / ".kaggle-agent" / "runs"
                cli.RUNS.mkdir(parents=True)
                config = root / "experiment.toml"
                config.write_text('[experiment]\nname="Example Experiment"\nnotebook="x.ipynb"\n', encoding="utf-8")
                before = cli.digest_experiment_settings(config)
                run = {"run_id": "abc", "experiment_config": str(config), "created_at": "2026-01-01", "state": "complete",
                       "kernel": "hoanggvo/example", "version": 2, "observations": [], "outputs": None}
                (cli.RUNS / "abc.json").write_text(json.dumps(run), encoding="utf-8")
                attempts = cli.experiment_attempts(config)
                state = cli.write_experiment_runtime(config, attempts)
                import tomllib
                parsed = tomllib.loads(config.read_text(encoding="utf-8"))
                self.assertEqual(state["run_id"], "abc")
                self.assertEqual(state["submission_outcome"], "accepted")
                self.assertEqual(parsed["runtime"]["confirmed_version"], 2)
                self.assertEqual(cli.digest_experiment_settings(config), before)
            finally:
                cli.RUNS, cli.ROOT = old_runs, old_root

    def test_output_projection_includes_verified_artifact_and_work_duration(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old_runs, old_root = cli.RUNS, cli.ROOT
            try:
                cli.ROOT = root
                cli.RUNS = root / ".kaggle-agent" / "runs"
                cli.RUNS.mkdir(parents=True)
                config = root / "experiment.toml"
                config.write_text('[experiment]\nname="GPU Probe"\nnotebook="x.ipynb"\n', encoding="utf-8")
                output_dir = root / ".kaggle-agent" / "outputs" / "gpu-run"
                output_dir.mkdir(parents=True)
                artifact = output_dir / "result.json"
                artifact.write_text(json.dumps({"run_id": "gpu-run", "status": "complete",
                                                "work_seconds_observed": 600}), encoding="utf-8")
                run = {"run_id": "gpu-run", "experiment_config": str(config), "created_at": "2026-11-27",
                       "state": "remote_kernelworkerstatus.complete", "kernel": "tester/gpu", "version": 1,
                       "outputs": str(output_dir), "submission": {"outcome": "accepted", "accepted_at": "accepted"},
                       "observations": [{"operation": "output", "files": [{"path": "result.json"}],
                                         "expected_outputs": {"verified": True}}]}
                runtime = cli.write_experiment_runtime(config, [run])
                self.assertEqual(runtime["execution_duration_seconds"], 600)
                self.assertEqual(runtime["output_verification_status"], "verified")
                self.assertEqual(runtime["submission_timestamp"], "accepted")
                self.assertIn(str(artifact), runtime["downloaded_output_paths"])
                artifact.write_text(json.dumps({"run_id": "unrelated-run", "status": "complete",
                                                "work_seconds_observed": 600}), encoding="utf-8")
                runtime = cli.write_experiment_runtime(config, [run])
                self.assertEqual(runtime["execution_duration_seconds"], "unknown")
            finally:
                cli.RUNS, cli.ROOT = old_runs, old_root

    def test_archived_downloads_remain_verified_without_stale_local_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old_runs, old_root = cli.RUNS, cli.ROOT
            try:
                cli.ROOT = root
                cli.RUNS = root / ".kaggle-agent" / "runs"
                cli.RUNS.mkdir(parents=True)
                config = root / "experiment.toml"
                config.write_text('[experiment]\nname="Archived run"\nnotebook="x.ipynb"\n', encoding="utf-8")
                run = {"run_id": "archived", "experiment_config": str(config), "created_at": "2026-11-27",
                       "state": "remote_kernelworkerstatus.complete", "kernel": "tester/archived", "version": 1,
                       "outputs": None, "artifact_availability": {"status": "removed"},
                       "submission": {"outcome": "accepted", "accepted_at": "accepted"},
                       "observations": [{"operation": "output", "files": [{"path": "result.json"}],
                                         "expected_outputs": {"verified": True}}]}
                runtime = cli.write_experiment_runtime(config, [run])
                self.assertEqual(runtime["output_verification_status"], "verified_archived")
                self.assertEqual(runtime["execution_log_paths"], [])
                self.assertEqual(runtime["downloaded_output_paths"], [])
            finally:
                cli.RUNS, cli.ROOT = old_runs, old_root

    def test_uncertain_cli_exit_zero_gpu_capacity_response_reconciles_to_rejection(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old_runs, old_root = cli.RUNS, cli.ROOT
            try:
                cli.ROOT = root
                cli.RUNS = root / ".kaggle-agent" / "runs"
                cli.RUNS.mkdir(parents=True)
                config = root / "experiment.toml"
                config.write_text('[experiment]\nname="GPU Capacity Probe"\nnotebook="probe.ipynb"\n', encoding="utf-8")
                diagnostic = (Path(__file__).parent / "fixtures" / "kaggle_gpu_commit_limit_stdout.txt").read_text(encoding="utf-8")
                run = {"run_id": "gpu-rejected", "experiment_config": str(config), "created_at": "2026-11-28",
                       "state": "uncertain", "compute": "gpu", "kernel": "tester/gpu-capacity-probe", "version": None,
                       "submission": {"outcome": "unknown", "intent_recorded_at": "2026-11-28T00:00:00+00:00",
                                       "result": {"exit_code": 0, "stdout": diagnostic, "stderr": "",
                                                  "timed_out": False, "elapsed_seconds": 4.875}}, "observations": []}
                cli.save(run)
                with patch("kaggle_agent.account_state.refresh_local_commit_state"):
                    reconciled = cli.reconcile(argparse.Namespace(run_id="gpu-rejected", version=None, timeout=10))
                self.assertEqual(reconciled["state"], "rejected_commit_limit")
                self.assertEqual(reconciled["submission"]["classification"], "COMMIT_SLOT_EXHAUSTED")
                self.assertEqual(reconciled["submission"]["outcome"], "explicitly_rejected")
                self.assertEqual(reconciled["submission"]["rejection_observed_at"], "2026-11-28T00:00:04.875000+00:00")
                state_path = root / ".kaggle-agent" / "account-state.json"
                account.refresh_local_commit_state(state_path, cli.RUNS)
                state = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(state["commit_slots"]["gpu_batch_session_capacity"]["reported_limit"], 2)
            finally:
                cli.RUNS, cli.ROOT = old_runs, old_root


if __name__ == "__main__":
    unittest.main()
