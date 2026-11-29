"""Read-only Kaggle account observations and persistent, non-secret state."""

from __future__ import annotations

import json
import errno
import math
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


STATE_PATH = Path.cwd() / ".kaggle-agent" / "account-state.json"
RUNS_PATH = Path.cwd() / ".kaggle-agent" / "runs"
STALE_AFTER = timedelta(minutes=15)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def hours(value: str | None) -> float | None:
    """Parse the Kaggle CLI's documented display form, for example ``1.71h``."""
    if value is None:
        return None
    match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*h\s*", value, flags=re.IGNORECASE)
    return float(match.group(1)) if match else None


def _td_hours(value: Any) -> float | None:
    if value is None:
        return None
    return value.total_seconds() / 3600.0


def _iso_utc(value: Any) -> str | None:
    if value is None:
        return None
    if value.utcoffset() is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def parse_quota_cli(stdout: str) -> dict[str, dict[str, Any]]:
    start = stdout.find("[")
    if start < 0:
        raise ValueError("Kaggle quota output did not contain a JSON array")
    rows = json.loads(stdout[start:])
    if not isinstance(rows, list):
        raise ValueError("Kaggle quota output was not a JSON array")
    return {str(row.get("resource", "")).upper(): row for row in rows if isinstance(row, dict)}


def normalize_gpu_quota(
    cli_row: dict[str, Any], sdk_quota: Any | None, reset_at: str | None, observed_at: str
) -> dict[str, Any]:
    """Keep Kaggle's CLI values and exact SDK durations distinct and labeled."""
    cli_used = hours(cli_row.get("used"))
    cli_remaining = hours(cli_row.get("remaining"))
    cli_total = hours(cli_row.get("total"))
    used = _td_hours(getattr(sdk_quota, "time_used", None)) if sdk_quota else cli_used
    total = _td_hours(getattr(sdk_quota, "total_time_allowed", None)) if sdk_quota else cli_total
    reserved = _td_hours(getattr(sdk_quota, "time_reserved", None)) if sdk_quota else None
    minimum = _td_hours(getattr(sdk_quota, "minimum_time_allowed", None)) if sdk_quota else None
    if cli_remaining is not None:
        remaining = cli_remaining
        remaining_source = "Kaggle CLI output (total_time_allowed minus time_used; rounded to 0.01h)"
    elif used is not None and total is not None:
        remaining = max(0.0, total - used)
        remaining_source = "locally derived from SDK total_time_allowed minus time_used"
    else:
        remaining = None
        remaining_source = "unavailable"
    after_reservation = max(0.0, total - used - reserved) if total is not None and used is not None and reserved is not None else None
    return {
        "status": "verified" if used is not None and total is not None and reset_at else "partial",
        "total_hours": total,
        "used_hours": used,
        "remaining_hours": remaining,
        "remaining_hours_source": remaining_source,
        "remaining_after_reserved_hours": after_reservation,
        "reserved_hours": reserved,
        "reserved_status": "returned" if reserved is not None else "not returned by API",
        "minimum_guaranteed_hours": minimum,
        "is_pay_to_scale_enabled": getattr(sdk_quota, "is_pay_to_scale_enabled", None) if sdk_quota else None,
        "has_ever_run": getattr(sdk_quota, "has_ever_run", None) if sdk_quota else None,
        "reset_at": reset_at,
        "source": "kaggle quota --format json and installed SDK GetAcceleratorQuotaStatistics",
        "observed_at": observed_at,
        "cli_values": {"used": cli_used, "remaining": cli_remaining, "total": cli_total},
    }


def summarize_kernel_listing(result: dict[str, Any], observed_at: str) -> dict[str, Any]:
    text = result.get("stdout", "")
    start = text.find("[")
    rows: list[Any] = []
    parse_error = None
    if start >= 0:
        try:
            parsed = json.loads(text[start:])
            rows = parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            parse_error = "CLI response did not parse as JSON"
    next_page = "Next Page Token" in text or "Next page token" in text
    fields = sorted(rows[0].keys()) if rows and isinstance(rows[0], dict) else []
    return {
        "status": "observed" if result.get("exit_code") == 0 and not result.get("timed_out") else "failed",
        "source": "kaggle kernels list --mine --format json --page-size 100",
        "observed_at": observed_at,
        "kernel_records_returned": len(rows),
        "next_page_token_reported": next_page,
        "fields_returned": fields,
        "status_field_exposed": any("status" in str(k).casefold() for k in fields),
        "session_identifier_exposed": any("session" in str(k).casefold() and "id" in str(k).casefold() for k in fields),
        "error": parse_error or (result.get("stderr") or None) if result.get("exit_code") != 0 else parse_error,
    }


def unavailable_session_inventory(kernel_listing: dict[str, Any], observed_at: str, reserved_hours: float | None) -> dict[str, Any]:
    """Do not infer active sessions or slot counts from notebook metadata."""
    return {
        "status": "unavailable",
        "observation_completeness": "incomplete",
        "observed_at": observed_at,
        "maximum_concurrent_gpu_sessions": "unknown",
        "occupied_gpu_slots": "unknown",
        "available_gpu_slots": "unknown",
        "active_gpu_session_count": "unknown",
        "active_gpu_sessions": "unknown",
        "slot_availability_status": "not exposed by the installed Kaggle API/SDK",
        "account_kernel_listing": kernel_listing,
        "quota_reserved_hours": reserved_hours,
        "quota_reservation_is_a_slot_count": False,
        "interactive_sessions_observable": False,
        "committed_execution_status_scope": "per kernel/version only, through GetKernelSessionStatus",
        "session_listing_source": "installed KernelsApiClient exposes per-kernel status but no account-wide list-sessions method; quota API has no slot limit/count fields",
        "limitations": [
            "kaggle kernels list inventories kernel records, not active sessions, and returns no session ids or status",
            "per-kernel status needs a known owner/kernel/version and does not enumerate interactive browser sessions",
            "the API exposes neither maximum concurrent GPU sessions nor account-wide occupied/available GPU slots",
            "time_reserved, when returned, is reserved quota time and is not a session-slot count",
            "a T4x2 machine shape describes devices attached to one session, not two session slots",
        ],
    }


