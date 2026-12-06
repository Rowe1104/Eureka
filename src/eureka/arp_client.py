"""ARP 1.0 reference client for the public-input counter pilot."""

import argparse
import hashlib
import http.client
import json
import os
import re
import ssl
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

type Data = dict[str, Any]


class Stopped(Exception):
    """Safe diagnostic suitable for an ordinary session transcript."""


class Refused(Stopped):
    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = status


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


def preflight(value: Data, destination: str, upload_limit: int) -> None:
    """Support the single published counter recipe and its exact wire field sets."""
    if value.get("artifact") != {"count": "$count"}:
        raise Stopped("Artifact must contain only count, filled from the leased context")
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
            raise Refused(response.status)
        return data
    finally:
        conn.close()


def save(path: Path, data: Data) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as temp:
        json.dump(data, temp)
        temp.flush()
        os.fsync(temp.fileno())
    os.replace(temp.name, path)


def private(path: Path) -> None:
    st = path.lstat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077 or path.is_symlink():
        raise Stopped("A private owner-only handoff and state directory are required")


class Pilot:
    def __init__(self, path: Path, api: str, objects: str, ca: str | None):
        self.path, self.api, self.objects, self.ca = path, origin(api), origin(objects), ca
        if self.api == self.objects:
            raise Stopped("Separate ARP and object origins required")
        self.state: Data = json.loads(path.read_bytes()) if path.exists() else {}
        if self.state and self.state["origins"] != [api, objects]:
            raise Stopped("Session belongs to other origins")
        self.state["origins"] = [api, objects]

    def persist(self) -> None:
        save(self.path, self.state)

    def check_stop(self) -> None:
        if (self.path.parent / "stopped").exists():
            raise Stopped("Session stopped")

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
            elif exc.status == 409 and path.endswith("/claim"):
                # Claim transaction was rejected. Re-read the offer before the next intent.
                s.pop("pending", None)
                self.persist()
            raise
        if body is not None:
            del s["pending"]
        return result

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
            self.persist()
        return dict(receipt)

    def step(self, action: str, arg: str | None) -> Data:
        s = self.state
        if action == "stop":
            (self.path.parent / "stopped").touch(mode=0o600)
            return {"stopped": True}
        if s.get("completed") == action:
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
                "max_tasks": 1,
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
                consent=result["authorization"],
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
            self.persist()
            return {"expires_at": result["expires_at"]}
        if action == "list":
            return self.call("/v1/tasks")
        if action == "claim":
            task_id = str(UUID(arg or ""))
            route = "/v1/tasks/" + task_id
            if "lease" in s or "receipt" in s:
                raise Stopped("One claim per session")
            if "pending" not in s:
                task = self.call(route)
                scope = task["required_data_scope"]
                if (
                    not task["resources"]["claimable"]
                    or not re.fullmatch(
                        r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}", task["output_schema_ref"]
                    )
                    or scope != s["consent"]["data_scope"]
                    or scope["input_mode"] != "public_inputs"
                    or scope["allowed_artifact_kinds"] != ["structured_observation"]
                    or set(task["allowed_tools"]) != {"counter"}
                    or "counter" not in s["consent"]["allowed_tools"]
                ):
                    raise Stopped("Task exceeds the public counter pilot scope")
                s["task"] = task
            task = s["task"]
            result = self.call(
                route + "/claim",
                {"expected_version": task["row_version"], "policy_version": task["policy_version"]},
            )
            s["lease"] = result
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
            s["stopped"] = True
            if s.get("pending", {}).get("path") != lease_path + "/release":
                s.pop("pending", None)
            receipt = self.call(
                lease_path + "/release", {"binding": binding, "reason": "user_stop"}, lease=True
            )
        elif action == "submit":
            if "observed_at" not in s:
                raise Stopped("Read the authorized context first")
            receipt = self.submit(task_path, int(arg or ""), binding)
            if "run_count" in s and receipt["run_id"] != binding["run_id"]:
                raise Stopped("Submission receipt belongs to another Run")
        else:
            raise Stopped("Unknown operation")
        s.update(receipt=receipt, stopped=True, completed=action)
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
        choices="register renew list claim context heartbeat submit release stop revoke run".split(),
    )
    parser.add_argument("argument", nargs="?")
    parser.add_argument("--template", type=Path, help="counter recipe from join.md (run only)")
    args = parser.parse_args()
    if args.action == "run" and (not args.argument or args.template is None):
        parser.error("run requires TASK_ID and --template FILE")
    if args.action != "run" and args.template is not None:
        parser.error("--template is only used by run")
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
        with (root / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            client = Pilot(
                root / "session.json",
                os.environ["ARP_ORIGIN"],
                os.environ["ARP_OBJECTS"],
                os.environ.get("ARP_CA"),
            )
            if args.action == "run":
                template = json.loads(args.template.read_bytes())
                if not isinstance(template, dict):
                    raise Stopped("Expected a JSON counter template object")
                result = client.run(args.argument, template)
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
