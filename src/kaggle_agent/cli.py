from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
import errno
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from dotenv import dotenv_values


ROOT = Path.cwd()
DATA = ROOT / ".kaggle-agent"
RUNS = DATA / "runs"
WORK = DATA / "work"
ENV_FILE = ROOT / ".env"
VERSION_RE = re.compile(r"Kernel version\s+(\d+)\s+successfully pushed", re.I)
STATUS_RE = re.compile(r'has status "([^\"]+)"', re.I)
COMMIT_CAPACITY_RE = re.compile(r"Maximum batch CPU session count of (?P<limit>\d+) reached\.", re.I)
GPU_COMMIT_CAPACITY_RE = re.compile(r"Maximum batch GPU session count of (?P<limit>\d+) reached\.", re.I)
USERNAME_RE = re.compile(r"(?m)^- username:\s*(\S+)\s*$")
AUTH_METHOD_RE = re.compile(r"(?m)^- auth_method:\s*(\S+)\s*$")
SECRET_PATTERNS = (
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+"),
    re.compile(r"(?i)((?:api[_-]?key|token|password|secret)\s*[:=]\s*)\S+"),
)
UPSTREAM_ERROR_LINE_RE = re.compile(
    r"(?im)^\s*(?:error\s*:|kernel\s+(?:logs?|output|push)\s+error\b|"
    r"failed\s+to\s+(?:get|fetch|download)\b|unable\s+to\s+(?:get|fetch|download)\b|"
    r"could\s+not\s+(?:get|fetch|download)\b)"
)
RUNTIME_TABLE_RE = re.compile(rb"\r?\n\[runtime\]\r?\n")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalized_remote_state(remote_status: str) -> str:
    """Normalize the installed Kaggle status enum without discarding its raw value."""
    label = remote_status.rsplit(".", 1)[-1].upper()
    return {
        "QUEUED": "queued",
        "RUNNING": "running",
        "COMPLETE": "completed",
        "ERROR": "failed",
        "CANCEL_REQUESTED": "cancellation_requested",
        "CANCEL_ACKNOWLEDGED": "cancellation_acknowledged",
        "CANCELLED": "cancellation_acknowledged",
        "CANCELED": "cancellation_acknowledged",
        "NEW_SCRIPT": "queued",
    }.get(label, "unknown")


def update_queue_tracking(run: dict[str, Any], remote_status: str, observed_at: str) -> None:
    """Persist conservative queue timing; do not infer that a queued run has started."""
    normalized = normalized_remote_state(remote_status)
    run["latest_remote_status"] = remote_status
    run["runtime_state"] = normalized
    if normalized == "queued":
        queue = run.setdefault("queue", {})
        prior_queued = [item.get("at") for item in run.get("observations", [])
                        if item.get("operation") == "status"
                        and str(item.get("status", "")).rsplit(".", 1)[-1].upper() in {"QUEUED", "NEW_SCRIPT"}
                        and item.get("at")]
        candidates = prior_queued + [observed_at]
        if queue.get("first_observed_queued_at"):
            candidates.append(queue["first_observed_queued_at"])
        queue["first_observed_queued_at"] = min(candidates)
        queue.setdefault("first_observed_queued_basis", "first successful version-specific status observation; actual queue entry is unavailable")
        submission = run.get("submission") or {}
        accepted_at = submission.get("accepted_at") or submission.get("intent_recorded_at")
        runtime_limit = run.get("runtime_limit_seconds")
        experiment = run.get("experiment") or {}
        exp_settings = experiment.get("experiment", {}) if isinstance(experiment, dict) else {}
        timeout = exp_settings.get("queue_timeout_seconds") or run.get("queue_timeout_seconds") or runtime_limit
        queue["effective_timeout_seconds"] = timeout if isinstance(timeout, int) and timeout > 0 else None
        queue["retry_count"] = int(queue.get("retry_count", 0))
        queue.setdefault("cancellation_status", "not_requested")
        queue["last_observed_queued_at"] = observed_at
        if accepted_at and timeout:
            accepted = datetime.fromisoformat(accepted_at.replace("Z", "+00:00"))
            deadline = accepted + timedelta(seconds=int(timeout))
            observed = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
            queue.update({
                "timeout_deadline_at": deadline.isoformat(),
                "timeout_deadline_basis": "submission accepted timestamp; conservative because actual remote queue entry is not exposed",
                "elapsed_seconds_since_acceptance": max(0.0, (observed - accepted).total_seconds()),
                "timeout_reached": observed >= deadline,
            })
        queue["status"] = "queue_timeout_reached" if queue.get("timeout_reached") else "waiting"
        if queue.get("timeout_reached"):
            run["runtime_state"] = "queue_timeout_reached"
            run["state"] = "queue_timeout_reached"
            queue["recovery_status"] = "blocked_session_identity_unavailable"
            queue["cancellation_status"] = "unavailable_session_identity"
            queue["cancellation_attempt"] = "not_performed; no verified kernel_session_id is exposed by the installed official API"
            queue["cancellation_limitation"] = (
                "Installed Kaggle SDK cancellation requires kernel_session_id, but version-specific status returns only status and failure_message; "
                "the available save response exposes kernel_id, which is not documented as a session id."
            )
        else:
            run["state"] = "remote_queued"
    else:
        queue = run.get("queue")
        if normalized == "running" and queue:
            queue["execution_observed_running_at"] = queue.get("execution_observed_running_at", observed_at)
            queue["status"] = "running"
            queue["started_after_queue_timeout"] = bool(queue.get("timeout_reached"))
            queue["recovery_status"] = "not_needed_attempt_started"
            cancellation = run.get("cancellation") or {}
            if cancellation.get("intent", {}).get("status") == "persisted" and not cancellation.get("request_sent"):
                cancellation.update({"state": "not_cancelled_state_changed",
                                     "transition_observed_at": observed_at,
                                     "transition_remote_status": remote_status,
                                     "diagnostic": "The exact queued attempt entered RUNNING before any cancellation request was sent."})
                queue["cancellation_status"] = "not_sent_state_changed"
        elif normalized in {"completed", "failed", "cancellation_requested", "cancellation_acknowledged"} and queue:
            queue["status"] = normalized
            if normalized == "cancellation_requested":
                queue["cancellation_status"] = "requested"
                queue["cancellation_requested_at"] = queue.get("cancellation_requested_at", observed_at)
            if normalized == "cancellation_acknowledged":
                queue["cancellation_status"] = "acknowledged"
                queue["cancellation_confirmed_at"] = observed_at
        run["state"] = f"remote_{normalized}" if normalized != "unknown" else "remote_unknown_status"


def submission_response_at(submission: dict[str, Any]) -> str:
    """Approximate when the CLI response arrived from persisted intent and process duration."""
    intent = submission.get("intent_recorded_at")
    elapsed = (submission.get("result") or {}).get("elapsed_seconds")
    if intent and isinstance(elapsed, (int, float)):
        try:
            started = datetime.fromisoformat(intent.replace("Z", "+00:00"))
            return (started + timedelta(seconds=float(elapsed))).astimezone(timezone.utc).isoformat()
        except ValueError:
            pass
    return intent or now()


def _iso_from_quota_row(value: Any) -> str | None:
    """Normalize Kaggle CLI quota refresh timestamps without guessing units."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        # Kaggle's installed CLI serializes datetime values as ISO strings; numeric
        # epochs are deliberately not guessed because milliseconds vs seconds varies.
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def sanitize(value: str) -> str:
    for pattern in SECRET_PATTERNS:
        value = pattern.sub(r"\1[REDACTED]", value)
    return value


def classify_submission_error(result: dict[str, Any]) -> dict[str, Any] | None:
    """Match only Kaggle's observed CPU/GPU batch-session-limit response grammar."""
    message = (result.get("stdout", "") + "\n" + result.get("stderr", "")).strip()
    match = COMMIT_CAPACITY_RE.search(message)
    if match:
        return {
            "classification": "COMMIT_SLOT_EXHAUSTED",
            "capacity_scope": "cpu_batch",
            "compute": "cpu",
            "reported_session_limit": int(match.group("limit")),
            "message": match.group(0),
            "evidence_source": "sanitized official Kaggle CLI kernels push response",
            "http_status": "not exposed by Kaggle CLI output",
        }
    match = GPU_COMMIT_CAPACITY_RE.search(message)
    if match:
        return {
            "classification": "COMMIT_SLOT_EXHAUSTED",
            "capacity_scope": "gpu_batch",
            "compute": "gpu",
            "reported_session_limit": int(match.group("limit")),
            "message": match.group(0),
            "evidence_source": "sanitized official Kaggle CLI kernels push response",
            "http_status": "not exposed by Kaggle CLI output",
        }
    return None


def dotenv_auth() -> tuple[str | None, str | None]:
    """Read only the configured owner and token; never emit or persist either."""
    values = dotenv_values(dotenv_path=ENV_FILE, interpolate=False)
    token = values.get("KAGGLE_API_TOKEN") or os.environ.get("KAGGLE_API_TOKEN")
    owner = values.get("KAGGLE_OWNER") or os.environ.get("KAGGLE_OWNER")
    return (str(token).strip() if token else None, str(owner).strip() if owner else None)


def child_environment() -> tuple[dict[str, str], str | None]:
    env = os.environ.copy()
    token, _ = dotenv_auth()
    if token:
        # Kaggle CLI 2.2.5 checks its official access-token environment setting
        # before legacy kaggle.json credentials.
        env["KAGGLE_API_TOKEN"] = token
    return env, token


