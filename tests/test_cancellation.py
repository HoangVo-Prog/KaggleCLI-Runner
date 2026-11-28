import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from kaggle_agent import cli


RUN_ID = "test-run-id"
KERNEL = "hoanggvo/queued-test"


def queued_run():
    return {
        "run_id": RUN_ID, "owner": "hoanggvo", "kernel": KERNEL, "version": 3,
        "compute": "gpu", "state": "queue_timeout_reached", "runtime_limit_seconds": 900,
        "experiment_config": "missing-config.toml", "observations": [],
        "queue": {"timeout_reached": True, "cancellation_status": "not_requested"},
        "gpu_budget": {"reservation_device_hours": 0.5, "settlement_status": "pending"},
    }


def observed(run, status):
    run.setdefault("observations", []).append({
        "operation": "status", "at": "2026-11-28T06:00:00+00:00", "status": status,
        "result": {"exit_code": 0, "timed_out": False},
    })
    return run


class CancellationTests(unittest.TestCase):
    def test_queued_intent_transitions_to_running_without_claiming_cancellation(self):
        run = queued_run()
        run["cancellation"] = {"intent": {"status": "persisted"},
                              "state": "blocked_identity_unavailable", "request_sent": False}
        cli.update_queue_tracking(run, "KernelWorkerStatus.RUNNING", "2026-11-28T06:27:39+00:00")
        self.assertEqual(run["runtime_state"], "running")
        self.assertEqual(run["cancellation"]["state"], "not_cancelled_state_changed")
        self.assertEqual(run["queue"]["cancellation_status"], "not_sent_state_changed")
        self.assertFalse(run["cancellation"]["request_sent"])

    def test_queued_exact_target_persists_intent_but_refuses_unknown_session_id(self):
        run = queued_run()
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(cli, "load", return_value=run), \
             patch.object(cli, "save"), \
             patch.object(cli, "dotenv_auth", return_value=("token-placeholder", "hoanggvo")), \
             patch.object(cli, "observe", side_effect=lambda *_: observed(run, "KernelWorkerStatus.QUEUED")), \
             patch.object(cli, "DATA", Path(temp)), \
             patch("kaggle_agent.account_state.refresh_local_commit_state"), \
             patch("kaggle_agent.account_state.refresh_gpu_budget_accounting"):
            result = cli.cancel_run(SimpleNamespace(run_id=RUN_ID, timeout=1))
        self.assertEqual(result["status"], "blocked_identity_unavailable")
        self.assertFalse(result["request_sent"])
        self.assertEqual(run["cancellation"]["target"], {
            "run_id": RUN_ID, "owner": "hoanggvo", "kernel": KERNEL, "version": 3,
        })
        self.assertEqual(run["cancellation"]["intent"]["status"], "persisted")
        self.assertEqual(run["gpu_budget"]["reservation_device_hours"], 0.5)

    def test_running_race_prevents_cancellation_request(self):
        run = queued_run()
        with patch.object(cli, "load", return_value=run), \
             patch.object(cli, "save"), \
             patch.object(cli, "dotenv_auth", return_value=("token-placeholder", "hoanggvo")), \
             patch.object(cli, "observe", side_effect=lambda *_: observed(run, "KernelWorkerStatus.RUNNING")):
            result = cli.cancel_run(SimpleNamespace(run_id=RUN_ID, timeout=1, session_id=123,
                                                      identity_source="authenticated_kaggle_ui",
                                                      confirm_target="hoanggvo/queued-test@3"))
        self.assertEqual(result["status"], "not_cancelled_state_changed")
        self.assertFalse(result["request_sent"])
        self.assertNotIn("session_identity", run.get("cancellation", {}))

    def test_owner_mismatch_is_rejected_before_remote_status_or_cancel(self):
        with patch.object(cli, "load", return_value=queued_run()), \
             patch.object(cli, "dotenv_auth", return_value=("token-placeholder", "another-owner")), \
             patch.object(cli, "observe") as observe:
            with self.assertRaisesRegex(ValueError, "ownership"):
                cli.cancel_run(SimpleNamespace(run_id=RUN_ID, timeout=1))
        observe.assert_not_called()

    def test_ui_target_confirmation_must_match_kernel_and_version(self):
        run = queued_run()
        with patch.object(cli, "load", return_value=run), \
             patch.object(cli, "save"), \
             patch.object(cli, "dotenv_auth", return_value=("token-placeholder", "hoanggvo")), \
             patch.object(cli, "observe", side_effect=lambda *_: observed(run, "KernelWorkerStatus.QUEUED")), \
             patch("kaggle_agent.cli.time.sleep"):
            with self.assertRaisesRegex(ValueError, "Confirm the exact"):
                cli.cancel_run(SimpleNamespace(run_id=RUN_ID, timeout=1, session_id=123,
                                                  identity_source="authenticated_kaggle_ui",
                                                  confirm_target="hoanggvo/queued-test@2"))

    def test_ambiguous_prior_request_is_never_repeated(self):
        run = queued_run()
        run["cancellation"] = {"state": "uncertain", "request_sent": True}
        with patch.object(cli, "load", return_value=run), \
             patch.object(cli, "save"), \
             patch.object(cli, "dotenv_auth", return_value=("token-placeholder", "hoanggvo")), \
             patch.object(cli, "observe", side_effect=lambda *_: observed(run, "KernelWorkerStatus.QUEUED")), \
             patch("kaggle_agent.cli.time.sleep"):
            result = cli.cancel_run(SimpleNamespace(run_id=RUN_ID, timeout=1, session_id=123,
                                                      identity_source="authenticated_kaggle_ui",
                                                      confirm_target="hoanggvo/queued-test@3"))
        self.assertEqual(result["status"], "uncertain")
        self.assertIn("will not repeat", result["diagnostic"])

    def test_official_sdk_cancel_requires_verified_exact_target_and_terminal_ack(self):
        run = queued_run()
        client = MagicMock()
        client.__enter__.return_value = client
        client.kernels.kernels_api_client.cancel_kernel_session.return_value = SimpleNamespace(error_message="")
        statuses = iter(("KernelWorkerStatus.QUEUED", "KernelWorkerStatus.CANCEL_ACKNOWLEDGED"))
        def refresh(*_):
            return observed(run, next(statuses))
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(cli, "load", return_value=run), \
             patch.object(cli, "save"), \
             patch.object(cli, "dotenv_auth", return_value=("token-placeholder", "hoanggvo")), \
             patch.object(cli, "observe", side_effect=refresh), \
             patch.object(cli, "DATA", Path(temp)), \
             patch("kagglesdk.kaggle_client.KaggleClient", return_value=client), \
             patch("kaggle_agent.account_state.refresh_local_commit_state"), \
             patch("kaggle_agent.account_state.refresh_gpu_budget_accounting"):
            result = cli.cancel_run(SimpleNamespace(run_id=RUN_ID, timeout=1, session_id=456,
                identity_source="authenticated_kaggle_ui", confirm_target="hoanggvo/queued-test@3",
                poll_interval=0.001, poll_timeout=1))
        self.assertEqual(result["status"], "confirmed")
        self.assertTrue(result["no_longer_active"])
        request = client.kernels.kernels_api_client.cancel_kernel_session.call_args.args[0]
        self.assertEqual(request.kernel_session_id, 456)
        self.assertEqual(run["cancellation"]["state"], "confirmed")

    def test_queue_to_running_race_remains_uncertain_and_keeps_budget_reserved(self):
        run = queued_run()
        client = MagicMock()
        client.__enter__.return_value = client
        client.kernels.kernels_api_client.cancel_kernel_session.return_value = SimpleNamespace(error_message="")
        statuses = iter(("KernelWorkerStatus.QUEUED", "KernelWorkerStatus.RUNNING"))
        with patch.object(cli, "load", return_value=run), \
             patch.object(cli, "save"), \
             patch.object(cli, "dotenv_auth", return_value=("token-placeholder", "hoanggvo")), \
             patch.object(cli, "observe", side_effect=lambda *_: observed(run, next(statuses))), \
             patch("kagglesdk.kaggle_client.KaggleClient", return_value=client), \
             patch("kaggle_agent.account_state.refresh_local_commit_state"), \
             patch("kaggle_agent.account_state.refresh_gpu_budget_accounting"):
            result = cli.cancel_run(SimpleNamespace(run_id=RUN_ID, timeout=1, session_id=456,
                identity_source="authenticated_kaggle_ui", confirm_target="hoanggvo/queued-test@3",
                poll_interval=0, poll_timeout=0))
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(result["remote_status"], "KernelWorkerStatus.RUNNING")
        self.assertFalse(result["no_longer_active"])
        self.assertEqual(run["gpu_budget"]["reservation_device_hours"], 0.5)

    def test_sdk_failure_after_dispatch_is_uncertain_and_reservation_is_retained(self):
        run = queued_run()
        client = MagicMock()
        client.__enter__.return_value = client
        client.kernels.kernels_api_client.cancel_kernel_session.side_effect = RuntimeError("request outcome unclear")
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(cli, "load", return_value=run), \
             patch.object(cli, "save"), \
             patch.object(cli, "dotenv_auth", return_value=("token-placeholder", "hoanggvo")), \
             patch.object(cli, "observe", side_effect=lambda *_: observed(run, "KernelWorkerStatus.QUEUED")), \
             patch.object(cli, "DATA", Path(temp)), \
             patch("kagglesdk.kaggle_client.KaggleClient", return_value=client), \
             patch("kaggle_agent.account_state.refresh_local_commit_state"), \
             patch("kaggle_agent.account_state.refresh_gpu_budget_accounting"):
            result = cli.cancel_run(SimpleNamespace(run_id=RUN_ID, timeout=1, session_id=456,
                identity_source="authenticated_kaggle_ui", confirm_target="hoanggvo/queued-test@3",
                poll_interval=0, poll_timeout=1))
        self.assertEqual(result["status"], "uncertain")
        self.assertTrue(result["request_sent"])
        self.assertEqual(run["cancellation"]["state"], "uncertain")
        self.assertEqual(run["queue"]["cancellation_status"], "uncertain")
        self.assertEqual(run["gpu_budget"]["reservation_device_hours"], 0.5)


if __name__ == "__main__":
    unittest.main()
