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


@pytest.mark.parametrize(
    ("lane", "scenarios", "targets"),
    [
        ("science", {"study", "method", "visibility"}, "migrate web"),
        ("science", {"visibility"}, "migrate"),
        ("science", {"method"}, "migrate web"),
        ("phases", set(), "migrate web verify"),
        ("all", {"visibility"}, "migrate web verify"),
    ],
)
def test_compose_builds_only_consumed_targets(
    tmp_path: Path, lane: str, scenarios: set[str], targets: str
) -> None:
    selection = tmp_path / "selection.json"
    selection.write_text(
        json.dumps(
            {
                "scenarios": {
                    name: {"selected": name in scenarios}
                    for name in ("study", "method", "visibility")
                }
            }
        )
    )
    log = tmp_path / "targets"
    script(
        tmp_path / "docker",
        """
case " $* " in
  *" config --quiet "*) [ "${POSTGRES_PASSWORD-ok}" != "" ] && [ "${S3_SECRET_KEY-ok}" != "" ];;
  *" build "*) echo "${*##* build }" > "$BUILD_LOG"; exit 27;;
esac""",
    )
    run = subprocess.run(
        ["bash", "tools/check_compose.sh", lane],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "BUILD_LOG": str(log),
            "EUREKA_COMPOSE_SELECTION": str(selection),
            "EUREKA_CI_DIAGNOSTICS": "",
        },
    )
    assert run.returncode == 27
    assert log.read_text().strip() == targets


def test_distributed_science_calls_all_original_scenarios_once(tmp_path: Path) -> None:
    log = tmp_path / "calls"
    script(
        tmp_path / "docker",
        'case " $* " in *" config --quiet "*) '
        '[ "${POSTGRES_PASSWORD-ok}" != "" ] && [ "${S3_SECRET_KEY-ok}" != "" ];; esac',
    )
    script(
        tmp_path / "bash",
        'case "$1" in *check_study_compose.sh) echo "study $4";; '
        '*check_visibility_compose.sh) echo "visibility $3";; '
        '*check_method_pilot_compose.sh) echo method;; *) exit 71;; esac >> "$CALLS"',
    )
    for lane in ("science-normal", "science-method", "science-missing", "science-timeout"):
        subprocess.run(
            ["/bin/bash", "tools/check_compose.sh", lane],
            check=True,
            cwd=ROOT,
            env=dict(
                os.environ,
                PATH=f"{tmp_path}:{os.environ['PATH']}",
                CALLS=str(log),
                EUREKA_CI_DIAGNOSTICS="",
                EUREKA_COMPOSE_SELECTION="",
            ),
        )
    assert sorted(log.read_text().splitlines()) == sorted(
        [
            "method",
            *(f"study {s}" for s in ("normal", "null", "missing", "budget", "stop")),
            *(f"visibility {s}" for s in ("complete", "timeout", "failed")),
        ]
    )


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


@pytest.mark.parametrize(
    ("occupied", "down_exit", "expected"), [(True, 0, 1), (False, 8, 1), (False, 0, 0)]
)
def test_compose_cleanup_refuses_foreign_volumes_and_propagates_failure(
    tmp_path: Path, occupied: bool, down_exit: int, expected: int
) -> None:
    log = tmp_path / "commands"
    script(
        tmp_path / "docker",
        'echo "$*" >> "$COMMAND_LOG"\n'
        'case "$1 $2" in "volume ls") echo "$EXISTING_VOLUME";; esac\n'
        f'case " $* " in *" down "*) exit {down_exit};; esac',
    )
    result = subprocess.run(
        [
            "bash",
            "-ec",
            "source tools/ci_compose_resources.sh; require_fresh_project drill; dispose_project drill docker compose -p drill",
        ],
        cwd=ROOT,
        env=dict(
            os.environ,
            PATH=f"{tmp_path}:{os.environ['PATH']}",
            COMMAND_LOG=str(log),
            EXISTING_VOLUME="drill_postgres" if occupied else "research_postgres",
        ),
    )
    assert result.returncode == expected
    assert ("--profile * down --volumes" in log.read_text()) is (not occupied)


def test_recovery_cleanup_removes_only_the_two_owned_media(tmp_path: Path) -> None:
    log = tmp_path / "commands"
    script(
        tmp_path / "docker",
        'echo "$*" >> "$COMMAND_LOG"\n'
        'if [ "$*" = "volume ls -q --filter label=eureka.ci.recovery-project=drill" ]; then\n'
        '  printf "%s\\n" drill_m4-key drill_m4-archive other_m4-key\nfi',
    )
    subprocess.run(
        [
            "bash",
            "-ec",
            "source tools/ci_compose_resources.sh; dispose_project drill docker compose -p drill",
        ],
        cwd=ROOT,
        check=True,
        env=dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", COMMAND_LOG=str(log)),
    )
    assert [line for line in log.read_text().splitlines() if line.startswith("volume rm")] == [
        "volume rm drill_m4-archive",
        "volume rm drill_m4-key",
    ]
