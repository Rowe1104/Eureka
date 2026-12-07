"""Failure-injection coverage for Bash evidence and EXIT handling on the CI runner."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="CI shell runs on Linux")


def script(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)


@pytest.mark.parametrize(("evidence", "cleanup", "expected"), [(9, 0, 9), (0, 8, 8)])
def test_component_cleanup_exit_is_visible(
    tmp_path: Path, evidence: int, cleanup: int, expected: int
) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    shutil.copy(ROOT / "tools/ci_component.sh", tools)
    script(tools / "ci_stack_evidence.sh", f"exit {evidence}")
    script(tools / "docker", f'case " $* " in *" down "*) exit {cleanup};; esac')
    script(tools / "sudo", "exit 0")
    out = tmp_path / "evidence"
    env = dict(os.environ, EUREKA_CI_DIAGNOSTICS=str(out), PATH=f"{tools}:{os.environ['PATH']}")
    result = subprocess.run(["bash", str(tools / "ci_component.sh"), "l1-web-workspace"], env=env)
    assert result.returncode == expected
    assert json.loads((out / "cleanup.json").read_text())["cleanup_exit"] == cleanup


@pytest.mark.parametrize("missing_protocol", [False, True])
def test_bounded_failure_retains_redacted_summary(tmp_path: Path, missing_protocol: bool) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    script(
        tools / "check_study_compose.sh",
        "echo 'M2 study scenario=normal'\necho 'M2 missing fact PRIVATE'\nexit 7",
    )
    script(tools / "git", "echo fixture")
    docs = tmp_path / "docs/research-protocols"
    docs.mkdir(parents=True)
    for frozen in (ROOT / "docs/research-protocols").glob("*.md.frozen"):
        shutil.copy(frozen, docs)
    if missing_protocol:
        (docs / "失败记录可见性-1.0.0.md.frozen").unlink()
    out = tmp_path / "evidence"
    env = dict(os.environ, EUREKA_CI_DIAGNOSTICS=str(out), PATH=f"{tools}:{os.environ['PATH']}")
    result = subprocess.run(
        ["bash", str(ROOT / "tools/ci_bounded_study.sh")], cwd=tmp_path, env=env
    )
    expected = 1 if missing_protocol else 7
    assert result.returncode == expected
    assert json.loads((out / "study.json").read_text())["exit"] == expected
    summary = (out / "scenarios.txt").read_text()
    if missing_protocol:
        assert summary == "frozen_protocol_unavailable\n"
    else:
        assert "condition_timeout" in summary and "PRIVATE" not in summary
        assert len((out / "protocols.txt").read_text().splitlines()) == 2
