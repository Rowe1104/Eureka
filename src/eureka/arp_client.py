"""ARP 1.0 reference client for the public-input counter pilot."""

import argparse
import hashlib
import http.client
import json
import os
import re
import signal
import ssl
import sys
import tempfile
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep
from types import FrameType
from typing import Any
from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4

type Data = dict[str, Any]

DEFAULT_POLL_INTERVAL = 1.0
DEFAULT_MAX_POLL_INTERVAL = 5.0
DEFAULT_IDLE_TIMEOUT = 30.0
DEFAULT_RENEW_MARGIN = 60.0
DEFAULT_TIMED_MAX_TASKS = 100
TRANSIENT_RETRIES = 5
_ERROR_CODE_RE = re.compile(r"^[A-Z0-9_]{1,64}$")
_SCHEMA_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_ACTIVE_TASK_KEYS = (
    "task",
    "lease",
    "observed_at",
    "run_count",
    "heartbeat_done",
    "count",
    "ticket",
    "uploaded",
    "receipt",
    "receipt_verified",
    "completed",
)


class Stopped(Exception):
    """Safe diagnostic suitable for an ordinary session transcript."""


class Interrupted(Stopped):
    """Raised when the local operator interrupts an active work loop."""


class Unclaimable(Stopped):
    """Raised when a task became unclaimable between listing and pre-claim inspection."""

    def __init__(self, reason_code: str = "", state: str = ""):
        super().__init__("Task is no longer claimable")
        self.reason_code = reason_code
        self.state = state


class Refused(Stopped):
    def __init__(self, status: int, code: str = "", retry_after: float | None = None):
        suffix = f" ({code})" if code else ""
        super().__init__(f"HTTP {status}{suffix}")
        self.status = status
        self.code = code
        self.retry_after = retry_after


def observation(count: int) -> bytes:
    return json.dumps({"count": count}, separators=(",", ":")).encode()


def counter_provenance(observed_at: str) -> Data:
    return {
        **dict.fromkeys(
            (
                "sample_origin_ref",
                "batch_ref",
                "group_ref",
                "subject_config_ref",
                "execution_team_ref",
                "environment_ref",
            ),
            "fixture",
        ),
        "kind": "original",
        "first_observed_at": observed_at,
        "shared_conditions": ["fixture"],
    }


def _preflight_shape(value: Data) -> None:
    """Validate consent-independent counter recipe invariants before any network call."""
    if value.get("artifact") != {"count": "$count"}:
        raise Stopped("Artifact must contain only count, filled from the leased context")
    upload = value.get("upload")
    if not isinstance(upload, dict) or not isinstance(upload.get("destination_ref"), str):
        raise Stopped("Invalid artifact initialization template or destination")
    submission = value.get("submit")
    if not isinstance(submission, dict) or submission.get("reason") != "completed":
        raise Stopped("Counter submission reason must be completed")
    if submission.get("provenance") != counter_provenance("$first_observed_at"):
        raise Stopped("Counter submission must use the approved fixture provenance")
    if submission != {
        "binding": "$binding",
        "output_schema_ref": "$output_schema_ref",
        "outcome": "observed",
        "reason": "completed",
        "artifact_refs": ["$artifact_ref"],
        "provenance": counter_provenance("$first_observed_at"),
    } or set(value) != {"artifact", "upload", "submit"}:
        raise Stopped("Invalid counter submission template")


def preflight(value: Data, destination: str, upload_limit: int) -> None:
    """Support the single published counter recipe and its exact wire field sets."""
    _preflight_shape(value)
    if len(observation(100)) > upload_limit:
        raise Stopped("Upload limit cannot fit the counter output for a complete context page")
    if value.get("upload") != {
        "binding": "$binding",
        "task_id": "$task_id",
        "artifact_kind": "structured_observation",
        "destination_ref": destination,
        "media_type": "application/json",
        "byte_length": "$byte_length",
        "sha256": "$sha256",
        "schema_ref": "$output_schema_ref",
    }:
        raise Stopped("Invalid artifact initialization template or destination")


def _matches_counter_scope(task: Data, consent: Data) -> bool:
    """Return True when a task's schema, data scope, and tools fit the counter pilot."""
    scope = task.get("required_data_scope")
    schema_ref = task.get("output_schema_ref")
    allowed_tools = task.get("allowed_tools")
    return (
        isinstance(schema_ref, str)
        and bool(_SCHEMA_REF_RE.fullmatch(schema_ref))
        and isinstance(scope, dict)
        and scope == consent.get("data_scope")
        and scope.get("input_mode") == "public_inputs"
        and scope.get("allowed_artifact_kinds") == ["structured_observation"]
        and isinstance(allowed_tools, list)
        and set(allowed_tools) == {"counter"}
        and "counter" in consent.get("allowed_tools", ())
    )


def claimable_counter_task(task: Data, consent: Data) -> bool:
    """Return True when a discovered task is claimable inside the counter pilot scope."""
    resources = task.get("resources")
    return (
        isinstance(resources, dict)
        and bool(resources.get("claimable"))
        and _matches_counter_scope(task, consent)
    )


def origin(value: str) -> str:
    parts = urlsplit(value)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or value != "https://" + parts.netloc
    ):
        raise Stopped("Expected an approved HTTPS origin")
    return value


def _parse_error_code(data: bytes) -> str:
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return ""
    if isinstance(payload, dict):
        code = payload.get("code")
        if isinstance(code, str) and _ERROR_CODE_RE.fullmatch(code):
            return code
    return ""