def run_cli(args: list[str], timeout: float) -> dict[str, Any]:
    """Run Kaggle without a shell and retain sanitized process evidence."""
    started = time.monotonic()
    env, token = child_environment()
    def scrub(value: str) -> str:
        value = sanitize(value)
        return value.replace(token, "[REDACTED]") if token else value
    try:
        result = subprocess.run(
            [str(kaggle_executable()), *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, check=False, env=env,
        )
        return {
            "exit_code": result.returncode,
            "stdout": scrub(result.stdout),
            "stderr": scrub(result.stderr),
            "timed_out": False,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        err = exc.stderr or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", errors="replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", errors="replace")
        return {
            "exit_code": None,
            "stdout": scrub(out),
            "stderr": scrub(err),
            "timed_out": True,
            "timeout_seconds": timeout,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
    except OSError as exc:
        return {
            "exit_code": None, "stdout": "", "stderr": scrub(str(exc)),
            "timed_out": False, "elapsed_seconds": round(time.monotonic() - started, 3),
        }


def kaggle_executable() -> Path | str:
    """Prefer the CLI installed alongside this interpreter."""
    installed = Path(sys.prefix) / "Scripts" / "kaggle.exe"
    return installed if installed.is_file() else (shutil.which("kaggle") or "kaggle")


def save(run: dict[str, Any]) -> None:
    RUNS.mkdir(parents=True, exist_ok=True)
    path = RUNS / f"{run['run_id']}.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(run, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temporary, path)


@contextmanager
def kernel_lock(kernel: str):
    """Serialize preparation and submission decisions for one remote target."""
    lock_dir = DATA / "target-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / (hashlib.sha256(kernel.casefold().encode("utf-8")).hexdigest() + ".lock")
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


def kernel_attempts(kernel: str) -> list[dict[str, Any]]:
    if not RUNS.exists():
        return []
    result = []
    for record_path in RUNS.glob("*.json"):
        try:
            run = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Cannot safely inspect local attempt record {record_path.name}: {exc}") from None
        if str(run.get("kernel", "")).casefold() == kernel.casefold():
            result.append(run)
    return result


def attempt_is_resolved(run: dict[str, Any]) -> bool:
    statuses = [item.get("status", "") for item in run.get("observations", []) if item.get("operation") == "status"]
    if any(normalized_remote_state(status) in {"completed", "failed", "cancellation_acknowledged", "cancelled"}
           for status in statuses):
        return True
    return run.get("state") in {
        "rejected_commit_limit", "held_no_submission_after_capacity_rejection", "superseded_duplicate_preparation"
    }


def assert_kernel_available(kernel: str, exclude_run_id: str | None = None,
                           experiment_id: str | None = None) -> None:
    attempts = kernel_attempts(kernel)
    if experiment_id:
        other_identities = {str(run.get("experiment_id")) for run in attempts
                            if run.get("experiment_id") and run.get("experiment_id") != experiment_id}
        if other_identities:
            raise ValueError(f"Kernel {kernel} is already associated with another experiment identity; choose a unique name")
    conflicts = [run for run in attempts
                 if run.get("run_id") != exclude_run_id and not attempt_is_resolved(run)]
    if conflicts:
        summary = ", ".join(f"{run.get('run_id')} ({run.get('state')})" for run in conflicts)
        raise ValueError(f"Kernel {kernel} has an unresolved local attempt; reconcile it before reuse: {summary}")


def verify_prepared_integrity(run: dict[str, Any]) -> None:
    copy_path = Path(run["execution_copy"])
    metadata_path = Path(run["workdir"]) / "kernel-metadata.json"
    if not copy_path.is_file() or digest(copy_path) != run.get("notebook_sha256"):
        raise ValueError("Prepared notebook copy changed or is missing; create a fresh attempt after reconciliation")
    source_path = Path(run["notebook"])
    if not source_path.is_file() or digest(source_path) != run.get("notebook_sha256"):
        raise ValueError("Source notebook changed after preparation; prepare a new traceable attempt")
    if run.get("experiment_config"):
        config_path = Path(run["experiment_config"])
        if not config_path.is_file() or digest_experiment_settings(config_path) != run.get("experiment_config_sha256"):
            raise ValueError("Experiment settings changed after preparation; prepare a new traceable attempt")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    if metadata.get("id", "").casefold() != run["kernel"].casefold():
        raise ValueError("Prepared Kaggle kernel metadata changed after preparation")
    expected_hash = run.get("kernel_metadata_sha256")
    if expected_hash and digest(metadata_path) != expected_hash:
        raise ValueError("Prepared Kaggle settings changed after preparation")


def output_observation_is_current(run: dict[str, Any], observation: dict[str, Any] | None) -> bool:
    if not observation or observation.get("result", {}).get("exit_code") != 0 or not run.get("outputs"):
        return False
    if upstream_error_response(observation.get("result", {})):
        return False
    root = Path(run["outputs"])
    manifest = {item.get("path"): item for item in observation.get("files", [])}
    if not manifest:
        return False
    expected = run.get("expected_outputs", [])
    if not expected or any(name not in manifest for name in expected):
        return False
    meaningful_file = False
    for relative, item in manifest.items():
        path = root / str(relative)
        if not path.is_file() or path.stat().st_size != item.get("size_bytes") or digest(path) != item.get("sha256"):
            return False
        if path.stat().st_size and path.suffix.lower() != ".log":
            meaningful_file = True
    return meaningful_file and all(manifest[name].get("size_bytes", 0) > 0 for name in expected)


def logs_have_content(run: dict[str, Any], output_observation: dict[str, Any] | None,
                      logs_observation: dict[str, Any] | None) -> bool:
    if logs_observation and logs_observation.get("result", {}).get("exit_code") == 0:
        result = logs_observation.get("result", {})
        if result.get("stdout", "").strip() and not upstream_error_response(result):
            return True
    if output_observation and output_observation.get("result", {}).get("exit_code") == 0:
        root = Path(run.get("outputs", ""))
        for item in output_observation.get("files", []):
            if str(item.get("path", "")).lower().endswith(".log") and item.get("size_bytes", 0) > 0:
                path = root / item["path"]
                if path.is_file() and path.stat().st_size == item["size_bytes"] and digest(path) == item.get("sha256"):
                    return True
    return False


def upstream_error_response(result: dict[str, Any]) -> bool:
    text = "\n".join(str(result.get(key, "")) for key in ("stdout", "stderr"))
    return bool(UPSTREAM_ERROR_LINE_RE.search(text))


def load(run_id: str) -> dict[str, Any]:
    path = RUNS / f"{run_id}.json"
    if not path.is_file():
        raise ValueError(f"Run not found: {run_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def kernel_slug(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+", value):
        raise ValueError("Kernel must be owner/slug")
    return value


def kaggle_url_path(url: str, section: str) -> list[str]:
    parsed = urlsplit(url.strip())
    if parsed.scheme != "https" or parsed.hostname not in {"www.kaggle.com", "kaggle.com"}:
        raise ValueError(f"Expected a full HTTPS Kaggle URL for {section}")
    parts = [part for part in parsed.path.split("/") if part]
    if not parts or parts[0] != section:
        raise ValueError(f"Expected a Kaggle /{section}/ URL")
    return parts[1:]


def dataset_reference(url: str) -> str:
    parts = kaggle_url_path(url, "datasets")
    if len(parts) != 2 or not all(re.fullmatch(r"[A-Za-z0-9_-]+", p) for p in parts):
        raise ValueError("Dataset URL must identify /datasets/<owner>/<slug>")
    return "/".join(parts)


def model_references(url: str) -> tuple[str, str, str, str]:
    parts = kaggle_url_path(url, "models")
    if len(parts) == 6 and parts[4] == "versions":
        parts = parts[:4] + parts[5:]
    if len(parts) != 5 or not all(parts):
        raise ValueError("Model URL must include owner, model, framework, variation, and version")
    if not re.fullmatch(r"\d+", parts[4]) or int(parts[4]) < 1:
        raise ValueError("Model URL version must be a positive integer")
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+", p) for p in parts[:4]):
        raise ValueError("Model URL contains an invalid owner, model, framework, or variation")
    instance = "/".join(parts[:4])
    return instance, f"{instance}/{int(parts[4])}", parts[3], parts[4]


def authenticated_owner() -> str:
    token, owner = dotenv_auth()
    if not token or not owner:
        raise ValueError(".env must define non-empty KAGGLE_OWNER and KAGGLE_API_TOKEN")
    result = run_cli(["config", "view"], 45)
    if result["exit_code"] != 0 or result["timed_out"]:
        detail = (result["stdout"] + " " + result["stderr"]).strip()[:500]
        raise ValueError(f"Kaggle token authentication failed (exit={result['exit_code']}): {detail}")
    resolved = USERNAME_RE.search(result["stdout"])
    auth_method = AUTH_METHOD_RE.search(result["stdout"])
    if not resolved or not auth_method or resolved.group(1).casefold() != owner.casefold():
        raise ValueError("Kaggle API token did not resolve to the configured KAGGLE_OWNER")
    if auth_method.group(1) != "ACCESS_TOKEN":
        raise ValueError("Kaggle CLI did not select ACCESS_TOKEN authentication")
    return owner


def require_resource_access(label: str, url: str, command: list[str], timeout: float = 90) -> dict[str, Any]:
    result = run_cli(command, timeout)
    if result["exit_code"] != 0 or result["timed_out"]:
        detail = (result["stdout"] + " " + result["stderr"]).strip()[:500]
        raise ValueError(f"Cannot access configured {label} URL {url!r}: {detail}")
    return {"url": url, "command_result": result}


def read_experiment(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    path = path.expanduser().resolve()
    try:
        config = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"Cannot read experiment TOML: {exc}") from None
    exp = config.get("experiment")
    if not isinstance(exp, dict):
        raise ValueError("Experiment TOML needs an [experiment] table")
    name = exp.get("name")
    notebook_value = exp.get("notebook")
    compute = exp.get("compute", "cpu")
    internet = exp.get("internet", False)
    visibility = exp.get("visibility", "private")
    timeout = exp.get("runtime_limit_seconds")
    queue_timeout = exp.get("queue_timeout_seconds")
    queue_retry_limit = exp.get("queue_retry_limit", 3)
    gpu_budget = exp.get("gpu_budget_device_hours")
    task_budget_id = exp.get("gpu_budget_task_id")
    expected = exp.get("expected_outputs", [])
    if not isinstance(name, str) or len(name.strip()) < 5:
        raise ValueError("Experiment name must contain at least five characters")
    if not isinstance(notebook_value, str) or not notebook_value:
        raise ValueError("Experiment notebook must be a path")
    if compute not in {"cpu", "gpu"}:
        raise ValueError("Experiment compute must be cpu or gpu")
    if not isinstance(internet, bool):
        raise ValueError("Experiment internet must be true or false")
    if visibility not in {"private", "public"}:
        raise ValueError("Experiment visibility must be private or public")
    if timeout is not None and (not isinstance(timeout, int) or timeout < 1):
        raise ValueError("runtime_limit_seconds must be a positive integer")
    if queue_timeout is not None and (not isinstance(queue_timeout, int) or isinstance(queue_timeout, bool) or queue_timeout < 1):
        raise ValueError("queue_timeout_seconds must be a positive integer")
    if not isinstance(queue_retry_limit, int) or isinstance(queue_retry_limit, bool) or queue_retry_limit < 0:
        raise ValueError("queue_retry_limit must be a non-negative integer")
    if compute == "gpu":
        if not isinstance(exp.get("gpu_type"), str) or not exp["gpu_type"]:
            raise ValueError("GPU experiments must name gpu_type explicitly")
        if not isinstance(exp.get("gpu_device_count"), int) or exp["gpu_device_count"] < 1:
            raise ValueError("GPU experiments must set a positive gpu_device_count for quota budgeting")
        if timeout is None:
            raise ValueError("GPU experiments must set runtime_limit_seconds to enforce the approved budget")
    if gpu_budget is not None and (isinstance(gpu_budget, bool) or not isinstance(gpu_budget, (int, float))
                                   or not math.isfinite(float(gpu_budget)) or float(gpu_budget) <= 0):
        raise ValueError("gpu_budget_device_hours must be a positive finite number")
    if task_budget_id is not None and (not isinstance(task_budget_id, str)
                                       or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,79}", task_budget_id)):
        raise ValueError("gpu_budget_task_id must be 2-80 letters, digits, dots, underscores, or hyphens")
    if compute == "cpu" and (gpu_budget is not None or task_budget_id is not None):
        raise ValueError("GPU budget settings are only valid for GPU experiments")
    if not isinstance(expected, list) or any(not isinstance(x, str) or not x for x in expected):
        raise ValueError("expected_outputs must be an array of non-empty file names")
    notebook = (path.parent / notebook_value).resolve()
    config["experiment"]["notebook"] = str(notebook)
    config["experiment"]["name"] = name.strip()
    config["experiment"]["visibility"] = visibility
    if not notebook.is_file() or notebook.suffix.lower() != ".ipynb":
        raise ValueError(f"Configured notebook is missing or not .ipynb: {notebook}")
    data_urls = [item.get("url") for item in config.get("datasets", [])]
    model_urls = [item.get("url") for item in config.get("models", [])]
    if any(not isinstance(url, str) for url in data_urls + model_urls):
        raise ValueError("Every [[datasets]] and [[models]] entry needs a url string")
    return path, config


def prepare_experiment(args: argparse.Namespace) -> dict[str, Any]:
    _, config = read_experiment(Path(args.config))
    owner = authenticated_owner()
    slug = re.sub(r"[^a-z0-9-]+", "-", config["experiment"]["name"].lower()).strip("-")[:50]
    if not slug:
        raise ValueError("Experiment name cannot be converted to a Kaggle kernel slug")
    kernel = kernel_slug(f"{owner}/{slug}")
    with kernel_lock(kernel):
        assert_kernel_available(kernel, experiment_id=experiment_identity(Path(args.config).expanduser().resolve()))
        return _prepare_experiment_locked(args, kernel)


def _prepare_experiment_locked(args: argparse.Namespace, locked_kernel: str) -> dict[str, Any]:
    config_path, config = read_experiment(Path(args.config))
    original_settings_hash = digest_experiment_settings(config_path)
    exp = config["experiment"]
    owner = authenticated_owner()
    current_slug = re.sub(r"[^a-z0-9-]+", "-", exp["name"].lower()).strip("-")[:50]
    if kernel_slug(f"{owner}/{current_slug}").casefold() != locked_kernel.casefold():
        raise ValueError("Experiment name changed during preparation; retry after reviewing the target kernel")
    dataset_refs: list[str] = []
    model_refs: list[str] = []
    validation: list[dict[str, Any]] = []
    for item in config.get("datasets", []):
        url = item["url"]
        ref = dataset_reference(url)
        proof = require_resource_access("dataset", url, ["datasets", "files", ref, "--format", "json"])
        dataset_refs.append(ref)
        validation.append({"kind": "dataset", "reference": ref, **proof})
    for item in config.get("models", []):
        url = item["url"]
        instance, version_ref, variation, version = model_references(url)
        proof = require_resource_access(
            "model variation version", url,
            ["models", "instances", "versions", "files", version_ref, "--format", "json"],
        )
        model_refs.append(version_ref)
        validation.append({"kind": "model", "reference": version_ref, "variation": variation, "version": version, **proof})
    notebook = Path(exp["notebook"])
    json.loads(notebook.read_text(encoding="utf-8"))
    previous_attempts = experiment_attempts(config_path)
    previous_attempts.sort(key=lambda item: item.get("created_at", ""))
    previous_attempt = previous_attempts[-1] if previous_attempts else None
    prior_queue_retries = max(
        (int((attempt.get("queue") or {}).get("retry_count", 0)) for attempt in previous_attempts),
        default=0,
    )
    prior_is_queue_recovery = bool(previous_attempt and (
        (previous_attempt.get("queue") or {}).get("timeout_reached")
        or (previous_attempt.get("queue") or {}).get("cancellation_status") == "acknowledged"
    ) and not any(item.get("status") == "KernelWorkerStatus.RUNNING" for item in previous_attempt.get("observations", [])))
    queue_retry_count = prior_queue_retries + (1 if prior_is_queue_recovery else 0)
    retry_limit = int(exp.get("queue_retry_limit", 3))
    if prior_is_queue_recovery and prior_queue_retries >= retry_limit:
        raise ValueError(f"Queue retry limit exhausted ({retry_limit}); Codex must inspect evidence before changing authorization")
    run_id = str(uuid.uuid4())
    workdir = WORK / run_id
    workdir.mkdir(parents=True, exist_ok=False)
    copy_path = workdir / "notebook.ipynb"
    shutil.copy2(notebook, copy_path)
    notebook_digest = digest(notebook)
    if digest(copy_path) != notebook_digest:
        raise ValueError("Source notebook changed while it was being prepared")
    slug = re.sub(r"[^a-z0-9-]+", "-", exp["name"].lower()).strip("-")[:50]
    if not slug:
        raise ValueError("Experiment name cannot be converted to a Kaggle kernel slug")
    kernel = kernel_slug(f"{owner}/{slug}")
    metadata: dict[str, Any] = {
        "id": kernel, "title": exp["name"], "code_file": copy_path.name,
        "language": "python", "kernel_type": "notebook", "is_private": True,
        "enable_gpu": exp.get("compute", "cpu") == "gpu",
        "enable_internet": exp.get("internet", False),
        "dataset_sources": dataset_refs, "competition_sources": [],
        "kernel_sources": [], "model_sources": model_refs,
    }
    if exp.get("compute", "cpu") == "gpu":
        metadata["machine_shape"] = exp.get("gpu_type", "NvidiaTeslaT4")
    visibility = exp.get("visibility", "private")
    metadata["is_private"] = visibility == "private"
    (workdir / "kernel-metadata.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    run = {
        "schema_version": 2, "run_id": run_id, "created_at": now(), "updated_at": now(),
        "state": "prepared", "experiment_name": exp["name"], "experiment_config": str(config_path),
        "experiment_id": experiment_identity(config_path),
        "experiment_config_sha256": digest_experiment_settings(config_path), "experiment": config,
        "kernel": kernel, "version": None, "owner": owner,
        "notebook": str(notebook), "notebook_sha256": notebook_digest,
        "execution_copy": str(copy_path), "workdir": str(workdir),
        "execution_copy_sha256": digest(copy_path),
        "kernel_metadata_sha256": digest(workdir / "kernel-metadata.json"),
        "compute": exp.get("compute", "cpu"), "internet": exp.get("internet", False),
        "gpu_device_count": exp.get("gpu_device_count", 0),
        "runtime_limit_seconds": exp.get("runtime_limit_seconds"),
        "queue_timeout_seconds": exp.get("queue_timeout_seconds"),
        "visibility": {"requested": visibility, "confirmed": "unknown"},
        "gpu_budget_authorization": {
            "experiment_device_hours": exp.get("gpu_budget_device_hours"),
            "task_id": exp.get("gpu_budget_task_id"),
            "unit": "GPU device-hours",
            "settings_sha256": digest_experiment_settings(config_path),
            "captured_at": now(),
        } if exp.get("compute", "cpu") == "gpu" else None,
        "gpu_budget_maximum_device_hours": (
            float(exp["runtime_limit_seconds"]) * int(exp["gpu_device_count"]) / 3600.0
            if exp.get("compute") == "gpu" else 0.0
        ),
        "expected_outputs": exp.get("expected_outputs", []),
        "attachments": {"datasets": dataset_refs, "models": model_refs},
        "resource_validation": validation, "submission": None, "observations": [], "outputs": None,
        "queue": {"status": "not_queued", "retry_count": queue_retry_count,
                  "retry_limit": retry_limit, "cancellation_status": "not_requested"},
        "queue_retry_limit": retry_limit,
        "attempt_number": len(previous_attempts) + 1,
        "previous_attempt_run_id": previous_attempt.get("run_id") if previous_attempt else None,
    }
    recovery_note = getattr(args, "recovery_note", None)
    run["recovery_note"] = sanitize(recovery_note) if recovery_note else None
    if recovery_note:
        run["correction"] = {
            "description": sanitize(recovery_note),
            "recorded_at": now(),
            "previous_attempt_run_id": run.get("previous_attempt_run_id"),
            "previous_notebook_sha256": previous_attempt.get("notebook_sha256") if previous_attempt else None,
            "notebook_sha256": notebook_digest,
        }
    if digest_experiment_settings(config_path) != original_settings_hash:
        raise ValueError("Experiment settings changed while the attempt was being prepared")
    objective_binding = getattr(args, "objective_binding", None)
    if objective_binding is not None:
        if (run["experiment_id"] != objective_binding["experiment_id"]
                or run["experiment_config_sha256"] != objective_binding["settings"]
                or run["notebook_sha256"] != objective_binding["notebook"]):
            raise ValueError("Objective preparation inputs changed")
        run["objective_binding"] = objective_binding
    save(run)
    return run


def digest_experiment_settings(path: Path) -> str:
    """Hash user-defined TOML bytes while excluding the generated [runtime] table."""
    content = RUNTIME_TABLE_RE.split(path.read_bytes(), maxsplit=1)[0]
    return hashlib.sha256(content).hexdigest()


def experiment_identity(path: Path) -> str:
    """Use the stable condition name, adopting legacy path identities when present."""
    resolved = path.expanduser().resolve()
    document = tomllib.loads(resolved.read_text(encoding="utf-8"))
    name = str(document.get("experiment", {}).get("name", "")).strip().casefold()
    config_path = str(resolved).casefold()
    legacy_ids: set[str] = set()
    if RUNS.exists():
        for record_path in RUNS.glob("*.json"):
            try:
                run = json.loads(record_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raise ValueError(f"Cannot safely establish experiment identity from {record_path.name}") from None
            same_name = str(run.get("experiment_name", "")).strip().casefold() == name
            same_path = str(run.get("experiment_config", "")).casefold() == config_path
            if (same_name or same_path) and run.get("experiment_id"):
                legacy_ids.add(str(run["experiment_id"]))
    if len(legacy_ids) > 1:
        raise ValueError("Multiple historical identities match this experiment; reconcile records before continuing")
    if legacy_ids:
        return next(iter(legacy_ids))
    return hashlib.sha256(("experiment-name:" + name).encode("utf-8")).hexdigest()[:24]


def experiment_attempts(path: Path) -> list[dict[str, Any]]:
    if not RUNS.exists():
        return []
    target = str(path.resolve()).casefold()
    document = tomllib.loads(path.read_text(encoding="utf-8"))
    name = str(document.get("experiment", {}).get("name", "")).strip().casefold()
    result = []
    for record_path in sorted(RUNS.glob("*.json")):
        run = json.loads(record_path.read_text(encoding="utf-8"))
        if (str(run.get("experiment_config", "")).casefold() == target
                or str(run.get("experiment_name", "")).strip().casefold() == name):
            result.append(run)
    return result


def experiment_gpu_budget_projection(path: Path, attempts: list[dict[str, Any]]) -> dict[str, Any]:
    from .account_state import gpu_budget_totals, read_state
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    exp = raw.get("experiment", {})
    if exp.get("compute", "cpu") != "gpu":
        return {"status": "not_applicable", "unit": "GPU device-hours"}
    identity = experiment_identity(path)
    experiment_cap = exp.get("gpu_budget_device_hours")
    task_id = exp.get("gpu_budget_task_id")
    totals = gpu_budget_totals(RUNS, experiment_id=identity)
    settled = totals["settled_device_hours"]
    reserved = totals["reserved_device_hours"]
    settings_hash = digest_experiment_settings(path)
    history = []
    for attempt in sorted(attempts, key=lambda item: item.get("created_at", "")):
        authorization = attempt.get("gpu_budget_authorization") or {}
        history.append({"run_id": attempt.get("run_id"),
                        "authorized_experiment_device_hours": authorization.get("experiment_device_hours", "not_configured"),
                        "task_id": authorization.get("task_id") or "not_configured",
                        "settings_sha256": authorization.get("settings_sha256") or "unknown",
                        "captured_at": authorization.get("captured_at") or "unknown"})
    authorized_exp_remaining = (max(0.0, float(experiment_cap) - settled)
                                if experiment_cap is not None else None)
    exp_launchable = (max(0.0, float(experiment_cap) - settled - reserved)
                      if experiment_cap is not None else None)
    state = read_state(DATA / "account-state.json") or {}
    task = (state.get("gpu_task_budgets") or {}).get(task_id, {}) if task_id else {}
    task_cap = task.get("authorized_device_hours")
    task_totals = gpu_budget_totals(RUNS, task_id=task_id) if task_id else None
    task_remaining = (max(0.0, float(task_cap) - task_totals["settled_device_hours"])
                      if task_cap is not None and task_totals else None)
    task_unreserved = (max(0.0, float(task_cap) - task_totals["committed_device_hours"])
                       if task_cap is not None and task_totals else None)
    remaining_launchable = [x for x in (exp_launchable, task_unreserved) if x is not None]
    return {
        "status": "authorized" if experiment_cap is not None or (task_id and task_cap is not None) else "missing_authorization",
        "unit": "GPU device-hours",
        "experiment_id": identity,
        "settings_sha256": settings_hash,
        "experiment_authorized_device_hours": experiment_cap if experiment_cap is not None else "not_configured",
        "experiment_settled_device_hours": settled,
        "experiment_reserved_device_hours": reserved,
        "experiment_remaining_authorized_device_hours": authorized_exp_remaining if authorized_exp_remaining is not None else "not_applicable",
        "experiment_remaining_unreserved_device_hours": exp_launchable if exp_launchable is not None else "not_applicable",
        "task_id": task_id or "not_configured",
        "task_authorized_device_hours": task_cap if task_cap is not None else "not_authorized",
        "task_settled_device_hours": task_totals["settled_device_hours"] if task_totals else "not_applicable",
        "task_reserved_device_hours": task_totals["reserved_device_hours"] if task_totals else "not_applicable",
        "task_remaining_authorized_device_hours": task_remaining if task_remaining is not None else "not_applicable",
        "task_remaining_unreserved_device_hours": task_unreserved if task_unreserved is not None else "not_applicable",
        "remaining_launchable_device_hours": min(remaining_launchable) if remaining_launchable else "unknown",
        "accounting_method": "maximum configured remote runtime × accelerator device count / 3600; cumulative across attempts",
        "consumption_confidence": "conservative exposure estimate, not exact per-notebook Kaggle quota-hours",
        "authorization_history_json": json.dumps(history, ensure_ascii=False),
        "last_accounting_observation_at": state.get("gpu_budget_accounting", {}).get("observed_at") or "unknown",
    }


def write_experiment_runtime(path: Path, attempts: list[dict[str, Any]]) -> dict[str, Any]:
    """Project run evidence into the experiment entry point; run JSON remains detailed evidence."""
    latest = max(attempts, key=lambda item: item.get("created_at", "")) if attempts else None
    obs = latest.get("observations", []) if latest else []
    status_obs = next((item for item in reversed(obs) if item.get("operation") == "status"), None)
    output_obs = next((item for item in reversed(obs) if item.get("operation") == "output"), None)
    artifacts_archived = (latest or {}).get("artifact_availability", {}).get("status") == "removed"
    execution_duration = latest.get("execution_duration_seconds", "unknown") if latest else "unknown"
    latest_submission = (latest.get("submission") or {}) if latest else {}
    submission_outcome = latest_submission.get("outcome") or (
        "accepted" if latest and latest.get("version") is not None else "not_submitted"
    )
    if latest and output_obs and latest.get("outputs") and not artifacts_archived:
        for file in output_obs.get("files", []):
            if not str(file.get("path", "")).lower().endswith(".json"):
                continue
            try:
                artifact = json.loads((Path(latest["outputs"]) / file["path"]).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if (artifact.get("run_id") == latest.get("run_id")
                    and artifact.get("status") == "complete"
                    and (not artifact.get("kernel") or artifact.get("kernel").casefold() == latest.get("kernel", "").casefold())
                    and (artifact.get("version") is None or artifact.get("version") == latest.get("version"))):
                execution_duration = artifact.get("work_seconds_observed", execution_duration)
                break
    runtime = {
        "source_of_truth": "Per-run JSON records in .kaggle-agent/runs; this table is a generated summary.",
        "attempt_run_ids": [r.get("run_id", "") for r in attempts],
        "current_status": latest.get("state", "not_prepared") if latest else "not_prepared",
        "submission_outcome": submission_outcome,
        "submission_error_classification": (latest.get("submission") or {}).get("classification", "none") if latest else "none",
        "submission_error_message": ((latest.get("submission") or {}).get("error_details") or {}).get("message", "") if latest else "",
        "run_id": latest.get("run_id") if latest else "unknown",
        "kernel": latest.get("kernel") if latest else "unknown",
        "visibility_requested": (latest.get("visibility") or {}).get("requested", "unknown") if latest else "unknown",
        "visibility_confirmed": (latest.get("visibility") or {}).get("confirmed", "unknown") if latest else "unknown",
        "confirmed_version": latest.get("version") if latest and latest.get("version") is not None else "unknown",
        "submission_timestamp": (latest.get("submission") or {}).get("accepted_at", (latest.get("submission") or {}).get("intent_recorded_at", "unknown")) if latest else "unknown",
        "latest_remote_status": status_obs.get("status", "unknown") if status_obs else "unknown",
        "last_status_refresh_timestamp": status_obs.get("at", "unknown") if status_obs else "unknown",
        "execution_duration_seconds": execution_duration,
        "gpu_quota_upper_bound_hours": latest.get("gpu_quota_upper_bound_hours", "not_applicable") if latest else "not_applicable",
        "errors_and_recovery": latest.get("errors", []) + latest.get("recovery", []) if latest else [],
        "execution_log_paths": [str(Path(latest["outputs"]) / f"{latest['kernel'].split('/')[-1]}.log")] if latest and latest.get("outputs") and not artifacts_archived else [],
        "downloaded_output_paths": [str(Path(latest["outputs"]) / f["path"]) for f in output_obs.get("files", [])] if output_obs and latest.get("outputs") and not artifacts_archived else [],
        "output_verification_status": ("verified_archived" if artifacts_archived and output_obs and output_obs.get("expected_outputs", {}).get("verified") else ("verified" if output_obs and output_obs.get("expected_outputs", {}).get("verified") else ("unverified" if latest else "not_applicable"))),
        "resume_guidance": (f"Submission was explicitly rejected for commit capacity. Preserve the attempt; Codex can decide when to prepare a new attempt." if latest and latest.get("state") == "rejected_commit_limit" else (f"Inspect .kaggle-agent/runs/{latest['run_id']}.json; use status/logs/output with this run ID as needed." if latest else "Prepare this experiment first.")),
        "attempt_summaries": [f"{r['run_id']} | {r.get('state')} | {r.get('kernel')} | version={r.get('version') if r.get('version') is not None else 'unknown'}" for r in attempts],
    }
    establishment_evidence = []
    for attempt in attempts:
        first_running = next((item for item in attempt.get("observations", [])
                              if item.get("operation") == "status" and item.get("status") == "KernelWorkerStatus.RUNNING"
                              and attempt.get("version") is not None and attempt.get("kernel")), None)
        artifact_start = None
        output_observation = next((item for item in reversed(attempt.get("observations", []))
                                   if item.get("operation") == "output" and item.get("expected_outputs", {}).get("verified")), None)
        if output_observation and attempt.get("outputs"):
            for file in output_observation.get("files", []):
                if not str(file.get("path", "")).lower().endswith(".json"):
                    continue
                try:
                    artifact = json.loads((Path(attempt["outputs"]) / file["path"]).read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if (artifact.get("run_id") == attempt.get("run_id") and artifact.get("execution_start_at")
                        and (not artifact.get("kernel") or artifact.get("kernel").casefold() == attempt.get("kernel", "").casefold())
                        and (artifact.get("version") is None or artifact.get("version") == attempt.get("version"))):
                    artifact_start = artifact["execution_start_at"]
                    break
        if first_running or artifact_start:
            establishment_evidence.append({
                "run_id": attempt.get("run_id"),
                "kernel": attempt.get("kernel"),
                "version": attempt.get("version"),
                "evidence_type": "version_specific_RUNNING_status" if first_running else "downloaded_execution_artifact",
                "observed_at": first_running.get("at") if first_running else artifact_start,
                "remote_status": first_running.get("status") if first_running else "execution_artifact_confirms_start",
            })
    latest_validation = (latest or {}).get("validation") or {}
    latest_output = next((item for item in reversed(obs) if item.get("operation") == "output"), None)
    latest_logs = next((item for item in reversed(obs) if item.get("operation") == "logs"), None)
    log_downloaded = logs_have_content(latest, latest_output, latest_logs) if latest else False
    latest_status_observation = next((item for item in reversed(latest.get("observations", []))
                                      if item.get("operation") == "status"), None) if latest else None
    completed_status = bool(latest_status_observation
                            and latest_status_observation.get("status") == "KernelWorkerStatus.COMPLETE")
    no_unresolved_kernel_attempts = bool(latest) and all(
        attempt.get("run_id") == latest.get("run_id") or attempt_is_resolved(attempt)
        for attempt in kernel_attempts(latest.get("kernel", ""))
    )
    phase2_complete = bool(
        latest and completed_status and log_downloaded
        and output_observation_is_current(latest, latest_output)
        and no_unresolved_kernel_attempts
        and (latest.get("submission") or {}).get("outcome") != "uncertain"
        and not latest.get("errors")
        and latest_validation.get("outcome") == "success"
        and latest_validation.get("logs_inspected")
        and latest_validation.get("outputs_inspected")
        and latest_validation.get("environment_verified")
        and latest_validation.get("resources_accessible") in {True, "not_applicable"}
        and not latest_validation.get("unresolved_errors")
    )
    latest_queue = latest.get("queue", {}) if latest else {}
    runtime.update({
        "phase1_status": "complete" if establishment_evidence else "not_established",
        "phase1_execution_established": bool(establishment_evidence),
        "phase1_evidence_json": json.dumps(establishment_evidence, ensure_ascii=False),
        "phase2_status": "complete" if phase2_complete else "incomplete",
        "phase2_successful_final_attempt": phase2_complete,
        "phase2_logs_downloaded": log_downloaded,
        "phase2_logs_inspected": bool(latest_validation.get("logs_inspected")),
        "phase2_outputs_downloaded_and_verified": output_observation_is_current(latest, latest_output) if latest else False,
        "phase2_outputs_inspected": bool(latest_validation.get("outputs_inspected")),
        "phase2_environment_verified": bool(latest_validation.get("environment_verified")),
        "phase2_resources_accessible": latest_validation.get("resources_accessible", "unknown"),
        "phase2_unresolved_errors_json": json.dumps(latest_validation.get("unresolved_errors", []), ensure_ascii=False),
        "phase2_validation_json": json.dumps(latest_validation, ensure_ascii=False),
        "queue_state": latest_queue.get("status", "not_queued"),
        "queue_first_observed_at": latest_queue.get("first_observed_queued_at", "unknown"),
        "queue_first_observed_basis": latest_queue.get("first_observed_queued_basis", "not_applicable"),
        "queue_elapsed_seconds": latest_queue.get("elapsed_seconds_since_acceptance", "unknown"),
        "queue_timeout_seconds": latest_queue.get("effective_timeout_seconds", "unknown"),
        "queue_timeout_deadline": latest_queue.get("timeout_deadline_at", "unknown"),
        "queue_timeout_reached": bool(latest_queue.get("timeout_reached")),
        "cancellation_status": latest_queue.get("cancellation_status", "not_requested"),
        "queue_recovery_status": latest_queue.get("recovery_status", "not_applicable"),
    })
    runtime["attempt_count"] = len(attempts)
    runtime["failed_attempt_count"] = sum(
        1 for attempt in attempts
        if attempt.get("runtime_state") == "failed" or attempt.get("state") in {"remote_failed", "remote_error"}
    )
    runtime["queue_retry_count"] = max(
        (int((attempt.get("queue") or {}).get("retry_count", 0)) for attempt in attempts), default=0
    )
    runtime["execution_recovery_count"] = sum(1 for attempt in attempts if attempt.get("previous_attempt_run_id"))
    runtime["source_code_correction_history_json"] = json.dumps([
        {"run_id": attempt.get("run_id"), **attempt["correction"]}
        for attempt in attempts if attempt.get("correction")
    ], ensure_ascii=False)
    blockers = list((latest or {}).get("blockers", []))
    if latest_queue.get("timeout_reached") and latest_queue.get("recovery_status", "").startswith("blocked"):
        blockers.append("queue timeout reached; safe cancellation cannot be verified because no kernel session id is exposed")
    runtime["current_blockers_json"] = json.dumps(blockers, ensure_ascii=False)
    runtime["gpu_budget"] = experiment_gpu_budget_projection(path, attempts)
    raw = RUNTIME_TABLE_RE.split(path.read_bytes(), maxsplit=1)[0]
    newline = b"\r\n" if b"\r\n" in raw else b"\n"
    lines = [b"[runtime]"]
    lines.extend(
        f"{key} = {json.dumps(value, ensure_ascii=False)}".encode("utf-8")
        for key, value in runtime.items() if not isinstance(value, dict)
    )
    for table, values in runtime.items():
        if isinstance(values, dict):
            lines.append(f"[runtime.{table}]".encode("utf-8"))
            lines.extend(f"{key} = {json.dumps(value, ensure_ascii=False)}".encode("utf-8")
                         for key, value in values.items())
    block = newline + newline.join(lines) + newline
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(raw + block)
    os.replace(temporary, path)
    return runtime


def experiment_inspect(args: argparse.Namespace) -> dict[str, Any]:
    path, config = read_experiment(Path(args.config))
    attempts = experiment_attempts(path)
    refresh_result = {"status": "not_requested", "exit_code": 0}
    if args.refresh and attempts:
        latest = max(attempts, key=lambda item: item.get("created_at", ""))
        if latest.get("version") is not None:
            refreshed = observe(argparse.Namespace(run_id=latest["run_id"], timeout=args.timeout), "status")
            status_observation = refreshed["observations"][-1]
            process = status_observation.get("result", {})
            if process.get("exit_code") != 0 or process.get("timed_out"):
                refresh_result = {"status": "failed", "exit_code": 1, "observation": status_observation}
            elif not status_observation.get("status"):
                refresh_result = {"status": "uncertain", "exit_code": 2, "observation": status_observation}
            else:
                refresh_result = {"status": "verified", "exit_code": 0, "observation": status_observation}
            attempts = experiment_attempts(path)
        else:
            refresh_result = {"status": "uncertain", "exit_code": 2, "reason": "latest attempt has no confirmed Kaggle version"}
    elif args.refresh:
        refresh_result = {"status": "not_prepared", "exit_code": 2}
    runtime = write_experiment_runtime(path, attempts)
    return {"config": config, "runtime": runtime, "settings_sha256": digest_experiment_settings(path), "refresh": refresh_result}


def experiment_command(args: argparse.Namespace) -> int:
    result = experiment_inspect(args)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return result["refresh"]["exit_code"]


def progress_command(args: argparse.Namespace) -> int:
    experiments = []
    for value in args.configs:
        path, config = read_experiment(Path(value))
        if args.refresh:
            inspected = experiment_inspect(argparse.Namespace(config=str(path), timeout=args.timeout, refresh=True))
            runtime = inspected["runtime"]
        else:
            runtime = write_experiment_runtime(path, experiment_attempts(path))
        experiments.append({
            "name": config["experiment"]["name"],
            "config": str(path),
            "current_status": runtime["current_status"],
            "attempt_count": runtime["attempt_count"],
            "failed_attempt_count": runtime["failed_attempt_count"],
            "phase1_status": runtime["phase1_status"],
            "phase2_status": runtime["phase2_status"],
            "queue_state": runtime["queue_state"],
            "current_blockers": json.loads(runtime["current_blockers_json"]),
            "gpu_budget": runtime["gpu_budget"],
        })
    phase1_complete = bool(experiments) and all(item["phase1_status"] == "complete" for item in experiments)
    phase2_complete = bool(experiments) and all(item["phase2_status"] == "complete" for item in experiments)
    result = {
        "status": "complete" if phase2_complete else ("execution_established" if phase1_complete else "incomplete"),
        "phase1_complete": phase1_complete,
        "phase2_complete": phase2_complete,
        "experiment_count": len(experiments),
        "experiments": experiments,
        "inventory_scope": "only the explicitly supplied experiment configurations",
        "refreshed_remotely": bool(args.refresh),
    }
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if phase2_complete else 2


def budget_command(args: argparse.Namespace) -> int:
    from .account_state import gpu_submission_budget_decision
    run = load(args.run_id)
    if run.get("compute") != "gpu":
        result = {"allowed": True, "status": "not_applicable", "reason": "CPU execution does not consume a GPU budget"}
    else:
        result = gpu_submission_budget_decision(run, DATA / "account-state.json", RUNS)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result.get("allowed") else 2


def account_command(args: argparse.Namespace) -> int:
    from .account_state import STATE_PATH, read_state, refresh_account_state, timestamp_freshness, freshness
    path = Path(args.path).resolve() if args.path else STATE_PATH
    if args.account_action == "refresh":
        result = refresh_account_state(path)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return result["exit_code"]
    if args.account_action == "task-budget":
        from .account_state import refresh_gpu_budget_accounting, set_gpu_task_budget
        task_path = getattr(args, "task_path", None) or args.path
        task_path = Path(task_path).resolve() if task_path else STATE_PATH
        if args.task_budget_action == "set":
            try:
                budget = set_gpu_task_budget(args.task_id, args.cap_device_hours, task_path)
                accounting = refresh_gpu_budget_accounting(task_path, RUNS)
            except ValueError as exc:
                print(json.dumps({"status": "unavailable", "error": sanitize(str(exc))}, indent=2))
                return 2
            print(json.dumps({"status": "authorized", "task_budget": budget, "accounting": accounting}, indent=2, ensure_ascii=False))
            return 0
        task_state = read_state(task_path)
        if task_state is None:
            print(json.dumps({"status": "unavailable", "state_file": str(task_path)}, indent=2))
            return 2
        budgets = task_state.get("gpu_task_budgets", {})
        if args.task_id:
            budgets = {args.task_id: budgets[args.task_id]} if args.task_id in budgets else {}
        print(json.dumps({"status": "observed" if budgets else "unavailable", "gpu_task_budgets": budgets,
                          "accounting": task_state.get("gpu_budget_accounting", {})}, indent=2, ensure_ascii=False))
        return 0 if budgets else 2
    state = read_state(path)
    if state is None:
        print(json.dumps({"status": "unavailable", "state_file": str(path)}, indent=2))
        return 2
    if args.account_action == "quota":
        quota = state.get("quota", {})
        state = {"status": quota.get("gpu", {}).get("status", "unavailable"), "quota": quota,
                 "historical_gpu_test_budget": state.get("historical_gpu_test_budget"),
                 "gpu_budget_accounting": state.get("gpu_budget_accounting", {}),
                 "freshness": timestamp_freshness(quota.get("last_successful_quota_refresh_at"))}
    elif args.account_action == "sessions":
        sessions = state.get("sessions", {})
        state = {"status": sessions.get("status", "unavailable"), "sessions": sessions,
                 "freshness": timestamp_freshness(sessions.get("observed_at"))}
    elif args.account_action == "commits":
        slots = state.get("commit_slots", {})
        state = {"status": "observed" if slots else "unavailable", "commit_slots": slots,
                 "freshness": timestamp_freshness(slots.get("observation_timestamp")),
                 "availability_freshness": timestamp_freshness((slots.get("last_observed_commit_availability") or {}).get("observed_at")),
                 "capacity_freshness": {scope: timestamp_freshness(item.get("observed_at"))
                                        for scope, item in slots.get("capacity_by_scope", {}).items()}}
    else:
        state["status"] = state.get("overall_status", "unavailable")
        state["freshness"] = {
            "account": freshness(state),
            "quota": timestamp_freshness(state.get("quota", {}).get("last_successful_quota_refresh_at")),
            "sessions": timestamp_freshness(state.get("sessions", {}).get("observed_at")),
        }
    print(json.dumps(state, indent=2, ensure_ascii=False))
    freshness_value = state.get("freshness", {})
    if "status" in freshness_value:
        is_fresh = freshness_value.get("status") == "fresh"
    else:
        is_fresh = all(value.get("status") == "fresh" for value in freshness_value.values())
    return 0 if state.get("status") == "verified" and is_fresh else 2


def prepare(args: argparse.Namespace) -> dict[str, Any]:
    kernel = kernel_slug(args.kernel)
    experiment_id = hashlib.sha256(f"direct:{kernel.casefold()}".encode("utf-8")).hexdigest()[:24]
    with kernel_lock(kernel):
        assert_kernel_available(kernel, experiment_id=experiment_id)
        return _prepare_direct_locked(args)


def _prepare_direct_locked(args: argparse.Namespace) -> dict[str, Any]:
    notebook = Path(args.notebook).expanduser().resolve()
    if not notebook.is_file() or notebook.suffix.lower() != ".ipynb":
        raise ValueError("Input must be an existing .ipynb file")
    if len(args.title.strip()) < 5:
        raise ValueError("Kaggle kernel title must be at least five characters")
    visibility = getattr(args, "visibility", "private")
    if visibility not in {"private", "public"}:
        raise ValueError("Visibility must be private or public")
    runtime_limit = getattr(args, "runtime_limit_seconds", None)
    queue_timeout = getattr(args, "queue_timeout_seconds", None)
    if queue_timeout is not None and (isinstance(queue_timeout, bool) or not isinstance(queue_timeout, int) or queue_timeout < 1):
        raise ValueError("--queue-timeout-seconds must be a positive integer")
    exp_gpu_budget = getattr(args, "gpu_budget_device_hours", None)
    task_budget_id = getattr(args, "gpu_budget_task_id", None)
    gpu_devices = getattr(args, "gpu_device_count", None)
    if args.compute == "gpu":
        if not isinstance(runtime_limit, int) or runtime_limit < 1:
            raise ValueError("GPU direct preparation requires --runtime-limit-seconds")
        if not isinstance(gpu_devices, int) or gpu_devices < 1:
            raise ValueError("GPU direct preparation requires --gpu-device-count")
        if exp_gpu_budget is None and not task_budget_id:
            raise ValueError("GPU direct preparation requires an experiment or task GPU budget")
        if exp_gpu_budget is not None and (isinstance(exp_gpu_budget, bool) or not math.isfinite(float(exp_gpu_budget)) or float(exp_gpu_budget) <= 0):
            raise ValueError("--gpu-budget-device-hours must be a positive finite number")
    original = json.loads(notebook.read_text(encoding="utf-8"))
    if not isinstance(original.get("cells"), list) or not isinstance(original.get("nbformat"), int):
        raise ValueError("Input is not a valid Jupyter notebook document")
    kernel = kernel_slug(args.kernel)
    run_id = str(uuid.uuid4())
    workdir = WORK / run_id
    workdir.mkdir(parents=True, exist_ok=False)
    copy_path = workdir / "notebook.ipynb"
    shutil.copy2(notebook, copy_path)
    original_notebook_digest = digest(notebook)
    if digest(copy_path) != original_notebook_digest:
        raise ValueError("Source notebook changed while it was being prepared")
    metadata = {
        "id": kernel,
        "title": args.title,
        "code_file": copy_path.name,
        "language": "python",
        "kernel_type": "notebook",
        "is_private": visibility == "private",
        "enable_gpu": args.compute == "gpu",
        "enable_internet": args.internet,
        "dataset_sources": args.dataset or [],
        "competition_sources": [],
        "kernel_sources": [],
        "model_sources": args.model or [],
    }
    if args.compute == "gpu":
        metadata["machine_shape"] = args.gpu_type
    (workdir / "kernel-metadata.json").write_text(
        json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
    )
    run = {
        "schema_version": 2,
        "run_id": run_id,
        "created_at": now(),
        "updated_at": now(),
        "state": "prepared",
        "kernel": kernel,
        "version": None,
        "notebook": str(notebook),
        "notebook_sha256": original_notebook_digest,
        "execution_copy": str(copy_path),
        "workdir": str(workdir),
        "execution_copy_sha256": digest(copy_path),
        "kernel_metadata_sha256": digest(workdir / "kernel-metadata.json"),
        "compute": args.compute,
        "internet": args.internet,
        "runtime_limit_seconds": runtime_limit,
        "queue_timeout_seconds": queue_timeout,
        "attachments": {"datasets": args.dataset or [], "models": args.model or []},
        "experiment_id": hashlib.sha256(f"direct:{kernel.casefold()}".encode("utf-8")).hexdigest()[:24],
        "visibility": {"requested": visibility, "confirmed": "unknown"},
        "gpu_device_count": gpu_devices if args.compute == "gpu" else 0,
        "gpu_budget_authorization": {
            "experiment_device_hours": float(exp_gpu_budget) if exp_gpu_budget is not None else None,
            "task_id": task_budget_id,
            "unit": "GPU device-hours",
            "captured_at": now(),
        } if args.compute == "gpu" else None,
        "gpu_budget_maximum_device_hours": (runtime_limit * gpu_devices / 3600.0) if args.compute == "gpu" else 0.0,
        "submission": None,
        "observations": [],
        "outputs": None,
        "queue": {"status": "not_queued", "retry_count": 0, "cancellation_status": "not_requested"},
        "queue_retry_limit": 3,
        "attempt_number": 1,
        "previous_attempt_run_id": None,
    }
    save(run)
    return run


def submit(args: argparse.Namespace) -> dict[str, Any]:
    run = load(args.run_id)
    with kernel_lock(run["kernel"]):
        run = load(args.run_id)
        if run.get("objective_binding"):
            from .objective import binding, current, budget
            registered = current(sys.modules[__name__], run["objective_binding"]["objective_id"])
            entry = next((e for e in registered["entries"] if e["id"] == run.get("experiment_id")), None)
            if (entry is None or registered["document"]["authorization"]["status"] != "approved"
                    or run["objective_binding"] != binding(registered, entry)
                    or getattr(args, "objective_binding", None) != run["objective_binding"]):
                raise ValueError("Managed submission requires a current objective action")
            if not budget(sys.modules[__name__], registered, entry, run).get("allowed"):
                raise ValueError("Objective budget or quota denied submission")
        assert_kernel_available(run["kernel"], exclude_run_id=run["run_id"],
                                experiment_id=run.get("experiment_id"))
        if run.get("state") == "prepared":
            verify_prepared_integrity(run)
        return _submit_locked(args)


def _submit_locked(args: argparse.Namespace) -> dict[str, Any]:
    run = load(args.run_id)
    if run["state"] != "prepared":
        raise ValueError(
            f"Run state is {run['state']}; submission is disabled to prevent duplicates. "
            "Reconcile this run before creating another."
        )
    budget_decision = None
    cli_args = ["kernels", "push", "--path", run["workdir"]]
    if run.get("runtime_limit_seconds") is not None:
        cli_args.extend(["--timeout", str(run["runtime_limit_seconds"])])
    if run.get("compute") == "gpu":
        meta = json.loads((Path(run["workdir"]) / "kernel-metadata.json").read_text(encoding="utf-8"))
        if meta.get("machine_shape"):
            cli_args.extend(["--accelerator", meta["machine_shape"]])
    from .account_state import gpu_budget_lock
    with (gpu_budget_lock(DATA / "gpu-budget.lock") if run.get("compute") == "gpu" else nullcontext()):
        run = load(args.run_id)
        if run["state"] != "prepared":
            raise ValueError(f"Run state changed to {run['state']}; submission is disabled to prevent duplicates")
        if run.get("compute") == "gpu":
            from .account_state import gpu_submission_budget_decision, refresh_gpu_budget_accounting
            budget_decision = gpu_submission_budget_decision(run, DATA / "account-state.json", RUNS)
            if not budget_decision["allowed"]:
                raise ValueError("GPU submission budget check denied: " + json.dumps(budget_decision, ensure_ascii=False))
            maximum = budget_decision["maximum_attempt_exposure_device_hours"]
            authorization = run.get("gpu_budget_authorization") or {}
            run["gpu_budget"] = {
                "unit": "GPU device-hours",
                "task_id": authorization.get("task_id"),
                "experiment_authorized_device_hours": authorization.get("experiment_device_hours"),
                "task_authorized_device_hours": budget_decision.get("checks", {}).get("task", {}).get("authorized_device_hours"),
                "authorization_settings_sha256": authorization.get("settings_sha256"),
                "authorization_captured_at": authorization.get("captured_at"),
                "device_count": run.get("gpu_device_count"),
                "runtime_limit_seconds": run.get("runtime_limit_seconds"),
                "maximum_attempt_exposure_device_hours": maximum,
                "reservation_device_hours": maximum,
                "settled_device_hours": 0.0,
                "reservation_status": "reserved",
                "settlement_status": "pending",
                "accounting_method": budget_decision["accounting_method"],
                "accounting_confidence": budget_decision["accounting_confidence"],
                "actual_kaggle_quota_hours_attributed": "unavailable; account-level quota delta cannot be attributed to a concurrent run",
                "decision": budget_decision,
                "reserved_at": now(),
            }
        # Persist the reservation and submission intent before a remote request.
        intent_at = now()
        from .account_state import read_state as read_account_state
        account_state = read_account_state(DATA / "account-state.json") or {}
        commit_state = account_state.get("commit_slots", {})
        run["state"] = "submitting"
        run["updated_at"] = intent_at
        run["submission"] = {
            "intent_recorded_at": intent_at,
            "command": cli_args,
            "compute": run.get("compute"),
            "gpu_device_count": run.get("gpu_device_count", 0),
            "visibility_requested": (run.get("visibility") or {}).get("requested", "private"),
            "locally_tracked_active_sessions_at_submission": {
                "running": commit_state.get("locally_tracked_running_notebooks", []),
                "queued": commit_state.get("locally_tracked_queued_notebooks", []),
                "inventory_completeness": commit_state.get("account_wide_inventory_completeness", "incomplete"),
                "observed_at": commit_state.get("observation_timestamp", "unknown"),
            },
        }
        if budget_decision:
            run["budget_decision"] = budget_decision
        save(run)
        if run.get("compute") == "gpu":
            refresh_gpu_budget_accounting(DATA / "account-state.json", RUNS)
    result = run_cli(cli_args, args.local_timeout)
    capacity_error = classify_submission_error(result)
    with (gpu_budget_lock(DATA / "gpu-budget.lock") if run.get("compute") == "gpu" else nullcontext()):
        run = load(args.run_id)
        run["submission"]["result"] = result
        version_match = VERSION_RE.search(result["stdout"])
        if result["exit_code"] == 0 and not result["timed_out"] and version_match:
            run["version"] = int(version_match.group(1))
            run["state"] = "submitted"
            run["submission"]["outcome"] = "accepted"
            run["submission"]["accepted_at"] = now()
        elif capacity_error:
            from .account_state import refresh_local_commit_state, settle_gpu_budget
            observed_slots = refresh_local_commit_state(DATA / "account-state.json", RUNS)
            run["state"] = "rejected_commit_limit"
            run["submission"]["outcome"] = "explicitly_rejected"
            run["submission"]["classification"] = capacity_error["classification"]
            run["submission"]["error_details"] = capacity_error
            run["submission"]["classified_at"] = now()
            run["submission"]["rejection_observed_at"] = submission_response_at(run["submission"])
            run["submission"]["remote_kernel_existence"] = "pending read-only reconciliation"
            active_at_rejection = observed_slots.get("locally_tracked_running_notebooks", [])
            run["submission"]["active_local_commits_at_rejection"] = len(active_at_rejection)
            run["submission"]["active_local_run_ids_at_rejection"] = [item.get("run_id") for item in active_at_rejection]
            run["errors"] = [capacity_error["message"]]
            settle_gpu_budget(run, "explicitly_rejected_before_execution", run["submission"]["rejection_observed_at"])
        else:
            # A nonzero exit or missing version can occur after a push was accepted.
            run["state"] = "uncertain"
            run["submission"]["outcome"] = "unknown"
        run["updated_at"] = now()
        save(run)
    from .account_state import refresh_local_commit_state
    refresh_local_commit_state(DATA / "account-state.json", RUNS)
    if run.get("compute") == "gpu":
        from .account_state import refresh_gpu_budget_accounting
        refresh_gpu_budget_accounting(DATA / "account-state.json", RUNS)
    config_path = Path(run.get("experiment_config", ""))
    if config_path.is_file():
        write_experiment_runtime(config_path, experiment_attempts(config_path))
    return run


def observe(args: argparse.Namespace, operation: str) -> dict[str, Any]:
    run = load(args.run_id)
    if run.get("version") is None:
        raise ValueError("This run has no confirmed Kaggle version. Reconcile before querying versioned data.")
    command = ["kernels", operation, f"{run['kernel']}/{run['version']}"]
    if operation == "logs" and getattr(args, "follow", False):
        command.insert(2, "--follow")
    if operation == "output":
        output_dir = DATA / "outputs" / run["run_id"]
        if run.get("objective_binding"):
            # A failed download cannot accidentally re-verify a prior attempt's bytes.
            output_dir = output_dir / str(uuid.uuid4())
        output_dir.mkdir(parents=True, exist_ok=True)
        command.extend(["--path", str(output_dir)])
        run["outputs"] = str(output_dir)
        run["output_intent"] = {"at": now(), "version": run["version"], "path": str(output_dir)}
        run["updated_at"] = now()
        save(run)
    result = run_cli(command, args.timeout)
    observation: dict[str, Any] = {"at": now(), "operation": operation, "result": result}
    if run.get("objective_binding"):
        observation["remote_identity"] = {"kernel": run["kernel"], "version": run["version"]}
        if operation == "output":
            observation["output_path"] = run["outputs"]
    if operation == "output" and result["exit_code"] == 0 and not result["timed_out"]:
        output_dir = Path(run["outputs"])
        observation["files"] = [
            {"path": str(file.relative_to(output_dir)), "size_bytes": file.stat().st_size, "sha256": digest(file)}
            for file in sorted(output_dir.rglob("*")) if file.is_file()
        ]
        expected = run.get("expected_outputs", [])
        found = {file["path"] for file in observation["files"]}
        observation["expected_outputs"] = {
            "expected": expected,
            "found": [name for name in expected if name in found],
            "missing": [name for name in expected if name not in found],
            "verified": all(name in found for name in expected),
        }
    if operation == "status" and result["exit_code"] == 0:
        match = STATUS_RE.search(result["stdout"])
        if match:
            observation["status"] = match.group(1)
            update_queue_tracking(run, match.group(1), observation["at"])
            terminal = match.group(1).rsplit(".", 1)[-1].upper()
            if run.get("compute") == "gpu" and terminal in {"COMPLETE", "ERROR", "CANCELLED", "CANCELED", "CANCEL_ACKNOWLEDGED"}:
                from .account_state import settle_gpu_budget
                outcome = "cancelled" if terminal in {"CANCELLED", "CANCELED", "CANCEL_ACKNOWLEDGED"} else terminal.lower()
                settle_gpu_budget(run, outcome, observation["at"])
    run["observations"].append(observation)
    run["updated_at"] = now()
    save(run)
    if operation == "status":
        from .account_state import refresh_local_commit_state
        refresh_local_commit_state(DATA / "account-state.json", RUNS)
    config_path = Path(run.get("experiment_config", ""))
    if config_path.is_file():
        write_experiment_runtime(config_path, experiment_attempts(config_path))
    return run


def refresh_cancel_projection(run: dict[str, Any]) -> None:
    from .account_state import refresh_local_commit_state, refresh_gpu_budget_accounting
    refresh_local_commit_state(DATA / "account-state.json", RUNS)
    if run.get("compute") == "gpu":
        refresh_gpu_budget_accounting(DATA / "account-state.json", RUNS)
    config_path = Path(run.get("experiment_config", ""))
    if config_path.is_file():
        write_experiment_runtime(config_path, experiment_attempts(config_path))


def cancel_run(args: argparse.Namespace) -> dict[str, Any]:
    """Cancel only a freshly confirmed queued attempt with a UI-verified session id."""
    run = load(args.run_id)
    token, owner = dotenv_auth()
    if not owner or run.get("owner") != owner or not str(run.get("kernel", "")).startswith(owner + "/"):
        raise ValueError("Run ownership does not match the configured Kaggle account")
    if run.get("version") is None or not run.get("kernel"):
        raise ValueError("Cancellation requires a confirmed kernel reference and version")

    refreshed = observe(argparse.Namespace(run_id=args.run_id, timeout=args.timeout), "status")
    status_observation = refreshed.get("observations", [])[-1]
    raw_status = status_observation.get("status")
    cancellation = refreshed.setdefault("cancellation", {})
    target = {"run_id": refreshed["run_id"], "owner": owner,
              "kernel": refreshed["kernel"], "version": refreshed["version"]}
    cancellation["target"] = target
    if status_observation.get("result", {}).get("exit_code") != 0 or not raw_status:
        cancellation.update({"state": "uncertain", "request_sent": False,
                             "diagnostic": "Remote status refresh failed; cancellation was not sent."})
        refreshed["updated_at"] = now()
        save(refreshed)
        return {"status": "uncertain", "run_id": refreshed["run_id"], "request_sent": False, "exit_code": 2}

    if normalized_remote_state(raw_status) != "queued":
        cancellation.update({"state": "not_cancelled_state_changed", "request_sent": False,
                             "last_pre_cancel_status": {"raw": raw_status, "observed_at": status_observation["at"]},
                             "diagnostic": f"Fresh remote state is {raw_status}; no cancellation request was sent."})
        refreshed["updated_at"] = now()
        save(refreshed)
        return {"status": cancellation["state"], "run_id": refreshed["run_id"],
                "remote_status": raw_status, "request_sent": False, "exit_code": 0}

    exact_target = f"{owner}/{refreshed['kernel'].split('/', 1)[1]}@{refreshed['version']}"
    intent = cancellation.setdefault("intent", {})
    intent.update({"status": "persisted", "recorded_at": intent.get("recorded_at", now()),
                   "target": target, "basis": "fresh version-specific QUEUED observation and configured owner match"})
    cancellation["last_pre_cancel_status"] = {"raw": raw_status, "observed_at": status_observation["at"]}
    if cancellation.get("request_sent") or cancellation.get("state") in {"requesting", "requested", "uncertain"}:
        refreshed["updated_at"] = now()
        save(refreshed)
        return {"status": "uncertain", "run_id": refreshed["run_id"],
                "request_sent": bool(cancellation.get("request_sent")),
                "diagnostic": "A prior cancellation may have been dispatched; this command will not repeat it. Reconcile the existing request.",
                "exit_code": 2}
    session_id = getattr(args, "session_id", None)
    if session_id is None:
        cancellation.update({"state": "blocked_identity_unavailable", "backend": "official_kaggle_sdk",
                             "request_sent": False,
                             "diagnostic": "CancelKernelSession requires kernel_session_id; the official per-version status does not expose a verified mapping."})
        refreshed.setdefault("queue", {}).update({"cancellation_status": "unavailable_session_identity",
                                                   "cancellation_diagnostic": cancellation["diagnostic"]})
        refreshed["updated_at"] = now()
        save(refreshed)
        refresh_cancel_projection(refreshed)
        return {"status": cancellation["state"], "run_id": refreshed["run_id"],
                "target": target, "request_sent": False,
                "reservation_device_hours": (refreshed.get("gpu_budget") or {}).get("reservation_device_hours"),
                "exit_code": 2}

    if not isinstance(session_id, int) or isinstance(session_id, bool) or session_id < 1:
        raise ValueError("--session-id must be a positive integer verified from the exact Kaggle UI attempt")
    if getattr(args, "identity_source", None) != "authenticated_kaggle_ui" or getattr(args, "confirm_target", None) != exact_target:
        raise ValueError(f"Confirm the exact authenticated Kaggle UI target with --identity-source authenticated_kaggle_ui --confirm-target '{exact_target}'")
    if not token:
        raise ValueError("KAGGLE_API_TOKEN is unavailable; cancellation was not sent")

    cancellation["session_identity"] = {"kernel_session_id": session_id, "source": "authenticated_kaggle_ui",
                                        "verified_at": now(), **target, "confirmation": exact_target}
    cancellation.update({"state": "requesting", "backend": "official_kaggle_sdk",
                         "request_intent_at": now(), "request_sent": False})
    refreshed.setdefault("queue", {}).update({"cancellation_status": "requesting",
                                               "cancellation_requested_at": cancellation["request_intent_at"],
                                               "cancellation_backend": "official_kaggle_sdk"})
    refreshed["updated_at"] = now()
    save(refreshed)
    try:
        from kagglesdk.kaggle_client import KaggleClient
        from kagglesdk.kernels.types.kernels_api_service import ApiCancelKernelSessionRequest
        request = ApiCancelKernelSessionRequest()
        request.kernel_session_id = session_id
        with KaggleClient(api_token=token) as client:
            response = client.kernels.kernels_api_client.cancel_kernel_session(request)
        cancellation["api_response"] = {"received": True,
            "error_message": sanitize(getattr(response, "error_message", "") or "")}
        cancellation.update({"state": "requested", "request_sent": True, "request_sent_at": now()})
        refreshed.setdefault("queue", {}).update({"cancellation_status": "requested",
                                                   "cancellation_requested_at": cancellation["request_sent_at"]})
    except Exception as exc:
        detail = sanitize(str(exc)).replace(token, "[REDACTED]")
        cancellation.update({"state": "uncertain", "request_sent": True,
                             "api_error": detail, "api_error_at": now(),
                             "diagnostic": "SDK failure occurred after dispatch may have happened; reconcile status before retry."})
        refreshed.setdefault("queue", {}).update({"cancellation_status": "uncertain",
                                                   "cancellation_diagnostic": cancellation["diagnostic"]})
        refreshed["updated_at"] = now()
        save(refreshed)
        refresh_cancel_projection(refreshed)
        return {"status": "uncertain", "run_id": refreshed["run_id"], "request_sent": True, "exit_code": 2}

    refreshed["updated_at"] = now()
    save(refreshed)
    deadline = time.monotonic() + args.poll_timeout
    terminal = {"COMPLETE", "ERROR", "CANCEL_ACKNOWLEDGED", "CANCELLED", "CANCELED"}
    while True:
        latest_run = observe(argparse.Namespace(run_id=args.run_id, timeout=args.timeout), "status")
        latest = latest_run.get("observations", [])[-1]
        state = str(latest.get("status", "")).rsplit(".", 1)[-1].upper()
        if latest.get("result", {}).get("exit_code") == 0 and state in terminal:
            latest_cancel = latest_run.setdefault("cancellation", cancellation)
            if state in {"CANCEL_ACKNOWLEDGED", "CANCELLED", "CANCELED"}:
                latest_cancel.update({"state": "confirmed", "confirmed_at": latest["at"],
                                      "confirmation_status": latest.get("status"), "no_longer_active": True})
                latest_run.setdefault("queue", {}).update({"cancellation_status": "acknowledged",
                                                            "cancellation_confirmed_at": latest["at"]})
                final = "confirmed"
            else:
                latest_cancel.update({"state": "terminal_without_cancel_ack", "terminal_at": latest["at"],
                                      "confirmation_status": latest.get("status"), "no_longer_active": True})
                latest_run.setdefault("queue", {}).update({"cancellation_status": "terminal_without_ack",
                                                            "cancellation_terminal_at": latest["at"]})
                final = "terminal_without_cancel_ack"
            latest_run["updated_at"] = now()
            save(latest_run)
            refresh_cancel_projection(latest_run)
            return {"status": final, "run_id": latest_run["run_id"],
                    "remote_status": latest.get("status"), "request_sent": True,
                    "no_longer_active": True, "exit_code": 0 if final == "confirmed" else 2}
        if time.monotonic() >= deadline:
            latest_run.setdefault("cancellation", cancellation).update({
                "state": "uncertain", "last_poll_at": now(),
                "last_poll_status": latest.get("status", "unknown"), "no_longer_active": False})
            latest_run.setdefault("queue", {}).update({"cancellation_status": "uncertain",
                                                        "last_cancellation_poll_at": now()})
            latest_run["updated_at"] = now()
            save(latest_run)
            refresh_cancel_projection(latest_run)
            return {"status": "uncertain", "run_id": latest_run["run_id"],
                    "remote_status": latest.get("status", "unknown"), "request_sent": True,
                    "no_longer_active": False, "exit_code": 2}
        time.sleep(args.poll_interval)


def cancel_command(args: argparse.Namespace) -> int:
    result = cancel_run(args)
    exit_code = result.pop("exit_code", 2)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return exit_code


def validate_run(args: argparse.Namespace) -> dict[str, Any]:
    """Persist Codex's technical inspection after remote evidence is locally available."""
    run = load(args.run_id)
    if run.get("version") is None:
        raise ValueError("Cannot validate an attempt without a confirmed Kaggle version")
    status_run = observe(argparse.Namespace(run_id=args.run_id, timeout=args.timeout), "status")
    status_obs = status_run.get("observations", [])[-1]
    if status_obs.get("result", {}).get("exit_code") != 0 or not status_obs.get("status"):
        raise ValueError("Could not refresh remote status; validation was not recorded")
    if args.outcome == "success" and status_obs.get("status") != "KernelWorkerStatus.COMPLETE":
        raise ValueError("A successful validation requires a fresh remote COMPLETE status")
    run = load(args.run_id)
    observations = run.get("observations", [])
    output_obs = next((item for item in reversed(observations)
                       if item.get("operation") == "output" and item.get("result", {}).get("exit_code") == 0), None)
    logs_obs = next((item for item in reversed(observations)
                     if item.get("operation") == "logs" and item.get("result", {}).get("exit_code") == 0), None)
    logs_retrieved = logs_have_content(run, output_obs, logs_obs)
    outputs_verified = output_observation_is_current(run, output_obs)
    attachments = run.get("attachments", {})
    has_resources = bool(attachments.get("datasets") or attachments.get("models"))
    resources_accessible: bool | str = True if args.resources_accessible else ("not_applicable" if not has_resources else False)
    unresolved = list(args.unresolved_error or [])
    if args.outcome == "success":
        if run.get("errors"):
            raise ValueError("Success cannot be recorded while the attempt has unresolved recorded errors")
        if not args.logs_inspected or not logs_retrieved:
            raise ValueError("Success requires retrieved and explicitly inspected logs")
        if not args.outputs_inspected or not outputs_verified:
            raise ValueError("Success requires retrieved and verified expected outputs and an explicit content inspection")
        if not args.environment_verified:
            raise ValueError("Success requires explicit confirmation of the intended execution environment")
        if has_resources and not args.resources_accessible:
            raise ValueError("Success requires confirming configured resources were accessible")
        if unresolved:
            raise ValueError("Success cannot be recorded while unresolved errors are supplied")
    validation = {
        "at": now(), "outcome": args.outcome,
        "logs_retrieved": logs_retrieved, "logs_inspected": bool(args.logs_inspected),
        "outputs_downloaded_and_verified": outputs_verified, "outputs_inspected": bool(args.outputs_inspected),
        "environment_verified": bool(args.environment_verified),
        "resources_accessible": resources_accessible,
        "unresolved_errors": [sanitize(item) for item in unresolved],
        "notes": sanitize(args.notes),
        "evidence": {
            "remote_status_observation_at": status_obs.get("at"),
            "output_observation_at": output_obs.get("at") if output_obs else None,
            "logs_observation_at": logs_obs.get("at") if logs_obs else None,
        },
    }
    run["validation"] = validation
    run.setdefault("validation_history", []).append(validation)
    run["updated_at"] = now()
    save(run)
    config_path = Path(run.get("experiment_config", ""))
    if config_path.is_file():
        write_experiment_runtime(config_path, experiment_attempts(config_path))
    return run


def reconcile(args: argparse.Namespace) -> dict[str, Any]:
    run = load(args.run_id)
    if run["state"] not in {"submitting", "uncertain"}:
        raise ValueError(f"Run state is {run['state']}; only interrupted or uncertain submissions need reconciliation")
    rejection = classify_submission_error((run.get("submission") or {}).get("result") or {})
    if rejection:
        from .account_state import settle_gpu_budget
        submission = run["submission"]
        submission.update({
            "outcome": "explicitly_rejected",
            "classification": rejection["classification"],
            "error_details": rejection,
            "classified_at": now(),
            "rejection_observed_at": submission_response_at(submission),
            "remote_kernel_existence": "not confirmed by kernel listing; no matching ref or version was returned",
        })
        run["state"] = "rejected_commit_limit"
        run["errors"] = list(run.get("errors", [])) + [rejection["message"]]
        settle_gpu_budget(run, "explicitly_rejected_before_execution", submission["rejection_observed_at"])
        run["updated_at"] = now()
        save(run)
        from .account_state import refresh_local_commit_state
        refresh_local_commit_state(DATA / "account-state.json", RUNS)
        config_path = Path(run.get("experiment_config", ""))
        if config_path.is_file():
            write_experiment_runtime(config_path, experiment_attempts(config_path))
        return run
    if args.version is None:
        result = run_cli(["kernels", "list", "--mine", "--search", run["kernel"].split("/", 1)[1], "--format", "json"], args.timeout)
        run["observations"].append({"at": now(), "operation": "reconcile_list", "result": result})
        run["state"] = "uncertain"
        run["updated_at"] = now()
        save(run)
        return run
    if args.version < 1:
        raise ValueError("Version must be a positive integer")
    run["version"] = args.version
    run["state"] = "submitted"
    run["adopted_version_at"] = now()
    run["observations"].append({
        "at": now(), "operation": "version_adopted_by_operator",
        "note": "Operator supplied a version after reconciling Kaggle evidence.",
    })
    run["updated_at"] = now()
    save(run)
    return run


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="kaggle-notebook", description="Prepare and manage Kaggle notebook runs.")
    commands = root.add_subparsers(dest="command", required=True)
    p = commands.add_parser("prepare", help="Create a private Kaggle execution copy and run record")
    p.add_argument("notebook")
    p.add_argument("--kernel", required=True, help="Kaggle kernel id: owner/slug")
    p.add_argument("--title", required=True)
    p.add_argument("--compute", choices=("cpu", "gpu"), default="cpu")
    p.add_argument("--gpu-type", default="NvidiaTeslaT4", help="Kaggle accelerator shape used for GPU runs")
    p.add_argument("--gpu-device-count", type=int, help="Number of GPUs attached to the selected accelerator")
    p.add_argument("--runtime-limit-seconds", type=int, help="Maximum remote runtime for this attempt")
    p.add_argument("--queue-timeout-seconds", type=int, help="Maximum time to wait for remote start; defaults to runtime limit")
    p.add_argument("--gpu-budget-device-hours", type=float, help="Cumulative authorization for this experiment")
    p.add_argument("--gpu-budget-task-id", help="Explicitly authorized shared task budget id")
    p.add_argument("--visibility", choices=("private", "public"), default="private")
    p.add_argument("--dataset", action="append", help="Dataset source owner/slug; repeatable")
    p.add_argument("--model", action="append", help="Model instance version reference; repeatable")
    p.add_argument("--internet", action="store_true", help="Enable Kaggle notebook internet access")
    p.set_defaults(func=lambda a: show(prepare(a)))

    p = commands.add_parser("submit", help="Push and run a prepared notebook")
    p.add_argument("run_id")
    p.add_argument("--local-timeout", type=float, default=900, help="Local process timeout in seconds")
    p.set_defaults(func=lambda a: show(submit(a)))

    p = commands.add_parser("prepare-experiment", help="Validate resources and prepare an experiment from TOML")
    p.add_argument("config", help="Human-readable experiment .toml file")
    p.add_argument("--recovery-note", help="Describe a technical correction from the previous attempt")
    p.set_defaults(func=lambda a: show(prepare_experiment(a)))

    p = commands.add_parser("experiment", help="Inspect or refresh experiment runtime state")
    experiment_actions = p.add_subparsers(dest="experiment_action", required=True)
    for action in ("show", "refresh"):
        item = experiment_actions.add_parser(action)
        item.add_argument("config")
        item.add_argument("--timeout", type=float, default=120)
        item.set_defaults(func=lambda a, refresh=(action == "refresh"): experiment_command(argparse.Namespace(config=a.config, timeout=a.timeout, refresh=refresh)))

    p = commands.add_parser("progress", help="Aggregate local two-phase progress for experiment TOML files")
    p.add_argument("configs", nargs="+", help="Experiment TOML files included in the research objective")
    p.add_argument("--refresh", action="store_true", help="Refresh each latest remote status before aggregation")
    p.add_argument("--timeout", type=float, default=120, help="Remote status request timeout")
    p.set_defaults(func=progress_command)

    p = commands.add_parser("account", help="Inspect Kaggle quota and session availability")
    account_actions = p.add_subparsers(dest="account_action", required=True)
    for action in ("refresh", "show", "quota", "sessions", "commits"):
        item = account_actions.add_parser(action)
        item.add_argument("--path", help="Override the default ignored account-state file path")
        item.set_defaults(func=account_command)
    item = account_actions.add_parser("task-budget", help="Set or inspect a named cumulative GPU device-hour task cap")
    item.add_argument("--path", help="Override the default ignored account-state file path")
    task_actions = item.add_subparsers(dest="task_budget_action", required=True)
    task_set = task_actions.add_parser("set")
    task_set.add_argument("task_id")
    task_set.add_argument("--cap-device-hours", type=float, required=True)
    task_set.add_argument("--path", dest="task_path", help=argparse.SUPPRESS)
    task_set.set_defaults(func=account_command)
    task_show = task_actions.add_parser("show")
    task_show.add_argument("task_id", nargs="?")
    task_show.add_argument("--path", dest="task_path", help=argparse.SUPPRESS)
    task_show.set_defaults(func=account_command)

    p = commands.add_parser("budget", help="Inspect a prepared GPU run's submission budget decision")
    budget_actions = p.add_subparsers(dest="budget_action", required=True)
    item = budget_actions.add_parser("check")
    item.add_argument("run_id")
    item.set_defaults(func=budget_command)

    for name in ("status", "logs", "output"):
        p = commands.add_parser(name, help=f"Retrieve version-specific Kaggle {name}")
        p.add_argument("run_id")
        p.add_argument("--timeout", type=float, default=120)
        if name == "logs":
            p.add_argument("--follow", action="store_true", help="Stream live logs until timeout or remote completion")
        p.set_defaults(func=lambda a, op=name: show(observe(a, op)))

    p = commands.add_parser("cancel", help="Safely cancel one freshly verified queued run")
    p.add_argument("run_id")
    p.add_argument("--session-id", type=int, help="Session ID verified against this exact attempt in the authenticated Kaggle UI")
    p.add_argument("--identity-source", choices=("authenticated_kaggle_ui",))
    p.add_argument("--confirm-target", help="Exact owner/kernel@version displayed by the confirmed UI attempt")
    p.add_argument("--timeout", type=float, default=120, help="Version-specific status request timeout")
    p.add_argument("--poll-interval", type=float, default=5, help="Delay between post-cancel status polls")
    p.add_argument("--poll-timeout", type=float, default=300, help="Maximum wait for authoritative terminal status")
    p.set_defaults(func=cancel_command)

    p = commands.add_parser("validate", help="Record inspected technical evidence for a completed notebook attempt")
    p.add_argument("run_id")
    p.add_argument("--outcome", choices=("success", "failure"), required=True)
    p.add_argument("--notes", required=True, help="Concise evidence-based technical assessment")
    p.add_argument("--logs-inspected", action="store_true")
    p.add_argument("--outputs-inspected", action="store_true")
    p.add_argument("--environment-verified", action="store_true")
    p.add_argument("--resources-accessible", action="store_true")
    p.add_argument("--unresolved-error", action="append", default=[])
    p.add_argument("--timeout", type=float, default=120)
    p.set_defaults(func=lambda a: show(validate_run(a)))

    p = commands.add_parser("reconcile", help="Inspect an uncertain push; optionally adopt a verified version")
    p.add_argument("run_id")
    p.add_argument("--version", type=int, help="Version confirmed by the operator from Kaggle evidence")
    p.add_argument("--timeout", type=float, default=120)
    p.set_defaults(func=lambda a: show(reconcile(a)))

    p = commands.add_parser("runs", help="List locally recorded runs")
    p.set_defaults(func=lambda a: list_runs())
    from .objective import add_parser as add_objective_parser
    add_objective_parser(commands, sys.modules[__name__])
    return root


def show(run: dict[str, Any]) -> None:
    print(json.dumps(run, indent=2, ensure_ascii=False))


def list_runs() -> None:
    if RUNS.exists():
        for path in sorted(RUNS.glob("*.json")):
            run = json.loads(path.read_text(encoding="utf-8"))
            print(f"{run['run_id']}  {run['state']}  {run['kernel']}  version={run.get('version')}")


def main() -> None:
    try:
        args = parser().parse_args()
        if args.command == "objective":
            result = args.func(args)
        else:
            from .objective import LOCK, guard_legacy
            # Serialize CLI writers with registration/steps. Existing target and
            # budget locks are acquired inside this outer lock, never in reverse.
            if os.name == "nt" or (DATA / "objectives").exists():
                with kernel_lock(LOCK):
                    guard_legacy(sys.modules[__name__], args)
                    result = args.func(args)
            else:
                result = args.func(args)
        if isinstance(result, int):
            raise SystemExit(result)
    except subprocess.SubprocessError as exc:
        print(f"error: {sanitize(str(exc))}", file=sys.stderr)
        raise SystemExit(2) from None
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {sanitize(str(exc))}", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
