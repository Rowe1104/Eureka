"""Count inference POSTs at a loopback-only, credential-free substitute for Codex exec."""

import json
import os
import shutil
import subprocess
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from orca_c1_client import check_profile, isolated_command
from run_orca_c1 import result as read_receipt


def probe(binary: str, scenario: str) -> dict[str, object]:
    calls: list[str] = []
    tool_names: list[str] = []
    sentinel = "local-private-instruction-5cd724"

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            if self.path != "/v1/responses":
                self.send_error(404)
                return
            # This dedicated receiver has no credentials and accepts only synthetic probe input.
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if sentinel.encode() in body:
                raise AssertionError(
                    "private input: "
                    + ",".join(
                        k for k in ("profile", "workspace") if (sentinel + k).encode() in body
                    )
                )
            tool_names.extend(
                str(t.get("name", t.get("type"))) for t in json.loads(body).get("tools", [])
            )
            calls.append(self.path)
            if len(calls) > 2:
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            rid = f"fixture-{len(calls)}"

            def emit(kind: str, **data: object) -> None:
                raw = json.dumps(dict(type=kind, **data))
                self.wfile.write(f"event: {kind}\ndata: {raw}\n\n".encode())
                self.wfile.flush()

            emit("response.created", response={"id": rid, "status": "in_progress"})
            if scenario == "disconnect":
                return
            if scenario == "tool" and len(calls) == 1:
                item = dict(
                    type="function_call",
                    id="call-item",
                    call_id="fixture-call",
                    name="nonexistent_fixture_tool",
                    arguments="{}",
                )
            else:
                item = dict(
                    type="message",
                    id="msg",
                    role="assistant",
                    status="completed",
                    content=[dict(type="output_text", text="ok")],
                )
            emit("response.output_item.done", output_index=0, item=item)
            emit(
                "response.completed",
                response=dict(
                    id=rid,
                    status="completed",
                    output=[item],
                    usage=dict(input_tokens=4, output_tokens=1, total_tokens=5),
                ),
            )

    with tempfile.TemporaryDirectory(prefix="wp04-codex-probe-") as folder:
        workspace = Path(folder, "empty")
        workspace.mkdir()
        profile = Path(folder, "synthetic-profile")
        profile.mkdir()
        (workspace / "AGENTS.md").write_text(sentinel, encoding="utf-8")
        guard = profile / "AGENTS.md"
        guard.write_text(sentinel, encoding="utf-8")
        try:
            check_profile(profile)
        except RuntimeError:
            guard.unlink()
        else:
            raise AssertionError("profile instruction guard did not stop admission")
        check_profile(profile)
        names = {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "TMP", "TEMP", "LANG"}
        env = {name: os.environ[name] for name in names if name in os.environ}
        env.update(
            CODEX_HOME=str(profile),
            HOME=folder,
            USERPROFILE=folder,
            HTTP_PROXY="http://127.0.0.1:1",
            HTTPS_PROXY="http://127.0.0.1:1",
            ALL_PROXY="http://127.0.0.1:1",
            NO_PROXY="127.0.0.1,localhost",
        )
        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            settings = {
                "model_provider": '"fixture"',
                "model_providers.fixture.name": '"Offline fixture"',
                "model_providers.fixture.base_url": f'"http://127.0.0.1:{server.server_port}/v1"',
                "model_providers.fixture.requires_openai_auth": "false",
                "model_providers.fixture.request_max_retries": "0",
                "model_providers.fixture.stream_max_retries": "0",
                "model_providers.fixture.supports_websockets": "false",
                "analytics.enabled": "false",
                "web_search": '"disabled"',
            }
            command = isolated_command(binary)
            if scenario != "success":
                command.append("--ephemeral")
            for name, value in settings.items():
                command.extend(("-c", f"{name}={value}"))
            try:
                result = subprocess.run(
                    [*command, "-"],
                    input="Return ok.",
                    cwd=workspace,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                    check=False,
                )
                events = [
                    json.loads(s)["type"] for s in result.stdout.splitlines() if s.startswith("{")
                ]
                if scenario == "success":
                    _, _, model, _, answer = read_receipt(
                        result.stdout.encode(), workspace, env=env
                    )
                    if not model or answer != "ok":
                        raise AssertionError("missing synthetic turn receipt")
                return dict(
                    scenario=scenario,
                    inference_posts=len(calls),
                    exit_code=result.returncode,
                    events=events,
                    advertised_tools=sorted(set(tool_names)),
                )
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    executable = shutil.which("codex.exe") or shutil.which("codex")
    if not executable:
        raise SystemExit("Codex CLI required")
    for case in ("success", "disconnect", "tool"):
        print(json.dumps(probe(executable, case)))