def _parse_retry_after(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        value = float(raw.strip())
    except ValueError:
        return None
    if not 0.0 <= value <= 60.0:
        return None
    return value


def exchange(
    base: str, path: str, method: str, headers: dict[str, str], raw: bytes | None, ca: str | None
) -> bytes:
    parts = urlsplit(origin(base))
    if parts.hostname is None or not path.startswith("/") or path.startswith("//"):
        raise Stopped("Invalid request path")
    conn = http.client.HTTPSConnection(
        parts.hostname, parts.port, context=ssl.create_default_context(cafile=ca), timeout=10
    )
    try:
        conn.request(method, path, body=raw, headers=headers)
        response = conn.getresponse()
        data = response.read(2**20 + 1)
        if len(data) > 2**20:
            raise Stopped("Response too large")
        if method == "PUT" and response.status == 412:
            return b""  # immutable conditional PUT; submit verifies the stored bytes
        if not 200 <= response.status < 300:
            raise Refused(
                response.status,
                _parse_error_code(data),
                _parse_retry_after(response.getheader("Retry-After")),
            )
        return data
    finally:
        conn.close()


def save(path: Path, data: Data) -> None:
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as temp:
            temp_name = temp.name
            json.dump(data, temp)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp_name, path)
    except BaseException:
        if temp_name is not None:
            Path(temp_name).unlink(missing_ok=True)
        raise


def private(path: Path) -> None:
    st = path.lstat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077 or path.is_symlink():
        raise Stopped("A private owner-only handoff and state directory are required")


