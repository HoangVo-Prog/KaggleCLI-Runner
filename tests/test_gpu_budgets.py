import argparse
import errno
import json
import math
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from kaggle_agent import account_state, cli


class GpuBudgetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.old = cli.ROOT, cli.DATA, cli.RUNS, cli.WORK
        cli.ROOT = self.root
        cli.DATA = self.root / ".kaggle-agent"
        cli.RUNS = cli.DATA / "runs"
        cli.WORK = cli.DATA / "work"
        cli.RUNS.mkdir(parents=True)
        cli.WORK.mkdir(parents=True)
        self.state_path = cli.DATA / "account-state.json"
        account_state.write_state({
            "quota": {"gpu": {"status": "verified", "remaining_hours": 20.0,
                               "remaining_after_reserved_hours": 19.5,
                               "reset_at": "2026-11-28T00:00:00+00:00",
                               "observed_at": datetime.now(timezone.utc).isoformat()}},
            "account": {}, "sessions": {},
        }, self.state_path)

    def tearDown(self):
        cli.ROOT, cli.DATA, cli.RUNS, cli.WORK = self.old
        self.temp.cleanup()

    def test_gpu_reservation_lock_waits_through_contention(self):
        import types
        calls = {'acquire': 0, 'release': 0}
        def locking(_fd, mode, _length):
            if mode == 1:
                calls['acquire'] += 1
                if calls['acquire'] <= 3:
                    raise OSError(errno.EACCES, 'byte is locked')
            else:
                calls['release'] += 1
        fake_msvcrt = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=locking)
        with patch.dict(sys.modules, {'msvcrt': fake_msvcrt}), patch('kaggle_agent.account_state.time.sleep'):
            with account_state.gpu_budget_lock(self.root / 'gpu.lock'):
                self.assertEqual(calls['acquire'], 4)
        self.assertEqual(calls['release'], 1)

    def policy_run(self, run_id="gpu-one", experiment_id="exp-one", task_id="task-one",
                   experiment_cap=1.0, maximum=0.5):
        return {
            "run_id": run_id, "compute": "gpu", "experiment_id": experiment_id,
            "runtime_limit_seconds": 900, "gpu_device_count": 2,
            "gpu_budget_maximum_device_hours": maximum,
            "gpu_budget_authorization": {"experiment_device_hours": experiment_cap,
                                         "task_id": task_id, "unit": "GPU device-hours"},
        }

    def save_run(self, run):
        (cli.RUNS / f"{run['run_id']}.json").write_text(json.dumps(run), encoding="utf-8")

    def test_task_authorization_is_named_monotonic_and_survives_quota_reset(self):
        account_state.set_gpu_task_budget("task-one", 2.0, self.state_path, at="2026-11-27T12:00:00+00:00")
        state = account_state.read_state(self.state_path)
        state["quota"]["gpu"]["reset_at"] = "2026-12-01T00:00:00+00:00"
        account_state.write_state(state, self.state_path)
        updated = account_state.set_gpu_task_budget("task-one", 2.0, self.state_path, at="2026-11-28T12:00:00+00:00")
        self.assertEqual(updated["authorized_device_hours"], 2.0)
        self.assertEqual(updated["authorized_at"], "2026-11-27T12:00:00+00:00")
        self.assertEqual(len(updated["authorization_history"]), 1)
        with self.assertRaisesRegex(ValueError, "cannot be lowered"):
            account_state.set_gpu_task_budget("task-one", 1.0, self.state_path)
        with self.assertRaisesRegex(ValueError, "positive finite"):
            account_state.set_gpu_task_budget("task-two", math.inf, self.state_path)

    def test_experiment_and_task_budgets_block_multiple_concurrent_reservations(self):
        account_state.set_gpu_task_budget("task-one", 0.75, self.state_path)
        decision = account_state.gpu_submission_budget_decision(
            self.policy_run(experiment_cap=0.75), self.state_path, cli.RUNS)
        self.assertTrue(decision["allowed"])
        self.assertEqual(decision["maximum_attempt_exposure_device_hours"], 0.5)
        self.assertEqual(decision["checks"]["kaggle_quota"]["comparison_to_device_hours"],
                         "not performed; Kaggle quota-hours are not assumed equivalent to GPU device-hours")

        self.save_run({**self.policy_run(), "gpu_budget": {
            "task_id": "task-one", "reservation_device_hours": 0.5, "settled_device_hours": 0.0,
        }})
        next_run = self.policy_run("gpu-two", experiment_cap=0.75)
        blocked = account_state.gpu_submission_budget_decision(next_run, self.state_path, cli.RUNS)
        self.assertFalse(blocked["allowed"])
        self.assertIn("maximum attempt exposure exceeds remaining experiment authorization", blocked["reasons"])
        self.assertIn("maximum attempt exposure exceeds remaining task authorization", blocked["reasons"])

    def test_terminal_settlement_and_rejection_release_are_idempotent(self):
        run = {"run_id": "settled", "compute": "gpu", "gpu_budget": {
            "maximum_attempt_exposure_device_hours": 0.5,
            "reservation_device_hours": 0.5, "settled_device_hours": 0.0,
            "reservation_status": "reserved", "settlement_status": "pending",
        }}
        account_state.settle_gpu_budget(run, "complete", "2026-11-28T00:10:00+00:00")
        account_state.settle_gpu_budget(run, "complete", "2026-11-28T00:11:00+00:00")
        self.assertEqual(run["gpu_budget"]["settled_device_hours"], 0.5)
        self.assertEqual(run["gpu_budget"]["reservation_device_hours"], 0.0)
        self.assertEqual(run["gpu_budget"]["settled_at"], "2026-11-28T00:10:00+00:00")

        rejected = {"gpu_budget": {"maximum_attempt_exposure_device_hours": 0.5,
                                    "reservation_device_hours": 0.5, "settled_device_hours": 0.0,
                                    "settlement_status": "pending"}}
        account_state.settle_gpu_budget(rejected, "explicitly_rejected_before_execution")
        account_state.settle_gpu_budget(rejected, "complete")
        self.assertEqual(rejected["gpu_budget"]["settlement_status"], "released")
        self.assertEqual(rejected["gpu_budget"]["settled_device_hours"], 0.0)

    def test_failed_terminal_execution_is_conservatively_settled_once(self):
        run = {"gpu_budget": {"maximum_attempt_exposure_device_hours": 0.25,
                              "reservation_device_hours": 0.25, "settled_device_hours": 0.0,
                              "settlement_status": "pending"}}
        account_state.settle_gpu_budget(run, "error", "2026-11-28T00:20:00+00:00")
        totals = account_state.gpu_budget_totals(self.root / "missing-runs")
        self.assertEqual(totals["settled_device_hours"], 0.0)
        self.assertEqual(run["gpu_budget"]["settled_device_hours"], 0.25)
        self.assertIn("exact Kaggle per-run quota charge is unavailable", run["gpu_budget"]["settlement_method"])

    def test_corrected_attempts_keep_cumulative_experiment_and_task_budget_history(self):
        first = self.policy_run("retry-1", experiment_id="same-experiment")
        first["gpu_budget"] = {"task_id": "task-one", "reservation_device_hours": 0.0,
                               "settled_device_hours": 0.5, "settlement_status": "settled"}
        second = self.policy_run("retry-2", experiment_id="same-experiment")
        second["gpu_budget"] = {"task_id": "task-one", "reservation_device_hours": 0.25,
                                "settled_device_hours": 0.0, "settlement_status": "reserved"}
        self.save_run(first)
        self.save_run(second)
        experiment_totals = account_state.gpu_budget_totals(cli.RUNS, experiment_id="same-experiment")
        task_totals = account_state.gpu_budget_totals(cli.RUNS, task_id="task-one")
        self.assertEqual(experiment_totals["settled_device_hours"], 0.5)
        self.assertEqual(experiment_totals["reserved_device_hours"], 0.25)
        self.assertEqual(task_totals["committed_device_hours"], 0.75)

    def test_quota_failure_and_stale_quota_prevent_gpu_authorization(self):
        account_state.set_gpu_task_budget("task-one", 1.0, self.state_path)
        state = account_state.read_state(self.state_path)
        state["quota"]["gpu"]["observed_at"] = "2020-01-01T00:00:00+00:00"
        account_state.write_state(state, self.state_path)
        decision = account_state.gpu_submission_budget_decision(self.policy_run(), self.state_path, cli.RUNS)
        self.assertFalse(decision["allowed"])
        self.assertEqual(decision["checks"]["kaggle_quota"]["freshness"]["status"], "stale")

    def test_cpu_budget_decision_is_not_applicable(self):
        cpu = {"run_id": "cpu-one", "compute": "cpu", "gpu_device_count": 0}
        self.assertEqual(account_state.gpu_run_quota_upper_bound(cpu), 0.0)

    def test_missing_experiment_and_task_authorization_is_denied(self):
        run = self.policy_run(task_id=None, experiment_cap=None)
        decision = account_state.gpu_submission_budget_decision(run, self.state_path, cli.RUNS)
        self.assertFalse(decision["allowed"])
        self.assertIn("GPU experiment has no explicit experiment budget or task budget allocation", decision["reasons"])

    def test_gpu_submission_reserves_before_remote_push_and_ambiguous_retry_stays_reserved(self):
        account_state.set_gpu_task_budget("task-one", 0.5, self.state_path)
        notebook = self.root / "tiny.ipynb"
        notebook.write_text(json.dumps({"cells": [], "nbformat": 4, "nbformat_minor": 5, "metadata": {}}), encoding="utf-8")
        args = argparse.Namespace(notebook=str(notebook), kernel="tester/gpu-budget-test", title="GPU budget test",
                                  compute="gpu", gpu_type="NvidiaTeslaT4", gpu_device_count=2,
                                  runtime_limit_seconds=900, gpu_budget_device_hours=0.5,
                                  gpu_budget_task_id="task-one", visibility="private", dataset=[], model=[], internet=False)
        run = cli.prepare(args)
        with patch("kaggle_agent.cli.run_cli", return_value={"exit_code": None, "stdout": "", "stderr": "lost response",
                                                              "timed_out": True, "timeout_seconds": 900}) as remote:
            result = cli.submit(argparse.Namespace(run_id=run["run_id"], local_timeout=900))
        self.assertEqual(remote.call_count, 1)
        self.assertEqual(result["state"], "uncertain")
        self.assertEqual(result["gpu_budget"]["reservation_device_hours"], 0.5)
        self.assertEqual(result["gpu_budget"]["settlement_status"], "pending")
        self.assertEqual(result["submission"]["locally_tracked_active_sessions_at_submission"]["inventory_completeness"], "incomplete")
        totals = account_state.gpu_budget_totals(cli.RUNS, task_id="task-one")
        self.assertEqual(totals["reserved_device_hours"], 0.5)
        blocked = account_state.gpu_submission_budget_decision(self.policy_run("second-run", "another-exp"), self.state_path, cli.RUNS)
        self.assertFalse(blocked["allowed"])

    def test_experiment_toml_validates_gpu_budget_and_visibility(self):
        notebook = self.root / "budget.ipynb"
        notebook.write_text(json.dumps({"cells": [], "nbformat": 4, "nbformat_minor": 5, "metadata": {}}), encoding="utf-8")
        config = self.root / "experiment.toml"
        config.write_text('[experiment]\nname="Budget Experiment"\nnotebook="budget.ipynb"\ncompute="gpu"\ngpu_type="NvidiaTeslaT4"\ngpu_device_count=2\nruntime_limit_seconds=900\nqueue_timeout_seconds=300\nqueue_retry_limit=1\nvisibility="public"\ngpu_budget_device_hours=0.5\ngpu_budget_task_id="task-one"\n', encoding="utf-8")
        _, parsed = cli.read_experiment(config)
        self.assertEqual(parsed["experiment"]["visibility"], "public")
        self.assertEqual(parsed["experiment"]["queue_timeout_seconds"], 300)
        self.assertEqual(parsed["experiment"]["queue_retry_limit"], 1)
        config.write_text(config.read_text().replace("queue_timeout_seconds=300", "queue_timeout_seconds=0"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "queue_timeout_seconds"):
            cli.read_experiment(config)
        config.write_text(config.read_text().replace("queue_timeout_seconds=0", "queue_timeout_seconds=300"), encoding="utf-8")
        config.write_text(config.read_text().replace("0.5", "nan"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "positive finite"):
            cli.read_experiment(config)

    def test_public_visibility_is_requested_but_not_claimed_as_remote_confirmed(self):
        notebook = self.root / "public.ipynb"
        notebook.write_text(json.dumps({"cells": [], "nbformat": 4, "nbformat_minor": 5, "metadata": {}}), encoding="utf-8")
        args = argparse.Namespace(notebook=str(notebook), kernel="tester/public-test", title="Public visibility test",
                                  compute="cpu", gpu_type="NvidiaTeslaT4", gpu_device_count=None,
                                  runtime_limit_seconds=None, gpu_budget_device_hours=None,
                                  gpu_budget_task_id=None, visibility="public", dataset=[], model=[], internet=False)
        run = cli.prepare(args)
        metadata = json.loads((Path(run["workdir"]) / "kernel-metadata.json").read_text(encoding="utf-8"))
        self.assertFalse(metadata["is_private"])
        self.assertEqual(run["visibility"], {"requested": "public", "confirmed": "unknown"})

    def test_gpu_budget_runtime_projection_keeps_settings_hash_and_valid_toml(self):
        import tomllib
        notebook = self.root / "projection.ipynb"
        notebook.write_text("{}", encoding="utf-8")
        config = self.root / "projection.toml"
        config.write_text('[experiment]\nname="Projection GPU"\nnotebook="projection.ipynb"\ncompute="gpu"\ngpu_type="NvidiaTeslaT4"\ngpu_device_count=2\nruntime_limit_seconds=900\ngpu_budget_device_hours=0.5\ngpu_budget_task_id="task-one"\n', encoding="utf-8")
        before = cli.digest_experiment_settings(config)
        runtime = cli.write_experiment_runtime(config, [])
        document = tomllib.loads(config.read_text(encoding="utf-8"))
        self.assertEqual(document["runtime"]["gpu_budget"]["unit"], "GPU device-hours")
        self.assertEqual(runtime["gpu_budget"]["experiment_authorized_device_hours"], 0.5)
        self.assertEqual(cli.digest_experiment_settings(config), before)

    def test_mixed_capacity_is_recorded_only_for_intersecting_cpu_and_gpu_intervals(self):
        at = "2026-11-28T00:30:00+00:00"
        evidence = [
            {"run_id": "cpu", "compute": "cpu", "start_at": "2026-11-28T00:00:00+00:00", "end_at": "2026-11-28T00:10:00+00:00"},
            {"run_id": "gpu", "compute": "gpu", "start_at": "2026-11-28T00:05:00+00:00", "end_at": "2026-11-28T00:15:00+00:00"},
        ]
        observation = account_state.record_mixed_capacity_observation("test-a", evidence, self.state_path, at)
        self.assertTrue(observation["coexistence_verified"])
        self.assertEqual(observation["overlap_start_at"], "2026-11-28T00:05:00+00:00")
        state = account_state.read_state(self.state_path)
        self.assertEqual(state["commit_slots"]["capacity_by_scope"]["mixed_cpu_gpu"]["maximum_concurrent_total"], 2)
        no_overlap = [
            {"run_id": "cpu2", "compute": "cpu", "start_at": "2026-11-28T00:00:00+00:00", "end_at": "2026-11-28T00:05:00+00:00"},
            {"run_id": "gpu2", "compute": "gpu", "start_at": "2026-11-28T00:05:00+00:00", "end_at": "2026-11-28T00:15:00+00:00"},
        ]
        self.assertFalse(account_state.record_mixed_capacity_observation("test-b", no_overlap, self.state_path)["coexistence_verified"])

    def test_live_test_a_fixture_proves_five_cpu_plus_one_gpu_only(self):
        fixture_path = Path(__file__).parent / "fixtures" / "mixed_capacity_test_a_partial.json"
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        observation = account_state.record_mixed_capacity_observation(
            fixture["phase"], fixture["concurrent_execution_intervals"], self.state_path,
            "2026-11-28T05:14:06.856592+00:00",
        )

        self.assertTrue(observation["coexistence_verified"])
        self.assertEqual(observation["overlap_start_at"], fixture["actual_overlap"]["start_at"])
        self.assertEqual(observation["overlap_end_at"], fixture["actual_overlap"]["end_at"])
        self.assertEqual(observation["cpu_concurrent_count"], 5)
        self.assertEqual(observation["gpu_concurrent_count"], 1)
        self.assertEqual(observation["total_concurrent_count"], 6)
        self.assertEqual(len(fixture["queued_attempts_excluded_from_execution_count"]), 1)
        capacity = account_state.read_state(self.state_path)["commit_slots"]["capacity_by_scope"]["mixed_cpu_gpu"]
        self.assertEqual(capacity["maximum_concurrent_total"], 6)
        self.assertFalse(capacity["is_platform_maximum"])
        slots = account_state.read_state(self.state_path)["commit_slots"]
        self.assertEqual(slots["maximum_experimentally_verified_concurrency"], 6)
        self.assertEqual(slots["maximum_concurrency_evidence"]["compute_counts"], {"cpu": 5, "gpu": 1})


if __name__ == "__main__":
    unittest.main()
