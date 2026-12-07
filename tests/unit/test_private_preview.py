"""Preview release identity, artifact binding and interrupted activation."""

import argparse
import hashlib
import importlib
import io
import json
import os
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

TOOLS = Path(__file__).resolve().parents[2] / "tools"


def test_wp03_bootstrap_reuses_public_observations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    preview = importlib.import_module("private_preview")
    discovery = preview.study_bootstrap("WP-02")
    mechanism = preview.study_bootstrap("WP-03")
    assert discovery == ["--study", mechanism[-1]]
    assert mechanism == ["--wp03-preview", *discovery]
    assert json.loads(mechanism[-1]) == {
        "previous": 1,
        "current": 2,
        "previous_score": 2,
        "current_score": 4,
        "previous_config": "synthetic",
        "current_config": "synthetic",
    }


@pytest.mark.parametrize(
    "fault", [None, "wrong_wp", "stale", "wrong_project", "wrong_candidate", "pr_changed"]
)
def test_mechanism_preview_binds_command_to_verified_slot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault: str | None,
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    preview = importlib.import_module("private_preview")
    slot = tmp_path / "active"
    public = slot / "public"
    public.mkdir(parents=True)
    (tmp_path / "state.json").write_text('{"active":"active"}')
    ids = {"tested_candidate_sha": "3" * 40}
    (public / "build.json").write_text(
        json.dumps(
            {
                "tested_candidate_sha": "4" * 40
                if fault == "stale"
                else ids["tested_candidate_sha"],
                "work_package": "WP-02" if fault == "wrong_wp" else "WP-03",
                "freshness": "current",
            }
        )
    )
    prs = iter([ids, None if fault == "pr_changed" else ids])
    monkeypatch.setattr(preview, "get_pr", lambda _pr: next(prs))
    monkeypatch.setattr(preview, "identity", lambda pr: pr)
    monkeypatch.setattr(preview, "inspect_live", lambda _slot: {"project": "project"})
    calls = []
    receipt = {
        "tested_candidate_sha": "5" * 40
        if fault == "wrong_candidate"
        else ids["tested_candidate_sha"],
        "project_id": "other" if fault == "wrong_project" else "project",
    }

    def stack(slot: Path, *args: str, capture: bool) -> str:
        calls.append(((slot, *args), capture))
        return json.dumps(receipt)

    monkeypatch.setattr(preview, "stack", stack)
    args = argparse.Namespace(pr=99, command="mechanism")
    if fault is None:
        preview.operate(args, tmp_path)
        assert json.loads(capsys.readouterr().out) == receipt
    else:
        with pytest.raises(ValueError):
            preview.operate(args, tmp_path)
        assert not capsys.readouterr().out
    assert calls == (
        []
        if fault in {"wrong_wp", "stale"}
        else [
            (
                (
                    slot,
                    "exec",
                    "-T",
                    "private-workspace",
                    "python",
                    "-m",
                    "eureka.private_mechanism",
                    "project",
                    ids["tested_candidate_sha"],
                ),
                True,
            )
        ]
    )


@pytest.mark.skipif(os.name != "posix", reason="Linux/WSL Preview host")
def test_private_umask_keeps_host_private_and_image_migrations_traversable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    preview = importlib.import_module("private_preview")
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        for name in ("candidate", "candidate/migrations", "candidate/migrations/versions"):
            entry = tarfile.TarInfo(name)
            entry.type = tarfile.DIRTYPE
            tar.addfile(entry)
        entry = tarfile.TarInfo("candidate/migrations/versions/revision.py")
        tar.addfile(entry)
    mask = os.umask(0o077)
    try:
        src = tmp_path / "candidate"
        src.mkdir()
        preview.extract_candidate(archive.getvalue(), src)
    finally:
        os.umask(mask)
    assert src.stat().st_mode & 0o777 == 0o700
    assert (src / "migrations/versions").stat().st_mode & 0o777 == 0o755
    assert (src / "migrations/versions/revision.py").stat().st_mode & 0o004