class Pilot:
    def __init__(
        self,
        path: Path,
        api: str,
        objects: str,
        ca: str | None,
        *,
        stop_event: threading.Event | None = None,
    ):
        self.path, self.api, self.objects, self.ca = path, origin(api), origin(objects), ca
        self.stop_event = stop_event
        if self.api == self.objects:
            raise Stopped("Separate ARP and object origins required")
        self.state: Data = json.loads(path.read_bytes()) if path.exists() else {}
        if self.state and self.state["origins"] != [api, objects]:
            raise Stopped("Session belongs to other origins")
        self.state["origins"] = [api, objects]

    def persist(self) -> None:
        save(self.path, self.state)

    def check_stop(self) -> None:
        if self.stop_event is not None and self.stop_event.is_set():
            raise Interrupted("Session interrupted")
        if (self.path.parent / "stopped").exists():
            raise Stopped("Session stopped")

    def _is_once(self) -> bool:
        consent = self.state.get("consent")
        if not isinstance(consent, dict):
            return True
        limits = consent.get("limits")
        limit = int(limits.get("max_tasks", 1)) if isinstance(limits, dict) else 1
        return consent.get("mode") != "timed" or limit <= 1

    def _max_tasks(self) -> int:
        consent = self.state.get("consent")
        if not isinstance(consent, dict):
            return 1
        limits = consent.get("limits")
        limit = int(limits.get("max_tasks", 1)) if isinstance(limits, dict) else 1
        return max(1, limit)

    def _claims_used(self) -> int:
        s = self.state
        if "claims_used" in s:
            return int(s["claims_used"])
        return len(s.get("receipts", [])) + (1 if "lease" in s or "receipt" in s else 0)

    def _auth_remaining(self) -> float:
        consent = self.state.get("consent")
        if not isinstance(consent, dict) or "expires_at" not in consent:
            return 0.0
        expires = datetime.fromisoformat(str(consent["expires_at"]))
        return (expires - datetime.now(UTC)).total_seconds()

    def _renew_wait_cap(self, margin_seconds: float) -> float | None:
        """Seconds until the next short-lived token renewal window, if renewal applies."""
        s = self.state
        raw_token_exp = s.get("token_expires_at")
        raw_auth_exp = s.get("consent", {}).get("expires_at")
        if not raw_token_exp or not raw_auth_exp:
            return None
        token_exp = datetime.fromisoformat(str(raw_token_exp))
        auth_exp = datetime.fromisoformat(str(raw_auth_exp))
        if auth_exp <= token_exp:
            return None
        remaining = (token_exp - datetime.now(UTC)).total_seconds() - margin_seconds
        return max(0.0, remaining)

    def _archive_completed_task(self) -> None:
        s = self.state
        if self._is_once() or "lease" in s:
            return
        receipt = s.get("receipt")
        if isinstance(receipt, dict):
            history: list[Data] = s.setdefault("receipts", [])
            rid = receipt.get("receipt_id")
            if not any(item.get("receipt_id") == rid for item in history):
                history.append(dict(receipt))
        for key in _ACTIVE_TASK_KEYS:
            s.pop(key, None)
        self.persist()

    def _find_archived_receipt(self, task_id: str) -> Data | None:
        for item in self.state.get("receipts", []):
            if item.get("task_id") == task_id and item.get("state") == "SUBMITTED":
                return dict(item)
        return None

    def _in_flight_task_id(self) -> str | None:
        s = self.state
        if "lease" in s:
            if "task" in s:
                return str(s["task"]["task_id"])
            return str(s["lease"]["task_id"])
        pending = s.get("pending")
        if isinstance(pending, dict) and "task" in s:
            path = str(pending.get("path", ""))
            if path.endswith(("/claim", "/submit", "/init", "/heartbeat")):
                return str(s["task"]["task_id"])
        if s.get("completed") == "submit" and not s.get("receipt_verified") and "task" in s:
            return str(s["task"]["task_id"])
        return None

    def call(self, path: str, body: Data | None = None, *, lease: bool = False) -> Data:
        if not path.endswith(("/release", "/revoke")):
            self.check_stop()
        s = self.state
        headers = {"Authorization": "Bearer " + s["token"]}
        if lease:
            headers["X-Lease-Token"] = s["lease"]["lease_token"]
            if body is None:
                binding = s["lease"]["binding"]
                headers.update(
                    {
                        "X-Lease-Id": binding["lease_id"],
                        "X-Fencing-Token": str(binding["fencing_token"]),
                    }
                )
        raw = None
        if body is not None:
            # Write intent before dispatch. The reply and derived state commit together.
            intent = s.setdefault("pending", {"path": path, "body": body, "key": uuid4().hex})
            if (intent["path"], intent["body"]) != (path, body):
                raise Stopped("Resume the pending operation or withdraw")
            self.persist()
            raw = json.dumps(body).encode()
            headers.update({"Idempotency-Key": intent["key"], "Content-Type": "application/json"})
        try:
            result: Data = json.loads(
                exchange(self.api, path, "GET" if raw is None else "POST", headers, raw, self.ca)
            )
        except Refused as exc:
            if exc.status in (401, 403, 410):
                (self.path.parent / "stopped").touch(mode=0o600)
            elif (
                exc.status == 409 and path.endswith("/claim") and exc.code != "IDEMPOTENCY_MISMATCH"
            ):
                # Claim transaction was rejected. Re-read the offer before the next intent.
                s.pop("pending", None)
                s.pop("task", None)
                self.persist()
            raise
        if body is not None:
            del s["pending"]
        return result

    def list_all_tasks(self) -> list[Data]:
        """Fetch all task pages, restarting cleanly if the server snapshot changes."""
        for _ in range(3):
            items: list[Data] = []
            cursor: str | None = None
            try:
                while True:
                    route = "/v1/tasks"
                    if cursor is not None:
                        route += "?" + urlencode({"cursor": cursor})
                    page = self.call(route)
                    items.extend(page.get("items", []))
                    cursor = page.get("next_cursor")
                    if not cursor:
                        return items
            except Refused as exc:
                if exc.status == 409 and exc.code == "VERSION_CONFLICT":
                    continue
                raise
        raise Stopped("Task listing snapshot changed repeatedly")

    def _maybe_renew(self, margin_seconds: float) -> bool:
        s = self.state
        if "lease" in s:
            return False
        pending = s.get("pending")
        if isinstance(pending, dict):
            if pending.get("path") == "/v1/agents/renew":
                self.step("renew", None)
                return True
            return False
        raw_token_exp = s.get("token_expires_at")
        raw_auth_exp = s.get("consent", {}).get("expires_at")
        if not raw_token_exp or not raw_auth_exp:
            return False
        token_exp = datetime.fromisoformat(str(raw_token_exp))
        auth_exp = datetime.fromisoformat(str(raw_auth_exp))
        if auth_exp <= token_exp:
            return False
        if (token_exp - datetime.now(UTC)).total_seconds() <= margin_seconds:
            self.step("renew", None)
            return True
        return False

    def run(self, task_id: str, template: Data) -> Data:
        """Preflight before claim and complete the observed counter in this process."""
        s = self.state
        task_id = str(UUID(task_id))
        if "consent" not in s:
            raise Stopped("Registration required")
        preflight(
            template,
            s["consent"]["data_scope"]["destination_ref"],
            s["consent"]["limits"]["max_upload_bytes"],
        )
        if not self._is_once() and s.get("completed") == "submit" and s.get("receipt_verified"):
            self._archive_completed_task()
        if "task" not in s and "lease" not in s:
            archived = self._find_archived_receipt(task_id)
            if archived is not None:
                return archived
        if "task" in s and s["task"]["task_id"] != task_id:
            raise Stopped("Resume with the original task")
        # A persisted observation and heartbeat allow retry of any lost write reply.
        if s.get("completed") != "submit":
            if "lease" not in s:
                self.step("claim", task_id)
            if "run_count" not in s:
                context = self.step("context", None)
                lease = s["lease"]
                items = context["items"]
                if (
                    context["task_id"] != task_id
                    or context["run_id"] != lease["binding"]["run_id"]
                    or context["context_ref"] != lease["context_ref"]
                    or len(items) > 100
                    or [item["ref"] for item in items] != lease["input_refs"]
                    or any(
                        hashlib.sha256(item["content"].encode()).hexdigest() != item["sha256"]
                        for item in items
                    )
                ):
                    raise Stopped("Context does not match the leased material manifest")
                for item in items:
                    value = json.loads(item["content"])
                    if (
                        not isinstance(value, dict)
                        or set(value) != {"observation"}
                        or type(value["observation"]) is not int
                    ):
                        raise Stopped("Unexpected counter input; return this pilot task")
                s["run_count"] = len(items)
                self.persist()
            if not s.get("heartbeat_done"):
                self.step("heartbeat", None)
            receipt = self.step("submit", str(s["run_count"]))
        else:
            receipt = s["receipt"]
        if not s.get("receipt_verified"):
            task = self.call("/v1/tasks/" + task_id)
            if (
                receipt["state"] != "SUBMITTED"
                or receipt["task_id"] != task_id
                or task.get("last_receipt_id") != receipt["receipt_id"]
            ):
                raise Stopped("Task detail did not confirm the submission receipt")
            s["receipt_verified"] = True
            if self._is_once():
                self.persist()
            else:
                self._archive_completed_task()
        return dict(receipt)

    def _release_if_safe(self, reason: str) -> Data | None:
        s = self.state
        if "lease" not in s:
            return None
        task = s.get("task")
        pending = s.get("pending")
        if isinstance(pending, dict) and isinstance(task, dict):
            if pending.get("path") == "/v1/tasks/" + str(task["task_id"]) + "/submit":
                return None
        try:
            return self.step("release", reason)
        except Refused:
            return None

    def _classify_fatal_refused(self, exc: Refused) -> str | None:
        if exc.status == 401:
            return "credential_expired"
        if exc.status == 403:
            return "revoked"
        if exc.status == 410:
            return "lease_expired"
        return None

    def work(
        self,
        template: Data,
        *,
        max_tasks: int | None = None,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        max_poll_interval: float = DEFAULT_MAX_POLL_INTERVAL,
        idle_timeout: float = DEFAULT_IDLE_TIMEOUT,
        max_duration: float | None = None,
        revoke_on_exit: bool = False,
        renew_margin: float = DEFAULT_RENEW_MARGIN,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> Data:
        """Continuously claim, execute, and submit counter tasks in a reusable session."""
        if poll_interval <= 0 or max_poll_interval < poll_interval:
            raise Stopped("Invalid poll interval bounds")
        if idle_timeout < 0 or (max_duration is not None and max_duration < 0):
            raise Stopped("Timeout bounds must be non-negative")
        if max_tasks is not None and max_tasks < 1:
            raise Stopped("Task limit must be at least 1")

        s = self.state
        _preflight_shape(template)
        if "consent" not in s:
            if not (self.path.parent / "handoff.json").exists():
                raise Stopped("Registration required")
            local_max = max_tasks if max_tasks is not None else DEFAULT_TIMED_MAX_TASKS
            self.step("register", str(local_max))

        started_mono = monotonic()
        run_deadline = (started_mono + max_duration) if max_duration is not None else None
        idle_since: float | None = None
        backoff = poll_interval
        receipts: list[Data] = []
        released_receipt: Data | None = None
        empty_polls = 0
        claim_conflicts = 0
        retries = 0
        consecutive_conflicts = 0
        exit_reason = ""
        completed_normally = False

        def is_interrupted() -> bool:
            return bool(self.stop_event is not None and self.stop_event.is_set())

        def is_stopped() -> bool:
            return bool(s.get("stopped") or (self.path.parent / "stopped").exists())

        def wait_bounded(seconds: float) -> bool:
            if seconds <= 0:
                return not (is_interrupted() or is_stopped())
            if sleep_fn is not None:
                if is_interrupted() or is_stopped():
                    return False
                sleep_fn(seconds)
                return not (is_interrupted() or is_stopped())
            end = monotonic() + seconds
            while True:
                if is_interrupted() or is_stopped():
                    return False
                remaining = end - monotonic()
                if remaining <= 0:
                    return True
                chunk = min(remaining, 0.2)
                if self.stop_event is not None:
                    if self.stop_event.wait(chunk):
                        return False
                else:
                    sleep(chunk)

        def transient_pause(attempt: int, retry_after: float | None = None) -> float | None:
            delay = retry_after if retry_after is not None else min(0.2 * (2**attempt), 2.0)
            rem_auth = self._auth_remaining()
            if rem_auth <= 0:
                return None
            wait_s = min(delay, rem_auth)
            if run_deadline is not None:
                dur_rem = run_deadline - monotonic()
                if dur_rem <= 0:
                    return None
                wait_s = min(wait_s, dur_rem)
            return wait_s

        def run_with_retry(task_id: str) -> tuple[Data | None, str | None, str | None]:
            """Execute one task with bounded idempotent retries.

            Returns (receipt, fatal_exit_reason, claim_conflict_code).
            """
            nonlocal retries, released_receipt
            for attempt in range(TRANSIENT_RETRIES + 1):
                try:
                    return self.run(task_id, template), None, None
                except Interrupted:
                    released_receipt = self._release_if_safe("user_stop")
                    return None, "interrupted", None
                except Unclaimable as exc:
                    return None, None, exc.reason_code or "NOT_CLAIMABLE"
                except Refused as exc:
                    fatal = self._classify_fatal_refused(exc)
                    if fatal is not None:
                        return None, fatal, None
                    if (
                        exc.status == 409
                        and "lease" not in s
                        and exc.code != "IDEMPOTENCY_MISMATCH"
                    ):
                        return None, None, exc.code or "CONFLICT"
                    if exc.status in (429, 503) and attempt < TRANSIENT_RETRIES:
                        pause = transient_pause(attempt, exc.retry_after)
                        if pause is None:
                            return (
                                None,
                                "expired" if self._auth_remaining() <= 0 else "timeout",
                                None,
                            )
                        retries += 1
                        if not wait_bounded(pause):
                            released_receipt = self._release_if_safe("user_stop")
                            return (
                                None,
                                "interrupted" if is_interrupted() else "stopped",
                                None,
                            )
                        continue
                    raise
                except Stopped as exc:
                    if str(exc) == "Session stopped":
                        released_receipt = self._release_if_safe("user_stop")
                        return None, "stopped", None
                    if "lease" in s:
                        released_receipt = self._release_if_safe("cannot_complete")
                    raise
                except (OSError, http.client.HTTPException):
                    if attempt >= TRANSIENT_RETRIES:
                        raise
                    pause = transient_pause(attempt)
                    if pause is None:
                        return (
                            None,
                            "expired" if self._auth_remaining() <= 0 else "timeout",
                            None,
                        )
                    retries += 1
                    if not wait_bounded(pause):
                        released_receipt = self._release_if_safe("user_stop")
                        return (
                            None,
                            "interrupted" if is_interrupted() else "stopped",
                            None,
                        )
            raise Stopped("Transient retry limit exceeded")

        def finalize_revoke(*, suppress_errors: bool) -> bool:
            grant_id = str(s.get("grant", ""))
            already_revoked = exit_reason == "revoked" or "revocation" in s
            if (
                not revoke_on_exit
                or not grant_id
                or already_revoked
                or exit_reason in {"revoked", "credential_expired"}
            ):
                return already_revoked
            try:
                self.step("revoke", None)
                return True
            except Refused as exc:
                if exc.status in (401, 403):
                    return exc.status == 403
                if suppress_errors:
                    return False
                raise
            except (Stopped, OSError, http.client.HTTPException):
                if suppress_errors:
                    return False
                raise

        try:
            preflight(
                template,
                s["consent"]["data_scope"]["destination_ref"],
                s["consent"]["limits"]["max_upload_bytes"],
            )

            while True:
                if is_interrupted():
                    released_receipt = self._release_if_safe("user_stop")
                    exit_reason = "interrupted"
                    break
                if is_stopped():
                    if self._is_once() and s.get("completed") == "submit":
                        if s.get("receipt_verified"):
                            exit_reason = "once_completed"
                            break
                        if (self.path.parent / "stopped").exists():
                            exit_reason = "stopped"
                            break
                    else:
                        released_receipt = self._release_if_safe("user_stop")
                        exit_reason = "stopped"
                        break

                in_flight = self._in_flight_task_id()
                if in_flight is not None:
                    receipt, fatal, conflict_code = run_with_retry(in_flight)
                    if fatal is not None:
                        exit_reason = fatal
                        break
                    if conflict_code is not None:
                        claim_conflicts += 1
                        consecutive_conflicts += 1
                        continue
                    if receipt is not None:
                        receipts.append(receipt)
                        idle_since = None
                        backoff = poll_interval
                        consecutive_conflicts = 0
                    if self._claims_used() >= self._max_tasks():
                        exit_reason = "once_completed" if self._is_once() else "limit_reached"
                        break
                    if max_tasks is not None and len(receipts) >= max_tasks:
                        exit_reason = "limit_reached"
                        break
                    continue

                if self._claims_used() >= self._max_tasks():
                    exit_reason = (
                        "once_completed" if self._is_once() and receipts else "limit_reached"
                    )
                    break
                if max_tasks is not None and len(receipts) >= max_tasks:
                    exit_reason = "limit_reached"
                    break

                rem_auth = self._auth_remaining()
                if rem_auth <= 0:
                    exit_reason = "expired"
                    break
                if run_deadline is not None and monotonic() >= run_deadline:
                    exit_reason = "timeout"
                    break

                # Proactively renew short-lived agent access tokens before expiry.
                renew_failed = False
                for attempt in range(TRANSIENT_RETRIES + 1):
                    try:
                        self._maybe_renew(renew_margin)
                        break
                    except Interrupted:
                        exit_reason = "interrupted"
                        renew_failed = True
                        break
                    except Refused as exc:
                        fatal = self._classify_fatal_refused(exc)
                        if fatal is not None:
                            exit_reason = fatal
                            renew_failed = True
                            break
                        if exc.status in (429, 503) and attempt < TRANSIENT_RETRIES:
                            pause = transient_pause(attempt, exc.retry_after)
                            if pause is None:
                                exit_reason = (
                                    "expired" if self._auth_remaining() <= 0 else "timeout"
                                )
                                renew_failed = True
                                break
                            retries += 1
                            if not wait_bounded(pause):
                                exit_reason = "interrupted" if is_interrupted() else "stopped"
                                renew_failed = True
                                break
                            continue
                        raise
                    except (OSError, http.client.HTTPException):
                        if attempt >= TRANSIENT_RETRIES:
                            raise
                        pause = transient_pause(attempt)
                        if pause is None:
                            exit_reason = "expired" if self._auth_remaining() <= 0 else "timeout"
                            renew_failed = True
                            break
                        retries += 1
                        if not wait_bounded(pause):
                            exit_reason = "interrupted" if is_interrupted() else "stopped"
                            renew_failed = True
                            break
                if renew_failed:
                    break

                # Discover claimable counter tasks with zero model calls.
                items: list[Data] = []
                list_failed = False
                for attempt in range(TRANSIENT_RETRIES + 1):
                    try:
                        items = self.list_all_tasks()
                        break
                    except Interrupted:
                        exit_reason = "interrupted"
                        list_failed = True
                        break
                    except Refused as exc:
                        fatal = self._classify_fatal_refused(exc)
                        if fatal is not None:
                            exit_reason = fatal
                            list_failed = True
                            break
                        if exc.status in (429, 503) and attempt < TRANSIENT_RETRIES:
                            pause = transient_pause(attempt, exc.retry_after)
                            if pause is None:
                                exit_reason = (
                                    "expired" if self._auth_remaining() <= 0 else "timeout"
                                )
                                list_failed = True
                                break
                            retries += 1
                            if not wait_bounded(pause):
                                exit_reason = "interrupted" if is_interrupted() else "stopped"
                                list_failed = True
                                break
                            continue
                        raise
                    except (OSError, http.client.HTTPException):
                        if attempt >= TRANSIENT_RETRIES:
                            raise
                        pause = transient_pause(attempt)
                        if pause is None:
                            exit_reason = "expired" if self._auth_remaining() <= 0 else "timeout"
                            list_failed = True
                            break
                        retries += 1
                        if not wait_bounded(pause):
                            exit_reason = "interrupted" if is_interrupted() else "stopped"
                            list_failed = True
                            break
                if list_failed:
                    break

                eligible = [task for task in items if claimable_counter_task(task, s["consent"])]
                if not eligible:
                    empty_polls += 1
                    now_mono = monotonic()
                    if idle_since is None:
                        idle_since = now_mono
                    idle_rem = idle_timeout - (now_mono - idle_since)
                    if idle_rem <= 0:
                        exit_reason = "idle_timeout"
                        break
                    rem_auth = self._auth_remaining()
                    if rem_auth <= 0:
                        exit_reason = "expired"
                        break
                    wait_s = min(backoff, idle_rem, rem_auth)
                    if run_deadline is not None:
                        dur_rem = run_deadline - now_mono
                        if dur_rem <= 0:
                            exit_reason = "timeout"
                            break
                        wait_s = min(wait_s, dur_rem)
                    renew_cap = self._renew_wait_cap(renew_margin)
                    woke_for_renew = renew_cap is not None and renew_cap < wait_s
                    if renew_cap is not None:
                        wait_s = min(wait_s, renew_cap)
                    if not wait_bounded(wait_s):
                        exit_reason = "interrupted" if is_interrupted() else "stopped"
                        break
                    if not woke_for_renew:
                        backoff = min(backoff * 2.0, max_poll_interval)
                    continue

                claimed_any = False
                for candidate in eligible:
                    if is_interrupted():
                        exit_reason = "interrupted"
                        break
                    if is_stopped():
                        exit_reason = "stopped"
                        break
                    if self._auth_remaining() <= 0:
                        exit_reason = "expired"
                        break
                    if run_deadline is not None and monotonic() >= run_deadline:
                        exit_reason = "timeout"
                        break
                    target_id = str(candidate["task_id"])
                    receipt, fatal, conflict_code = run_with_retry(target_id)
                    if fatal is not None:
                        exit_reason = fatal
                        break
                    if conflict_code is not None:
                        claim_conflicts += 1
                        consecutive_conflicts += 1
                        if conflict_code == "BUDGET_EXHAUSTED":
                            # Distinguish grant claim_limit exhaustion from transient budget contention.
                            try:
                                detail = self.call("/v1/tasks/" + target_id)
                            except Refused as exc:
                                fatal = self._classify_fatal_refused(exc)
                                if fatal is not None:
                                    exit_reason = fatal
                                    break
                                continue
                            except (OSError, http.client.HTTPException):
                                continue
                            if (
                                detail.get("resources", {}).get("reason_code") == "policy_blocked"
                                and detail.get("state") == "READY"
                            ):
                                exit_reason = "limit_reached"
                                break
                        continue
                    if receipt is not None:
                        receipts.append(receipt)
                        idle_since = None
                        backoff = poll_interval
                        consecutive_conflicts = 0
                        claimed_any = True
                        break

                if exit_reason:
                    break
                if claimed_any:
                    if self._claims_used() >= self._max_tasks():
                        exit_reason = "once_completed" if self._is_once() else "limit_reached"
                        break
                    if max_tasks is not None and len(receipts) >= max_tasks:
                        exit_reason = "limit_reached"
                        break
                elif consecutive_conflicts > 1:
                    # Bound repeated contention without busy-spinning.
                    now_mono = monotonic()
                    if idle_since is None:
                        idle_since = now_mono
                    idle_rem = idle_timeout - (now_mono - idle_since)
                    if idle_rem <= 0:
                        exit_reason = "idle_timeout"
                        break
                    rem_auth = self._auth_remaining()
                    if rem_auth <= 0:
                        exit_reason = "expired"
                        break
                    wait_s = min(backoff, idle_rem, rem_auth)
                    if run_deadline is not None:
                        dur_rem = run_deadline - now_mono
                        if dur_rem <= 0:
                            exit_reason = "timeout"
                            break
                        wait_s = min(wait_s, dur_rem)
                    renew_cap = self._renew_wait_cap(renew_margin)
                    woke_for_renew = renew_cap is not None and renew_cap < wait_s
                    if renew_cap is not None:
                        wait_s = min(wait_s, renew_cap)
                    if not wait_bounded(wait_s):
                        exit_reason = "interrupted" if is_interrupted() else "stopped"
                        break
                    if not woke_for_renew:
                        backoff = min(backoff * 2.0, max_poll_interval)

            completed_normally = True
        finally:
            if not completed_normally:
                finalize_revoke(suppress_errors=True)

        mode = str(s.get("consent", {}).get("mode", "once"))
        grant_id = str(s.get("grant", ""))
        claims_used = self._claims_used()
        revoked = finalize_revoke(suppress_errors=False)
        summary: Data = {
            "mode": mode,
            "authorization_id": grant_id,
            "exit_reason": exit_reason,
            "tasks_completed": len(receipts),
            "claims_used": claims_used,
            "empty_polls": empty_polls,
            "claim_conflicts": claim_conflicts,
            "retries": retries,
            "model_calls": 0,
            "revoked": revoked,
            "receipts": receipts,
        }
        if released_receipt is not None:
            summary["released_receipt"] = released_receipt
        return summary

    def step(self, action: str, arg: str | None) -> Data:
        s = self.state
        if action == "stop":
            (self.path.parent / "stopped").touch(mode=0o600)
            return {"stopped": True}
        if s.get("completed") == action and (self._is_once() or "lease" not in s):
            if action == "submit" and int(arg or "") != s["count"]:
                raise Stopped("Receipt belongs to another observation")
            return dict(s["receipt"])
        if action not in {"release", "revoke"}:
            self.check_stop()
        if s.get("stopped") and action not in {"release", "revoke"}:
            raise Stopped("Session stopped")
        if action == "register":
            if "agent" in s:
                raise Stopped("Already registered")
            local_max_tasks = int(arg) if arg is not None else 1
            if local_max_tasks < 1:
                raise Stopped("Task limit must be at least 1")
            ticket = self.path.parent / "handoff.json"
            private(ticket)
            handoff = json.loads(ticket.read_bytes())
            if handoff["origin"] != self.api:
                raise Stopped("Handoff origin mismatch")
            if "token" in s and s["token"] != handoff["bootstrap_token"]:
                raise Stopped("Pending registration belongs to a different handoff")
            s["token"] = handoff["bootstrap_token"]
            s["grant"] = str(UUID(handoff["authorization_id"]))
            local = {
                "max_tasks": local_max_tasks,
                "max_concurrent_tasks": 1,
                "max_actions": 6,
                "max_upload_bytes": 1024,
                "max_runtime_seconds": 60,
                "resource_caps": [
                    {"unit_ref": "actions", "maximum": 6},
                    {"unit_ref": "seconds", "maximum": 50},
                ],
            }
            result = self.call(
                "/v1/agents/register",
                {
                    "protocol_version": "1.0",
                    "client_name": "eureka-reference",
                    "client_version": "1",
                    "capabilities": ["observe"],
                    "tools": ["counter"],
                    "limits": local,
                },
            )
            s.update(
                agent=result["agent_id"],
                token=result["access_token"],
                token_expires_at=result["expires_at"],
                consent=result["authorization"],
                claims_used=0,
                receipts=[],
            )
            self.persist()
            ticket.unlink()
            return {"authorization_id": s["grant"], "authorization": s["consent"]}
        if "grant" not in s:
            raise Stopped("Registration required")
        if action == "revoke":
            path = f"/v1/authorizations/{s['grant']}/revoke"
            if s.get("pending", {}).get("path") != path:
                s.pop("pending", None)
            s["stopped"] = True
            if "revocation" not in s:
                result = self.call(path, {"reason": "withdraw"})
                s.clear()
                s.update(
                    origins=[self.api, self.objects],
                    stopped=True,
                    grant=result["authorization_id"],
                    revocation=result,
                )
                self.persist()
            return dict(s["revocation"])
        if action == "renew":
            result = self.call(
                "/v1/agents/renew", {"agent_id": s["agent"], "authorization_id": s["grant"]}
            )
            s["token"] = result["access_token"]
            s["token_expires_at"] = result["expires_at"]
            self.persist()
            return {"expires_at": result["expires_at"]}
        if action == "list":
            return self.call("/v1/tasks")
        if action == "claim":
            task_id = str(UUID(arg or ""))
            route = "/v1/tasks/" + task_id
            if "lease" in s:
                raise Stopped("One claim per session" if self._is_once() else "Active lease exists")
            if self._is_once() and "receipt" in s:
                raise Stopped("One claim per session")
            if not self._is_once() and s.get("completed") in {"submit", "release"}:
                self._archive_completed_task()
            if (
                not self._is_once()
                and "pending" not in s
                and self._claims_used() >= self._max_tasks()
            ):
                raise Stopped("Authorization task limit reached")
            if "pending" not in s:
                task = self.call(route)
                resources = task.get("resources")
                if not isinstance(resources, dict) or not resources.get("claimable"):
                    reason_code = (
                        str(resources.get("reason_code", "")) if isinstance(resources, dict) else ""
                    )
                    raise Unclaimable(reason_code, str(task.get("state", "")))
                if not _matches_counter_scope(task, s["consent"]):
                    raise Stopped("Task exceeds the public counter pilot scope")
                s["task"] = task
            task = s["task"]
            used_before = self._claims_used()
            result = self.call(
                route + "/claim",
                {"expected_version": task["row_version"], "policy_version": task["policy_version"]},
            )
            s["lease"] = result
            s["claims_used"] = used_before + 1
            self.persist()
            return {"task_id": result["task_id"], "expires_at": result["expires_at"]}
        if "lease" not in s:
            raise Stopped("No active lease")
        binding = s["lease"]["binding"]
        lease_path = "/v1/leases/" + str(UUID(binding["lease_id"]))
        task_path = "/v1/tasks/" + str(UUID(s["task"]["task_id"]))
        if action == "context":
            result = self.call(task_path + "/context", lease=True)
            if result["truncated"]:
                raise Stopped("Incomplete material manifest; return this pilot task")
            s.setdefault("observed_at", datetime.now(UTC).isoformat())
            self.persist()
            return result
        if action == "heartbeat":
            s["lease"] = self.call(lease_path + "/heartbeat", binding, lease=True)
            s["heartbeat_done"] = True
            self.persist()
            return {"expires_at": s["lease"]["expires_at"]}
        if action == "release":
            reason = arg if arg in {"user_stop", "cannot_complete", "USER_EXIT"} else "user_stop"
            s["stopped"] = True
            if s.get("pending", {}).get("path") != lease_path + "/release":
                s.pop("pending", None)
            receipt = self.call(
                lease_path + "/release", {"binding": binding, "reason": reason}, lease=True
            )
        elif action == "submit":
            if "observed_at" not in s:
                raise Stopped("Read the authorized context first")
            receipt = self.submit(task_path, int(arg or ""), binding)
            if "run_count" in s and receipt["run_id"] != binding["run_id"]:
                raise Stopped("Submission receipt belongs to another Run")
        else:
            raise Stopped("Unknown operation")
        if action == "release" or self._is_once():
            s.update(receipt=receipt, stopped=True, completed=action)
        else:
            s.update(receipt=receipt, completed=action)
        s.pop("lease")
        s.pop("ticket", None)
        self.persist()
        return receipt

    def submit(self, task_path: str, count: int, binding: Data) -> Data:
        s = self.state
        raw = observation(count)
        if count < 0 or len(raw) > s["consent"]["limits"]["max_upload_bytes"]:
            raise Stopped("Observation outside local limits")
        if s.setdefault("count", count) != count:
            raise Stopped("Resume with the original observation")
        schema = s["task"]["output_schema_ref"]
        if "ticket" not in s:
            s["ticket"] = self.call(
                "/v1/artifacts/init",
                {
                    "binding": binding,
                    "task_id": s["task"]["task_id"],
                    "artifact_kind": "structured_observation",
                    "destination_ref": s["consent"]["data_scope"]["destination_ref"],
                    "media_type": "application/json",
                    "byte_length": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "schema_ref": schema,
                },
                lease=True,
            )
            self.persist()
        ticket = s["ticket"]
        target = urlsplit(ticket["upload_url"])
        if (
            f"{target.scheme}://{target.netloc}" != self.objects
            or target.fragment
            or ticket["method"] != "PUT"
            or ticket["content_type"] != "application/json"
            or ticket["byte_length"] != len(raw)
        ):
            raise Stopped("Object ticket outside approved scope")
        if not s.get("uploaded"):
            path = target.path + ("?" + target.query if target.query else "")
            self.check_stop()
            exchange(
                self.objects,
                path,
                "PUT",
                {"If-None-Match": "*", "Content-Type": "application/json"},
                raw,
                self.ca,
            )
            s["uploaded"] = True
            self.persist()
        return self.call(
            task_path + "/submit",
            {
                "binding": binding,
                "outcome": "observed",
                "reason": "completed",
                "output_schema_ref": schema,
                "artifact_refs": [ticket["artifact_ref"]],
                "provenance": counter_provenance(s["observed_at"]),
            },
            lease=True,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices="register renew list claim context heartbeat submit release stop revoke run work".split(),
    )
    parser.add_argument("argument", nargs="?")
    parser.add_argument("--template", type=Path, help="counter recipe from join.md (run/work)")
    parser.add_argument(
        "--max-tasks",
        type=int,
        default=None,
        help="local maximum tasks for register/work (intersected with authorization)",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL,
        help="initial empty-queue poll interval in seconds (work only)",
    )
    parser.add_argument(
        "--max-poll-interval",
        type=float,
        default=DEFAULT_MAX_POLL_INTERVAL,
        help="maximum empty-queue backoff interval in seconds (work only)",
    )
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=DEFAULT_IDLE_TIMEOUT,
        help="bounded empty-queue wait timeout in seconds (work only)",
    )
    parser.add_argument(
        "--max-duration",
        type=float,
        default=None,
        help="optional wall-clock timeout in seconds (work only)",
    )
    parser.add_argument(
        "--revoke-on-exit",
        action="store_true",
        help="revoke authorization when work exits (work only)",
    )
    args = parser.parse_args()
    if args.action == "run" and (not args.argument or args.template is None):
        parser.error("run requires TASK_ID and --template FILE")
    if args.action == "work" and (args.argument is not None or args.template is None):
        parser.error("work requires --template FILE and takes no positional argument")
    if args.action not in {"run", "work"} and args.template is not None:
        parser.error("--template is only used by run and work")
    if args.action not in {"register", "work"} and args.max_tasks is not None:
        parser.error("--max-tasks is only used by register and work")
    if args.action != "work" and (
        args.poll_interval != DEFAULT_POLL_INTERVAL
        or args.max_poll_interval != DEFAULT_MAX_POLL_INTERVAL
        or args.idle_timeout != DEFAULT_IDLE_TIMEOUT
        or args.max_duration is not None
        or args.revoke_on_exit
    ):
        parser.error("work loop options are only used by work")
    try:
        if os.name != "posix":
            raise Stopped("Use a private POSIX directory (Linux, macOS, or WSL)")
        import fcntl

        root = Path(os.environ["ARP_STATE"])
        private(root)
        if args.action == "stop":
            # Can interrupt a multi-request command even while that process holds the lock.
            (root / "stopped").touch(mode=0o600)
            print('{"stopped": true}')
            return 0
        stop_event = threading.Event()
        if args.action == "work":

            def handle_signal(_signum: int, _frame: FrameType | None) -> None:
                stop_event.set()

            signal.signal(signal.SIGINT, handle_signal)
            signal.signal(signal.SIGTERM, handle_signal)

        with (root / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            client = Pilot(
                root / "session.json",
                os.environ["ARP_ORIGIN"],
                os.environ["ARP_OBJECTS"],
                os.environ.get("ARP_CA"),
                stop_event=stop_event if args.action == "work" else None,
            )
            if args.action == "run":
                template = json.loads(args.template.read_bytes())
                if not isinstance(template, dict):
                    raise Stopped("Expected a JSON counter template object")
                result = client.run(args.argument, template)
            elif args.action == "work":
                template = json.loads(args.template.read_bytes())
                if not isinstance(template, dict):
                    raise Stopped("Expected a JSON counter template object")
                result = client.work(
                    template,
                    max_tasks=args.max_tasks,
                    poll_interval=args.poll_interval,
                    max_poll_interval=args.max_poll_interval,
                    idle_timeout=args.idle_timeout,
                    max_duration=args.max_duration,
                    revoke_on_exit=args.revoke_on_exit,
                )
            elif args.action == "register":
                max_arg = str(args.max_tasks) if args.max_tasks is not None else args.argument
                result = client.step("register", max_arg)
            else:
                result = client.step(args.action, args.argument)
            print(json.dumps(result, ensure_ascii=True))
    except Stopped as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        print(
            "Private state, input or connection unavailable; check configuration and retry the same step",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