def read_state(path: Path = STATE_PATH) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def write_state(state: dict[str, Any], path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="account-state-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def refresh_local_commit_state(path: Path = STATE_PATH, runs_path: Path = RUNS_PATH) -> dict[str, Any]:
    """Record locally evidenced commit activity without claiming account-wide completeness."""
    state = read_state(path) or {"schema_version": 1, "overall_status": "partial", "account": {}, "quota": {}, "sessions": {}}
    prior = state.get("commit_slots", {})
    running: list[dict[str, Any]] = []
    queued: list[dict[str, Any]] = []
    accepted_active: list[dict[str, Any]] = []
    cancellation_requested: list[dict[str, Any]] = []
    uncertain_termination: list[dict[str, Any]] = []
    terminal_runs: list[dict[str, Any]] = []
    accepted: list[tuple[str, dict[str, Any]]] = []
    records_by_id: dict[str, dict[str, Any]] = {}
    latest_status_at: str | None = None
    observed_limit_error: dict[str, Any] | None = None
    if runs_path.exists():
        for record_path in sorted(runs_path.glob("*.json")):
            try:
                run = json.loads(record_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            submission = run.get("submission") or {}
            records_by_id[run.get("run_id", "")] = run
            result = submission.get("result") or {}
            if run.get("version") is not None and result.get("exit_code") == 0 and not result.get("timed_out"):
                accepted.append((submission.get("accepted_at", submission.get("intent_recorded_at", "")), run))
            latest_status = None
            latest_status_at_for_run = None
            for item in reversed(run.get("observations", [])):
                if item.get("operation") == "status":
                    observed_status = item.get("status")
                    observed_at = item.get("at")
                    latest_status = observed_status
                    latest_status_at_for_run = observed_at
                    if observed_at and (latest_status_at is None or observed_at > latest_status_at):
                        latest_status_at = observed_at
                    entry = {
                            "run_id": run.get("run_id"), "kernel": run.get("kernel"),
                            "version": run.get("version"), "compute": run.get("compute"),
                            "remote_status": observed_status, "observed_at": observed_at,
                            "queue_timeout_reached": bool((run.get("queue") or {}).get("timeout_reached")),
                            "queue_elapsed_seconds": (run.get("queue") or {}).get("elapsed_seconds_since_acceptance"),
                        }
                    if observed_status == "KernelWorkerStatus.RUNNING":
                        running.append(entry)
                    elif observed_status in {"KernelWorkerStatus.QUEUED", "KernelWorkerStatus.INITIALIZING"}:
                        queued.append(entry)
                    elif observed_status == "KernelWorkerStatus.CANCEL_REQUESTED":
                        cancellation_requested.append(entry)
                    elif observed_status in {"KernelWorkerStatus.COMPLETE", "KernelWorkerStatus.ERROR", "KernelWorkerStatus.CANCEL_ACKNOWLEDGED"}:
                        terminal_runs.append(entry)
                    break
            if run.get("version") is not None and latest_status not in {
                "KernelWorkerStatus.COMPLETE", "KernelWorkerStatus.ERROR", "KernelWorkerStatus.CANCEL_ACKNOWLEDGED",
                "KernelWorkerStatus.CANCELLED", "KernelWorkerStatus.CANCELED"
            }:
                active_record = {"run_id": run.get("run_id"), "kernel": run.get("kernel"),
                                 "version": run.get("version"), "compute": run.get("compute"),
                                 "latest_remote_status": latest_status or "unknown",
                                 "last_status_at": latest_status_at_for_run,
                                 "queue_timeout_reached": bool((run.get("queue") or {}).get("timeout_reached"))}
                accepted_active.append(active_record)
                if (run.get("queue") or {}).get("cancellation_status") in {"requested", "uncertain"}:
                    uncertain_termination.append(active_record)
            if (submission.get("classification") == "COMMIT_SLOT_EXHAUSTED"):
                observed_limit_error = {
                    "run_id": run.get("run_id"),
                    "at": submission.get("rejection_observed_at", submission.get("classified_at")),
                    "classification": submission.get("classification"),
                    "diagnostic": submission.get("result", {}),
                    "classification_details": submission.get("error_details", {}),
                    "active_local_commits_at_rejection": submission.get("active_local_commits_at_rejection"),
                    "active_local_run_ids_at_rejection": submission.get("active_local_run_ids_at_rejection", []),
                }
    accepted.sort(key=lambda pair: pair[0])
    previous_limit = prior.get("observed_concurrent_commit_limit", "unknown")
    capacity_by_scope = prior.get("capacity_by_scope", {})
    last_rejection_at = prior.get("last_slot_limit_rejection_timestamp")
    last_error = prior.get("last_slot_limit_error")
    if observed_limit_error:
        last_rejection_at = observed_limit_error.get("at")
        last_error = observed_limit_error
        details = observed_limit_error.get("classification_details", {})
        scope = details.get("capacity_scope")
        reported_limit = details.get("reported_session_limit")
        if scope and isinstance(reported_limit, int):
            capacity_by_scope[scope] = {
                "reported_limit": reported_limit, "source": "explicit Kaggle rejection response",
                "observed_at": last_rejection_at, "run_id": observed_limit_error.get("run_id"),
                "confidence": "direct response; external activity inventory incomplete",
            }
        rejected_active_count = observed_limit_error.get("active_local_commits_at_rejection")
        if isinstance(rejected_active_count, int):
            prior["maximum_experimentally_verified_concurrency"] = max(
                int(prior.get("maximum_experimentally_verified_concurrency", 0)), rejected_active_count
            )
            prior["maximum_experimentally_verified_concurrency_at"] = last_rejection_at
            run_ids = observed_limit_error.get("active_local_run_ids_at_rejection", [])
            counts: dict[str, int] = {}
            for active_id in run_ids:
                compute = records_by_id.get(active_id, {}).get("compute")
                if compute in {"cpu", "gpu"}:
                    counts[compute] = counts.get(compute, 0) + 1
            prior["maximum_experimentally_verified_by_compute"] = {
                **prior.get("maximum_experimentally_verified_by_compute", {}),
                **{key: max(value, int(prior.get("maximum_experimentally_verified_by_compute", {}).get(key, 0))) for key, value in counts.items()},
            }
            prior["maximum_concurrency_evidence"] = {
                "count": rejected_active_count,
                "compute_counts": counts,
                "observed_at": last_rejection_at,
                "run_ids": run_ids,
                "basis": "Each listed local run had a recent remote RUNNING status; retrieved completion artifacts independently record overlapping execution intervals.",
            }
    latest_accepted = accepted[-1] if accepted else None
    latest_accept_time = latest_accepted[0] if latest_accepted else prior.get("last_successful_submission_timestamp")
    accept_at = latest_accepted[0] if latest_accepted else prior.get("last_successful_submission_timestamp")
    status_is_new = bool(latest_status_at and (not prior.get("last_status_observation_at") or latest_status_at > prior["last_status_observation_at"]))
    if latest_status_at and latest_status_at >= max([x for x in (accept_at, last_rejection_at) if x], default=""):
        availability = {"status": "local_runs_observed", "observed_at": latest_status_at,
                        "locally_running_count": len(running), "locally_queued_count": len(queued)}
        exhaustion = "not_observed_after_newer_status"
    elif last_rejection_at and last_rejection_at >= max([x for x in (accept_at,) if x], default=""):
        availability = {"status": "no_slot_for_submission", "observed_at": last_rejection_at,
                        "run_id": (observed_limit_error or last_error or {}).get("run_id")}
        exhaustion = "observed_at_timestamp"
    elif latest_accepted and (not prior.get("last_successful_submission_timestamp") or accept_at > prior["last_successful_submission_timestamp"]):
        availability = {"status": "submission_accepted", "observed_at": accept_at,
                        "run_id": latest_accepted[1].get("run_id"), "kernel": latest_accepted[1].get("kernel")}
        exhaustion = "not_observed_after_newer_acceptance"
    else:
        availability = prior.get("last_observed_commit_availability", {"status": "unknown", "observed_at": None})
        exhaustion = prior.get("slot_exhaustion_status", "not_observed")
    if len(running) > int(prior.get("maximum_experimentally_verified_concurrency", 0)) and status_is_new:
        prior["maximum_experimentally_verified_concurrency"] = len(running)
        prior["maximum_experimentally_verified_concurrency_at"] = latest_status_at
    by_compute = prior.get("maximum_experimentally_verified_by_compute", {})
    evidence_by_compute = prior.get("maximum_concurrency_evidence_by_compute", {})
    for compute in ("cpu", "gpu"):
        matching = [item for item in running if item.get("compute") == compute]
        count = len(matching)
        if status_is_new and count > int(by_compute.get(compute, 0)):
            by_compute[compute] = count
            prior[f"maximum_experimentally_verified_{compute}_running_at"] = latest_status_at
        if count > int((evidence_by_compute.get(compute) or {}).get("count", 0)):
            evidence_by_compute[compute] = {
                "count": count,
                "observed_at": latest_status_at,
                "run_ids": [item.get("run_id") for item in matching],
                "basis": "Distinct locally tracked notebook runs with recent remote RUNNING status; device count does not multiply session slots.",
            }
    prior.update({
        "observed_concurrent_commit_limit": previous_limit,
        "capacity_by_scope": capacity_by_scope,
        "cpu_batch_session_capacity": capacity_by_scope.get("cpu_batch", {"status": "unknown"}),
        "gpu_batch_session_capacity": capacity_by_scope.get("gpu_batch", {"status": "unknown"}),
        "account_wide_commit_capacity": capacity_by_scope.get("account_wide", {"status": "unknown"}),
        "maximum_experimentally_verified_by_compute": by_compute,
        "maximum_concurrency_evidence_by_compute": evidence_by_compute,
        "maximum_concurrency_evidence": prior.get("maximum_concurrency_evidence", {}),
        "maximum_experimentally_verified_concurrency": int(prior.get("maximum_experimentally_verified_concurrency", 0)),
        "locally_tracked_running_notebooks": running,
        "locally_tracked_running_count": len(running),
        "locally_tracked_queued_notebooks": queued,
        "locally_tracked_queued_count": len(queued),
        "locally_tracked_cancellation_requested_notebooks": cancellation_requested,
        "locally_tracked_cancellation_requested_count": len(cancellation_requested),
        "locally_tracked_uncertain_termination_notebooks": uncertain_termination,
        "locally_tracked_uncertain_termination_count": len(uncertain_termination),
        "locally_tracked_verified_terminal_count": len(terminal_runs),
        "queued_sessions_may_occupy_batch_capacity": True,
        "locally_tracked_accepted_nonterminal_runs": accepted_active,
        "locally_tracked_accepted_nonterminal_count": len(accepted_active),
        "account_wide_inventory_completeness": "incomplete; external notebook activity may be unobservable",
        "last_observed_commit_availability": availability,
        "slot_exhaustion_status": exhaustion,
        "last_successful_submission_timestamp": accept_at,
        "last_slot_limit_rejection_timestamp": last_rejection_at,
        "last_slot_limit_error": last_error,
        "last_status_observation_at": latest_status_at or prior.get("last_status_observation_at"),
        "observation_source": "locally recorded official Kaggle kernels push responses and per-kernel status observations",
        "observation_timestamp": max([x for x in (latest_status_at, accept_at, last_rejection_at) if x], default=None),
        "confidence": "direct for listed local runs; account-wide completeness unavailable",
        "observation_completeness": "incomplete",
        "shared_cpu_gpu_pool_hypothesis": prior.get("shared_cpu_gpu_pool_hypothesis", "unverified; no mixed CPU/GPU overlap recorded"),
        "stale_after_seconds": STALE_AFTER.total_seconds(),
    })
    for obsolete in ("minimum_concurrent_local_commits_observed", "minimum_concurrent_local_commits_observed_at",
                     "locally_tracked_active_notebook_commits", "locally_tracked_active_count"):
        prior.pop(obsolete, None)
    state["commit_slots"] = prior
    write_state(state, path)
    refresh_gpu_budget_accounting(path, runs_path)
    return prior


def gpu_run_quota_upper_bound(run: dict[str, Any]) -> float:
    """Conservatively reserve runtime × attached-device count for each possible GPU run."""
    seconds = run.get("runtime_limit_seconds")
    devices = run.get("gpu_device_count")
    if run.get("compute") != "gpu" or not isinstance(seconds, (int, float)) or not isinstance(devices, int) or devices < 1:
        return 0.0
    return float(seconds) * devices / 3600.0


def gpu_submission_budget_projection(run: dict[str, Any], budget: dict[str, Any]) -> dict[str, Any]:
    cap = float(budget["authorized_cumulative_gpu_hours"])
    already_used = max(float(budget.get("booked_worst_case_hours", 0)),
                       float(budget.get("observed_quota_delta_hours") or 0))
    upper_bound = gpu_run_quota_upper_bound(run)
    return {
        "already_used_or_reserved_hours": already_used,
        "next_run_upper_bound_hours": upper_bound,
        "projected_cumulative_hours": already_used + upper_bound,
        "authorized_cumulative_gpu_hours": cap,
        "allowed": already_used + upper_bound <= cap + 1e-9,
    }


def update_gpu_test_budget(
    path: Path = STATE_PATH,
    runs_path: Path = RUNS_PATH,
    authorized_cap_hours: float | None = None,
) -> dict[str, Any]:
    """Initialize or refresh a cumulative GPU-test cap against Kaggle quota observations."""
    state = read_state(path) or {}
    quota = state.get("quota", {}).get("gpu", {})
    budget = state.get("gpu_test_budget")
    if budget is None:
        if authorized_cap_hours is None:
            raise ValueError("GPU test budget is not initialized; set an authorized cap after a quota refresh")
        if quota.get("status") != "verified" or quota.get("used_hours") is None:
            raise ValueError("A verified GPU quota observation is required to initialize the budget")
        budget = {
            "authorized_cumulative_gpu_hours": float(authorized_cap_hours),
            "quota_baseline_used_hours": float(quota["used_hours"]),
            "quota_baseline_reset_at": quota.get("reset_at"),
            "quota_baseline_observed_at": quota.get("observed_at"),
            "source": "user-authorized cap and Kaggle quota baseline",
        }
    elif authorized_cap_hours is not None and float(authorized_cap_hours) != float(budget.get("authorized_cumulative_gpu_hours", -1)):
        previous_cap = float(budget.get("authorized_cumulative_gpu_hours", 0))
        requested_cap = float(authorized_cap_hours)
        if requested_cap < previous_cap:
            raise ValueError("An authorized GPU test budget cannot be lowered below its previous cap")
        budget.setdefault("authorization_history", []).append({
            "at": utc_now(),
            "previous_cap_hours": previous_cap,
            "authorized_cumulative_gpu_hours": requested_cap,
            "source": "explicit user authorization supplied with account gpu-budget --cap-hours",
        })
        budget["authorized_cumulative_gpu_hours"] = requested_cap

    booked = 0.0
    gpu_run_ids: list[str] = []
    if runs_path.exists():
        for record_path in runs_path.glob("*.json"):
            try:
                run = json.loads(record_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if run.get("compute") != "gpu":
                continue
            submission = run.get("submission") or {}
            if submission.get("classification") == "COMMIT_SLOT_EXHAUSTED" or run.get("state") == "rejected_commit_limit":
                continue
            result = submission.get("result") or {}
            maybe_accepted = run.get("version") is not None or run.get("state") in {"submitting", "uncertain"}
            if maybe_accepted:
                bound = run.get("gpu_quota_upper_bound_hours") or gpu_run_quota_upper_bound(run)
                booked += bound
                gpu_run_ids.append(run.get("run_id", record_path.stem))

    used_now = quota.get("used_hours")
    reset_matches = quota.get("reset_at") == budget.get("quota_baseline_reset_at")
    observed_delta = max(0.0, float(used_now) - float(budget["quota_baseline_used_hours"])) if used_now is not None and reset_matches else None
    conservative_used = max(booked, observed_delta or 0.0)
    cap = float(budget["authorized_cumulative_gpu_hours"])
    budget.update({
        "latest_quota_used_hours": used_now,
        "latest_quota_observed_at": quota.get("observed_at"),
        "observed_quota_delta_hours": observed_delta,
        "observed_quota_reset_matches_baseline": reset_matches,
        "booked_worst_case_hours": booked,
        "booked_run_ids": sorted(gpu_run_ids),
        "conservative_budget_used_hours": conservative_used,
        "budget_remaining_hours": max(0.0, cap - conservative_used),
        "status": "within_budget" if conservative_used <= cap else "budget_exceeded",
        "device_time_assumption": "upper bounds use remote runtime limit × configured accelerator device count; actual quota delta is also observed separately",
    })
    state["gpu_test_budget"] = budget
    write_state(state, path)
    return budget


@contextmanager
def gpu_budget_lock(path: Path | None = None):
    """Serialize local reservation decisions across concurrent Runner processes."""
    lock_path = path or (STATE_PATH.parent / "gpu-budget.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        import msvcrt
        while True:
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EDEADLK}:
                    raise
                time.sleep(0.05)
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def _positive_finite(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a positive finite number")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a positive finite number") from None
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{label} must be a positive finite number")
    return number


def set_gpu_task_budget(
    task_id: str,
    cap_device_hours: float,
    path: Path = STATE_PATH,
    at: str | None = None,
) -> dict[str, Any]:
    """Record explicit user authorization for one cumulative task envelope."""
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,79}", task_id):
        raise ValueError("task_id must be 2-80 letters, digits, dots, underscores, or hyphens")
    cap = _positive_finite(cap_device_hours, "cap_device_hours")
    state = read_state(path) or {}
    tasks = state.setdefault("gpu_task_budgets", {})
    current = tasks.get(task_id)
    timestamp = at or utc_now()
    if current:
        old_cap = _positive_finite(current.get("authorized_device_hours"), "stored task budget")
        if cap < old_cap:
            raise ValueError("An authorized task budget cannot be lowered; use a new task_id for a new envelope")
        if cap > old_cap:
            current.setdefault("authorization_history", []).append({
                "at": timestamp, "previous_device_hours": old_cap,
                "authorized_device_hours": cap,
                "source": "explicit user authorization through account task-budget set",
            })
            current["authorized_device_hours"] = cap
    else:
        quota = state.get("quota", {}).get("gpu", {})
        current = {
            "task_id": task_id,
            "authorized_device_hours": cap,
            "unit": "GPU device-hours",
            "authorized_at": timestamp,
            "source": "explicit user authorization through account task-budget set",
            "quota_observation_at_authorization": quota.get("observed_at"),
            "quota_reset_at_authorization": quota.get("reset_at"),
            "authorization_history": [{
                "at": timestamp, "authorized_device_hours": cap,
                "source": "explicit user authorization through account task-budget set",
            }],
        }
        tasks[task_id] = current
    write_state(state, path)
    return current


def _run_budget_amount(run: dict[str, Any]) -> tuple[float, float]:
    entry = run.get("gpu_budget") or {}
    reserved = max(0.0, float(entry.get("reservation_device_hours", 0.0) or 0.0))
    settled = max(0.0, float(entry.get("settled_device_hours", 0.0) or 0.0))
    return reserved, settled


def gpu_budget_totals(
    runs_path: Path = RUNS_PATH,
    experiment_id: str | None = None,
    task_id: str | None = None,
    exclude_run_id: str | None = None,
) -> dict[str, Any]:
    reserved = settled = 0.0
    reserved_runs: list[str] = []
    settled_runs: list[str] = []
    if runs_path.exists():
        for record_path in runs_path.glob("*.json"):
            try:
                run = json.loads(record_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if run.get("compute") != "gpu" or run.get("run_id") == exclude_run_id:
                continue
            budget = run.get("gpu_budget") or {}
            if experiment_id and run.get("experiment_id") != experiment_id:
                continue
            if task_id and budget.get("task_id") != task_id:
                continue
            run_reserved, run_settled = _run_budget_amount(run)
            reserved += run_reserved
            settled += run_settled
            if run_reserved > 0:
                reserved_runs.append(run.get("run_id", record_path.stem))
            if run_settled > 0:
                settled_runs.append(run.get("run_id", record_path.stem))
    return {
        "reserved_device_hours": round(reserved, 9),
        "settled_device_hours": round(settled, 9),
        "committed_device_hours": round(reserved + settled, 9),
        "reserved_run_ids": sorted(reserved_runs),
        "settled_run_ids": sorted(settled_runs),
    }


def gpu_submission_budget_decision(
    run: dict[str, Any],
    path: Path = STATE_PATH,
    runs_path: Path = RUNS_PATH,
    at: str | None = None,
) -> dict[str, Any]:
    """Apply experiment, task, and separately labeled account-quota checks."""
    state = read_state(path) or {}
    policy = run.get("gpu_budget_authorization") or {}
    task_id = policy.get("task_id")
    unit = "GPU device-hours"
    maximum = float(run.get("gpu_budget_maximum_device_hours") or gpu_run_quota_upper_bound(run))
    reasons: list[str] = []
    checks: dict[str, Any] = {}

    exp_cap = policy.get("experiment_device_hours")
    if exp_cap is not None:
        exp_cap = _positive_finite(exp_cap, "gpu_budget_device_hours")
        totals = gpu_budget_totals(runs_path, experiment_id=run.get("experiment_id"), exclude_run_id=run.get("run_id"))
        remaining = max(0.0, exp_cap - totals["committed_device_hours"])
        checks["experiment"] = {"authorized_device_hours": exp_cap, **totals,
                                 "remaining_device_hours": round(remaining, 9),
                                 "allowed": maximum <= remaining + 1e-9}
        if maximum > remaining + 1e-9:
            reasons.append("maximum attempt exposure exceeds remaining experiment authorization")
    elif not task_id:
        checks["experiment"] = {"authorized_device_hours": None, "allowed": False}
        reasons.append("GPU experiment has no explicit experiment budget or task budget allocation")

    if task_id:
        task = (state.get("gpu_task_budgets") or {}).get(task_id)
        if not task:
            checks["task"] = {"task_id": task_id, "allowed": False, "status": "not_authorized"}
            reasons.append(f"task GPU budget {task_id!r} has no explicit authorization")
        else:
            task_cap = _positive_finite(task.get("authorized_device_hours"), "authorized task budget")
            totals = gpu_budget_totals(runs_path, task_id=task_id, exclude_run_id=run.get("run_id"))
            remaining = max(0.0, task_cap - totals["committed_device_hours"])
            checks["task"] = {"task_id": task_id, "authorized_device_hours": task_cap, **totals,
                               "remaining_device_hours": round(remaining, 9),
                               "allowed": maximum <= remaining + 1e-9}
            if maximum > remaining + 1e-9:
                reasons.append("maximum attempt exposure exceeds remaining task authorization")

    quota = state.get("quota", {}).get("gpu", {})
    observed_at = quota.get("observed_at")
    freshness = timestamp_freshness(observed_at, datetime.fromisoformat(at) if at else None)
    quota_remaining = quota.get("remaining_after_reserved_hours")
    if quota_remaining is None:
        quota_remaining = quota.get("remaining_hours")
    quota_ok = (quota.get("status") == "verified" and freshness["status"] == "fresh"
                and isinstance(quota_remaining, (int, float)) and quota_remaining > 0)
    checks["kaggle_quota"] = {
        "status": quota.get("status", "unavailable"),
        "remaining_quota_hours": quota_remaining,
        "reset_at": quota.get("reset_at"),
        "observed_at": observed_at,
        "freshness": freshness,
        "allowed": quota_ok,
        "comparison_to_device_hours": "not performed; Kaggle quota-hours are not assumed equivalent to GPU device-hours",
    }
    if not quota_ok:
        reasons.append("a fresh verified Kaggle GPU quota observation with positive remaining quota is required")

    return {
        "allowed": not reasons,
        "unit": unit,
        "run_id": run.get("run_id"),
        "experiment_id": run.get("experiment_id"),
        "task_id": task_id,
        "maximum_attempt_exposure_device_hours": round(maximum, 9),
        "accounting_method": "remote timeout seconds × configured accelerator device count / 3600",
        "accounting_confidence": "conservative device-hour exposure bound; not Kaggle-reported quota consumption",
        "checks": checks,
        "reasons": reasons,
    }


def settle_gpu_budget(run: dict[str, Any], outcome: str, observed_at: str | None = None) -> dict[str, Any] | None:
    """Settle once on terminal evidence; only explicit pre-execution rejection releases."""
    budget = run.get("gpu_budget")
    if not budget:
        return None
    if budget.get("settlement_status") in {"settled", "released"}:
        return budget
    at = observed_at or utc_now()
    if outcome == "explicitly_rejected_before_execution":
        budget.update({"reservation_device_hours": 0.0, "settled_device_hours": 0.0,
                       "reservation_status": "released", "settlement_status": "released",
                       "settlement_method": "explicit Kaggle batch session capacity rejection; no execution version returned",
                       "settled_at": at})
    elif outcome in {"complete", "error", "cancelled"}:
        amount = float(budget.get("maximum_attempt_exposure_device_hours", 0.0))
        budget.update({"reservation_device_hours": 0.0, "settled_device_hours": amount,
                       "reservation_status": "settled", "settlement_status": "settled",
                       "settlement_method": "terminal remote state; conservatively settle full timeout × device count because exact Kaggle per-run quota charge is unavailable",
                       "settled_at": at})
    else:
        return budget
    return budget


def refresh_gpu_budget_accounting(path: Path = STATE_PATH, runs_path: Path = RUNS_PATH) -> dict[str, Any]:
    state = read_state(path) or {}
    summaries: dict[str, Any] = {}
    for task_id, task in (state.get("gpu_task_budgets") or {}).items():
        totals = gpu_budget_totals(runs_path, task_id=task_id)
        cap = float(task.get("authorized_device_hours", 0.0))
        summaries[task_id] = {
            **totals, "authorized_device_hours": cap,
            "remaining_authorized_device_hours": round(max(0.0, cap - totals["settled_device_hours"]), 9),
            "remaining_unreserved_device_hours": round(max(0.0, cap - totals["committed_device_hours"]), 9),
            "unit": "GPU device-hours", "observation_completeness": "locally tracked attempts only",
        }
    accounting = {
        "unit": "GPU device-hours",
        "task_budgets": summaries,
        "observed_at": utc_now(),
        "source": "per-run GPU budget reservations and settlements; not a Kaggle quota measurement",
        "account_wide_activity_completeness": "incomplete; external GPU sessions may be unobservable",
    }
    state["gpu_budget_accounting"] = accounting
    write_state(state, path)
    return accounting


def record_mixed_capacity_observation(
    phase: str,
    executions: list[dict[str, Any]],
    path: Path = STATE_PATH,
    at: str | None = None,
) -> dict[str, Any]:
    """Persist mixed CPU/GPU overlap only when notebook intervals intersect."""
    if not executions:
        raise ValueError("At least one execution interval is required")
    parsed: list[tuple[dict[str, Any], datetime, datetime]] = []
    for execution in executions:
        compute = execution.get("compute")
        if compute not in {"cpu", "gpu"}:
            raise ValueError("Each execution interval must identify CPU or GPU compute")
        start = datetime.fromisoformat(str(execution["start_at"]).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(execution["end_at"]).replace("Z", "+00:00"))
        if start.utcoffset() is None or end.utcoffset() is None or end <= start:
            raise ValueError("Execution intervals must have timezone-aware increasing timestamps")
        parsed.append((execution, start.astimezone(timezone.utc), end.astimezone(timezone.utc)))
    cpus = [row for row in parsed if row[0]["compute"] == "cpu"]
    gpus = [row for row in parsed if row[0]["compute"] == "gpu"]
    if not cpus or not gpus:
        raise ValueError("Mixed-capacity evidence requires both CPU and GPU executions")
    overlap_start = max(row[1] for row in parsed)
    overlap_end = min(row[2] for row in parsed)
    verified = overlap_start < overlap_end
    observation = {
        "phase": phase,
        "observed_at": at or utc_now(),
        "source": "verified notebook artifact execution start/end timestamps",
        "coexistence_verified": verified,
        "overlap_start_at": overlap_start.isoformat() if verified else "none",
        "overlap_end_at": overlap_end.isoformat() if verified else "none",
        "cpu_concurrent_count": len(cpus) if verified else 0,
        "gpu_concurrent_count": len(gpus) if verified else 0,
        "total_concurrent_count": len(parsed) if verified else 0,
        "run_ids": [row[0].get("run_id", "unknown") for row in parsed],
        "execution_intervals": [dict(row[0]) for row in parsed],
        "account_wide_inventory_completeness": "incomplete; external notebook activity may be unobservable",
        "confidence": "direct overlap from local artifacts; only listed controlled runs are counted",
    }
    state = read_state(path) or {"schema_version": 1, "account": {}, "quota": {}, "sessions": {}}
    slots = state.setdefault("commit_slots", {})
    history = slots.setdefault("mixed_compute_observations", [])
    history.append(observation)
    if verified:
        if (len(parsed) > int(slots.get("maximum_experimentally_verified_concurrency", 0))
                or int((slots.get("maximum_concurrency_evidence") or {}).get("count", 0)) < len(parsed)):
            slots["maximum_experimentally_verified_concurrency"] = max(
                len(parsed), int(slots.get("maximum_experimentally_verified_concurrency", 0))
            )
            slots["maximum_experimentally_verified_concurrency_at"] = observation["observed_at"]
            slots["maximum_concurrency_evidence"] = {
                "count": len(parsed),
                "compute_counts": {"cpu": len(cpus), "gpu": len(gpus)},
                "observed_at": observation["observed_at"],
                "overlap_start_at": observation["overlap_start_at"],
                "overlap_end_at": observation["overlap_end_at"],
                "run_ids": observation["run_ids"],
                "basis": "Verified intersecting execution artifact intervals; only listed controlled runs are counted.",
                "is_platform_maximum": False,
            }
        prior_capacity = slots.setdefault("capacity_by_scope", {}).get("mixed_cpu_gpu")
        counts = {"cpu": len(cpus), "gpu": len(gpus), "total": len(parsed)}
        if not prior_capacity or counts["total"] > prior_capacity.get("maximum_concurrent_total", 0):
            slots["capacity_by_scope"]["mixed_cpu_gpu"] = {
                "status": "coexistence_verified",
                "maximum_concurrent_cpu": counts["cpu"],
                "maximum_concurrent_gpu": counts["gpu"],
                "maximum_concurrent_total": counts["total"],
                "observed_at": observation["observed_at"],
                "overlap_start_at": observation["overlap_start_at"],
                "overlap_end_at": observation["overlap_end_at"],
                "run_ids": observation["run_ids"],
                "source": observation["source"],
                "confidence": observation["confidence"],
                "account_wide_inventory_completeness": observation["account_wide_inventory_completeness"],
                "is_platform_maximum": False,
            }
    slots["shared_cpu_gpu_pool_hypothesis"] = (
        "coexistence directly verified for the listed interval; universal pool independence or maximum remains unverified"
        if verified else "mixed CPU/GPU execution overlap was not verified"
    )
    write_state(state, path)
    return observation


def timestamp_freshness(raw: str | None, now: datetime | None = None) -> dict[str, Any]:
    if not raw:
        return {"status": "stale", "age_seconds": None, "max_age_seconds": STALE_AFTER.total_seconds()}
    timestamp = datetime.fromisoformat(raw)
    if timestamp.utcoffset() is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    age = max(0.0, (now.astimezone(timezone.utc) - timestamp.astimezone(timezone.utc)).total_seconds())
    return {
        "status": "fresh" if age <= STALE_AFTER.total_seconds() else "stale",
        "age_seconds": age,
        "max_age_seconds": STALE_AFTER.total_seconds(),
    }


def freshness(state: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    return timestamp_freshness(state.get("account", {}).get("last_refresh_at"), now)


def refresh_account_state(path: Path = STATE_PATH) -> dict[str, Any]:
    """Refresh authenticated quota and record explicit session-inventory limits."""
    from .cli import authenticated_owner, child_environment, run_cli, sanitize

    previous = read_state(path) or {}
    previous_account = previous.get("account", {})
    previous_quota = previous.get("quota", {})
    previous_sessions = previous.get("sessions", {})
    previous_commit_slots = previous.get("commit_slots", {})
    previous_gpu_test_budget = previous.get("historical_gpu_test_budget", previous.get("gpu_test_budget"))
    previous_gpu_task_budgets = previous.get("gpu_task_budgets", {})
    attempt_at = utc_now()
    errors: list[str] = []
    try:
        owner = authenticated_owner()
    except Exception as exc:
        _, configured_owner = __import__("kaggle_agent.cli", fromlist=["dotenv_auth"]).dotenv_auth()
        _, token = child_environment()
        message = sanitize(str(exc))
        if token:
            message = message.replace(token, "[REDACTED]")
        state = dict(previous)
        state["account"] = {
            **previous_account,
            "owner": previous_account.get("owner") or configured_owner,
            "authentication_status": "failed",
            "last_authentication_attempt_at": attempt_at,
            "last_refresh_at": previous_account.get("last_refresh_at"),
            "last_refresh_attempt": {"at": attempt_at, "status": "failed", "error": message},
        }
        state.setdefault("quota", previous_quota)
        state.setdefault("sessions", previous_sessions)
        state["overall_status"] = "failed"
        state["state_file"] = str(path)
        write_state(state, path)
        return {"status": "failed", "state": state, "error": message, "exit_code": 1}

    auth_at = utc_now()
    cli_result = run_cli(["quota", "--format", "json"], 60)
    observed_at = utc_now()
    gpu_quota = None
    tpu_quota = None
    reset_at = None
    quota_cli_ok = cli_result.get("exit_code") == 0 and not cli_result.get("timed_out")
    if quota_cli_ok:
        try:
            from .cli import _iso_from_quota_row
            rows = parse_quota_cli(cli_result["stdout"])
            gpu_row = rows.get("GPU")
            if gpu_row:
                reset_at = _iso_from_quota_row(gpu_row.get("refreshAt"))
            tpu_row = rows.get("TPU")
            if tpu_row:
                tpu_quota = {
                    "total_hours": hours(tpu_row.get("total")),
                    "used_hours": hours(tpu_row.get("used")),
                    "remaining_hours": hours(tpu_row.get("remaining")),
                    "reset_at": _iso_from_quota_row(tpu_row.get("refreshAt")),
                    "source": "kaggle quota --format json",
                    "observed_at": observed_at,
                }
        except Exception as exc:
            errors.append(f"quota CLI parse failed: {sanitize(str(exc))}")
            quota_cli_ok = False
    else:
        errors.append(f"quota CLI failed: {(cli_result.get('stdout', '') + ' ' + cli_result.get('stderr', '')).strip()[:500]}")

    sdk_detail = None
    sdk_error = None
    token, _ = __import__("kaggle_agent.cli", fromlist=["dotenv_auth"]).dotenv_auth()
    if token:
        from unittest.mock import patch
        try:
            from kaggle.api.kaggle_api_extended import KaggleApi
            with patch.dict(os.environ, {"KAGGLE_API_TOKEN": token}):
                api = KaggleApi()
                api.authenticate()
                if str(api.config_values.get("username", "")).casefold() != owner.casefold():
                    raise ValueError("SDK token identity did not match configured owner")
                sdk_response = api.quota_view()
            sdk_detail = sdk_response
            reset_at = _iso_utc(sdk_response.quota_refresh_time) or reset_at
            observed_at = utc_now()
        except Exception as exc:
            sdk_error = sanitize(str(exc)).replace(token, "[REDACTED]")
            errors.append(f"quota SDK details unavailable: {sdk_error[:500]}")

    if quota_cli_ok and sdk_detail is not None:
        gpu_row = rows.get("GPU")
        if gpu_row:
            gpu_quota = normalize_gpu_quota(gpu_row, sdk_detail.gpu_quota, reset_at, observed_at)
        else:
            errors.append("Kaggle quota response had no GPU row")
    elif quota_cli_ok:
        gpu_row = rows.get("GPU")
        if gpu_row:
            gpu_quota = normalize_gpu_quota(gpu_row, None, reset_at, observed_at)
    if gpu_quota is None:
        gpu_quota = previous_quota.get("gpu")

    kernels_at = utc_now()
    kernels_result = run_cli(["kernels", "list", "--mine", "--format", "json", "--page-size", "100"], 60)
    kernel_listing = summarize_kernel_listing(kernels_result, kernels_at)
    if kernel_listing["status"] == "failed":
        errors.append(f"kernel record listing failed: {kernel_listing.get('error') or 'unknown error'}")
    sessions = unavailable_session_inventory(
        kernel_listing, kernels_at, gpu_quota.get("reserved_hours") if isinstance(gpu_quota, dict) else None
    )
    # Preserve any explicitly user-recorded baseline; this is not an API result.
    if "user_reported_ground_truth" in previous_sessions:
        sessions["user_reported_ground_truth"] = previous_sessions["user_reported_ground_truth"]
    else:
        sessions["user_reported_ground_truth"] = {
            "available_gpu_slots": 1,
            "source": "user-provided manual observation",
            "observed_at": None,
            "timestamp_status": "not supplied",
        }
    sessions["slot_comparison"] = "not independently verifiable from this API; supplied ground truth has no timestamp"

    account = {
        **previous_account,
        "owner": owner,
        "authentication_status": "authenticated",
        "authentication_method": "ACCESS_TOKEN",
        "last_successful_authentication_check_at": auth_at,
        "last_authentication_attempt_at": auth_at,
        "last_refresh_at": observed_at if not errors else previous_account.get("last_refresh_at"),
        "last_refresh_attempt_at": observed_at,
    }
    status = "partial" if errors or sessions["status"] != "observed" else "verified"
    state = {
        "schema_version": 1,
        "overall_status": status,
        "state_path": str(path),
        "account": account,
        "quota": {
            "gpu": gpu_quota,
            "tpu": tpu_quota if tpu_quota is not None else previous_quota.get("tpu"),
            "last_successful_quota_refresh_at": observed_at if gpu_quota is not None else previous_quota.get("last_successful_quota_refresh_at"),
            "last_attempt": {
                "at": observed_at,
                "status": "verified" if gpu_quota and gpu_quota.get("status") == "verified" else "failed",
                "cli_exit_code": cli_result.get("exit_code"),
                "cli_timed_out": cli_result.get("timed_out"),
                "cli_stderr": cli_result.get("stderr", ""),
                "sdk_detail_error": sdk_error,
            },
        },
        "sessions": sessions,
        "commit_slots": previous_commit_slots,
        "historical_gpu_test_budget": previous_gpu_test_budget,
        "gpu_task_budgets": previous_gpu_task_budgets,
        "errors": errors,
        "sources": {
            "authentication": "official Kaggle CLI config view using .env KAGGLE_API_TOKEN",
            "quota": "official kaggle quota --format json plus installed Kaggle SDK GetAcceleratorQuotaStatistics",
            "sessions": "installed Kaggle CLI/SDK surface inspection plus account-scoped kernel-record listing; not an account-wide session inventory",
        },
    }
    write_state(state, path)
    if previous_gpu_task_budgets:
        refresh_gpu_budget_accounting(path)
    return {"status": status, "state": state, "errors": errors, "exit_code": 0 if status == "verified" else 2}