@pytest.mark.parametrize(
    "fault", ["none", "head_only", "base", "candidate", "failure", "artifact", "other_pr"]
)
def test_preview_requires_the_real_pr_candidate_verdict(
    fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    preview = importlib.import_module("private_preview")
    ids = dict(source_head_sha="1" * 40, base_sha="2" * 40, tested_candidate_sha="3" * 40)
    verdict = dict(**ids, event_name="pull_request", head_only=False, passed=True)
    if fault == "head_only":
        verdict["head_only"] = True
    if fault in {"base", "candidate"}:
        verdict["base_sha" if fault == "base" else "tested_candidate_sha"] = "a" * 40
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("verdict.json", json.dumps(verdict))
    blob = out.getvalue()
    responses: dict[str, Any] = {
        "actions/runs/7": dict(
            event="pull_request",
            path=".github/workflows/quality.yml",
            conclusion="success",
            head_sha=ids["source_head_sha"],
            pull_requests=[{"number": 1 if fault == "other_pr" else 2}],
            run_attempt=1,
        ),
        "actions/runs/7/attempts/1/jobs?per_page=100": {
            "jobs": [
                dict(
                    name="Eureka Quality Gate",
                    conclusion="failure" if fault == "failure" else "success",
                )
            ]
        },
        f"actions/runs/7/artifacts?name=verdict-{ids['tested_candidate_sha']}-1": {
            "artifacts": [
                dict(
                    id=5,
                    expired=False,
                    digest="wrong"
                    if fault == "artifact"
                    else "sha256:" + hashlib.sha256(blob).hexdigest(),
                )
            ]
        },
    }

    def api(path: str) -> bytes:
        return blob if path == "actions/artifacts/5/zip" else json.dumps(responses[path]).encode()

    monkeypatch.setattr(preview, "gh_api", api)
    if fault == "none":
        preview.verify_gate(2, 7, ids)
    else:
        with pytest.raises(ValueError):
            preview.verify_gate(2, 7, ids)


def test_interrupted_replacement_restores_previous_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    preview = importlib.import_module("private_preview")
    calls: list[tuple[str, str]] = []

    def stack(slot: Path, *args: str) -> None:
        calls.append((slot.name, args[0]))

    monkeypatch.setattr(preview, "stack", stack)
    (tmp_path / "switch.json").write_text(json.dumps(dict(old="old", new="new")))
    preview.recover_switch(tmp_path, dict(active="old"))
    assert calls == [("new", "stop"), ("old", "up")]
    assert not (tmp_path / "switch.json").exists()


def test_conflicted_pr_can_roll_back_and_marks_previous_build_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    preview = importlib.import_module("private_preview")
    for name in ("active", "previous"):
        slot = tmp_path / name / "public"
        slot.mkdir(parents=True)
        (slot / "build.json").write_text(json.dumps({"freshness": "current"}))
    (tmp_path / "state.json").write_text(json.dumps(dict(active="active", previous="previous")))
    monkeypatch.setattr(
        preview,
        "get_pr",
        lambda _: {
            "state": "open",
            "head": {"repo": {"full_name": preview.REPO}, "sha": "1" * 40},
            "base": {"sha": "2" * 40},
            "merge_commit_sha": None,
        },
    )
    calls = []

    def activate(root: Path, state: dict[str, Any], slot: Path, *, fresh: bool) -> dict[str, bool]:
        calls.append((slot.name, fresh))
        return {"activated": True}

    monkeypatch.setattr(preview, "activate", activate)
    preview.operate(argparse.Namespace(pr=63, command="rollback"), tmp_path)
    assert calls == [("previous", False)]
    assert json.loads((tmp_path / "active/public/build.json").read_text())["freshness"] == "stale"


def test_unreferenced_failed_slot_is_reclaimed_without_touching_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    preview = importlib.import_module("private_preview")
    (tmp_path / "state.json").write_text(json.dumps(dict(active="good", previous="older")))
    for name in ("good", "older", "failed"):
        slot = tmp_path / name
        slot.mkdir()
        (slot / "owner.json").write_text(
            json.dumps(dict(project=f"eureka-preview-{tmp_path.name}-{name}", candidate="1" * 40))
        )
        (slot / "preview.env").touch()
    calls = []

    def stack(slot: Path, *args: str) -> None:
        calls.append((slot.name, args))

    monkeypatch.setattr(preview, "stack", stack)
    monkeypatch.setattr(preview, "run", lambda *args, **kwargs: "")
    preview.prune_slots(tmp_path)
    assert calls == [("failed", ("--profile", "*", "down", "--volumes"))]
    assert not (tmp_path / "failed").exists()
    assert (tmp_path / "good").is_dir() and (tmp_path / "older").is_dir()


def test_isolation_stops_only_control_after_partial_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    preview = importlib.import_module("private_preview")
    current, control = tmp_path / "current", tmp_path / "control"
    for slot in (current, control):
        slot.mkdir()
        (slot / "owner.json").write_text(json.dumps({"project": slot.name}))
    monkeypatch.setattr(preview, "run", lambda *args, **kwargs: args[-1])
    calls = []

    def stack(slot: Path, command: str, *args: str) -> None:
        calls.append((slot, command))
        if command == "up":
            raise RuntimeError("partial startup")

    monkeypatch.setattr(preview, "stack", stack)
    with pytest.raises(RuntimeError, match="partial startup"):
        preview.isolation(current, control)
    assert calls == [(control, "up"), (control, "stop")]


def test_optional_slot_networks_preserve_service_topology_and_avoid_host_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    preview = importlib.import_module("private_preview")
    monkeypatch.delenv("EUREKA_PREVIEW_IPV4_POOL", raising=False)
    preview.configure_networks(tmp_path, "one")
    target = tmp_path / "compose.networks.json"
    assert not target.exists()
    claims: dict[str, str] = {}

    def docker_or_routes(*args: str, **kwargs: bool) -> str:
        if args[0] == "ip":
            return '[{"dst":"default"},{"dst":"10.217.0.7"}]'
        if "create" in args:
            claims.setdefault(args[-1], args[-2].split("=", 1)[1])
            return args[-1]
        return claims[args[-1]]

    monkeypatch.setattr(preview, "run", docker_or_routes)
    monkeypatch.setenv("EUREKA_PREVIEW_IPV4_POOL", "10.217.0.0/23")
    preview.configure_networks(tmp_path, "one")
    networks = json.loads(target.read_text())["networks"]
    assert set(networks) == {"database", "storage", "vault", "frontend", "arp-ingress"}
    assert {row["ipam"]["config"][0]["subnet"] for row in networks.values()} == {
        f"10.217.1.{i}/27" for i in (0, 32, 64, 96, 128)
    }
    assert all(set(row) == {"ipam"} for row in networks.values())
    # Another PR sees the same host routes while the first PR's images are still building.
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(ValueError, match="No unrouted"):
        preview.configure_networks(other, "two")
    assert not (other / "compose.networks.json").exists()
    monkeypatch.setenv("EUREKA_PREVIEW_IPV4_POOL", "10.217.0.0/22")
    preview.configure_networks(other, "two")
    net = json.loads((other / "compose.networks.json").read_text())["networks"]["frontend"]
    assert net["ipam"]["config"][0]["subnet"] == "10.217.2.96/27"
    assert set(claims.values()) == {"one", "two"}
    monkeypatch.setenv("EUREKA_PREVIEW_IPV4_POOL", "10.217.0.0/24")
    with pytest.raises(ValueError, match="No unrouted"):
        preview.configure_networks(tmp_path, "one")
    monkeypatch.setenv("EUREKA_PREVIEW_IPV4_POOL", "8.8.8.0/24")
    with pytest.raises(ValueError, match="RFC 1918"):
        preview.configure_networks(tmp_path, "one")


def test_live_branch_tip_invalidates_cached_merge_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    preview = importlib.import_module("private_preview")
    pr = {
        "state": "open",
        "head": {"repo": {"full_name": preview.REPO}, "sha": "1" * 40},
        "base": {"ref": "main", "sha": "2" * 40},
        "merge_commit_sha": "3" * 40,
    }
    ref = {"object": {"sha": "4" * 40}}
    responses = {"pulls/63": pr, "git/ref/heads/main": ref}
    monkeypatch.setattr(preview, "gh_api", lambda key: json.dumps(responses[key]).encode())
    assert preview.identity(preview.get_pr(63)) is None
    ref["object"]["sha"] = "2" * 40
    assert preview.identity(preview.get_pr(63))["tested_candidate_sha"] == "3" * 40


@pytest.mark.skipif(os.name != "posix", reason="Linux/WSL watcher lock")
@pytest.mark.parametrize("candidate", ["3" * 40, None])
def test_watch_restores_interrupted_rollback_before_polling_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, candidate: str | None
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    preview = importlib.import_module("private_preview")
    ids = dict(source_head_sha="1" * 40, base_sha="2" * 40, tested_candidate_sha="3" * 40)
    active = tmp_path / "current/public"
    active.mkdir(parents=True)
    (active / "build.json").write_text(json.dumps(ids | {"freshness": "current"}))
    (tmp_path / "state.json").write_text(json.dumps({"active": "current", "previous": "past"}))
    journal = tmp_path / "switch.json"
    journal.write_text(json.dumps({"old": "current", "new": "past"}))
    calls = []
    monkeypatch.setattr(preview, "stack", lambda slot, op, *args: calls.append((slot.name, op)))

    def get_pr(number: int) -> dict[str, Any]:
        assert not journal.exists()
        assert calls == [("past", "stop"), ("current", "up")]
        return {
            "state": "open",
            "head": {"repo": {"full_name": preview.REPO}, "sha": ids["source_head_sha"]},
            "base": {"sha": ids["base_sha"]},
            "merge_commit_sha": candidate,
        }

    def end_poll(seconds: int) -> None:
        raise StopIteration

    monkeypatch.setattr(preview, "get_pr", get_pr)
    monkeypatch.setattr(preview.time, "sleep", end_poll)
    with pytest.raises(StopIteration):
        preview.watch(argparse.Namespace(pr=63), tmp_path)
    assert json.loads((active / "build.json").read_text())["freshness"] == (
        "current" if candidate else "stale"
    )


@pytest.mark.parametrize("fault", ["none", "image", "label", "project"])
def test_operator_binds_running_images_and_research_project(
    fault: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    preview = importlib.import_module("private_preview")
    slot = tmp_path / "42" / "slot"
    (slot / "public").mkdir(parents=True)
    ids = dict(source_head_sha="1" * 40, base_sha="2" * 40, tested_candidate_sha="3" * 40)
    facts = dict(pr=42, **ids, runtime_image="runtime", web_image="web", data_type="synthetic")
    owner = dict(port=3042, candidate=ids["tested_candidate_sha"], run_id=123)
    (slot / "owner.json").write_text(json.dumps(owner))
    (slot / "public/build.json").write_text(json.dumps(facts))

    def stack(_slot: Path, action: str, *args: str, capture: bool) -> str:
        assert _slot == slot and capture
        if action == "ps":
            return args[-1]
        if action == "port":
            return "127.0.0.1:3042"
        assert action == "exec"
        return json.dumps({"project": "expected", "migration": "m018", "protocol": "ARP 1.0"})

    def docker(*args: str, capture: bool) -> str:
        assert capture
        if args[-2] == "{{.Image}}":
            return "foreign" if fault == "image" else ("web" if args[-1] == "web" else "runtime")
        labels = {"eureka." + k: v for k, v in ids.items()}
        if fault == "label":
            labels["eureka.base_sha"] = "old"
        return json.dumps(labels)

    monkeypatch.setattr(preview, "stack", stack)
    monkeypatch.setattr(preview, "run", docker)
    monkeypatch.setattr(preview, "browser_code", lambda _: "fixture-code")
    entry = {"project_id": "other" if fault == "project" else "expected", "data_type": "synthetic"}
    monkeypatch.setattr(
        preview.urllib.request, "urlopen", lambda *_a, **_kw: io.StringIO(json.dumps(entry))
    )
    if fault == "none":
        status = preview.inspect_live(slot)
        assert status["tested_candidate_sha"] == ids["tested_candidate_sha"]
        assert (status["project"], status["run_id"]) == ("expected", 123)
    else:
        with pytest.raises(ValueError):
            preview.inspect_live(slot)


@pytest.mark.skipif(os.name != "posix", reason="Linux/WSL Preview operator")
@pytest.mark.parametrize(
    ("package", "flags", "scores"),
    [
        ("WP-01", ["--wp01-preview"], [1, 2]),
        ("WP-02", [], [2, 4]),
        ("WP-03", ["--wp03-preview"], [2, 4]),
        ("WP-04", ["--bounded-goal"], None),
    ],
)
def test_prepare_calls_study_bootstrap_with_bound_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    package: str,
    flags: list[str],
    scores: list[int] | None,
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    monkeypatch.delenv("EUREKA_PREVIEW_IPV4_POOL", raising=False)
    preview = importlib.import_module("private_preview")
    tarball = io.BytesIO()
    with tarfile.open(fileobj=tarball, mode="w:gz") as tar:
        for path in ("candidate", "candidate/apps", "candidate/apps/web"):
            entry = tarfile.TarInfo(path)
            entry.type = tarfile.DIRTYPE
            tar.addfile(entry)
    ids = dict(base_sha="1" * 40, source_head_sha="2" * 40, tested_candidate_sha="3" * 40)
    monkeypatch.setattr(preview, "gh_api", lambda path: tarball.getvalue())
    calls: list[tuple[str, ...]] = []

    def docker(*args: str, **kwargs: object) -> str:
        calls.append(args)
        if args[-2:] == ("alembic", "heads"):
            return "m021_counter_runs (head)"
        if "inspect" in args:
            return "sha256:" + "4" * 64
        return ""

    monkeypatch.setattr(preview, "run", docker)
    root = tmp_path / "82"
    root.mkdir()
    slot = preview.prepare(root, 82, ids, 19599, 101, package)
    [call] = [argv for argv in calls if "private-bootstrap" in argv]
    mount = slot / "public"
    start = call.index("--env")
    assert list(call[start:-1]) == [
        "--env",
        "EUREKA_PRIVATE_PREVIEW=1",
        "--volume",
        f"{mount}:/run/eureka-preview:ro",
        "private-bootstrap",
        "python",
        "-m",
        "eureka.private_bootstrap",
        *flags,
        *(["--study"] if scores is not None else []),
    ]
    if scores is not None:
        observed = json.loads(call[-1])
        assert [observed["previous"], observed["current"]] == [1, 2]
        assert [observed["previous_score"], observed["current_score"]] == scores
    else:
        assert call[-1] == "Study how permitted input arrangements affect observed work"
        assert "COMPOSE_PROFILES='study'" in (slot / "preview.env").read_text().splitlines()
    stamp = json.loads((mount / "build.json").read_text())
    assert stamp["tested_candidate_sha"] == ids["tested_candidate_sha"]
    assert (stamp["work_package"], stamp["data_type"], stamp["freshness"]) == (
        package,
        "synthetic",
        "current",
    )
