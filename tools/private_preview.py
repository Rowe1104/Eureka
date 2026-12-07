"""Operate a loopback-only Studio for a CI-verified Eureka pull-request candidate (Linux/WSL)."""

from __future__ import annotations

import argparse
import hashlib
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

REPO = "Rowe1104/Eureka"
SHA = re.compile(r"[0-9a-f]{40}")
DOCKER = ["docker", "--host", "unix:///var/run/docker.sock"]


def run(
    *args: str, capture: bool = False, cwd: Path | None = None, stdin: IO[bytes] | None = None
) -> str:
    # Compose must not inherit credentials, paths, profiles or image overrides from another stack.
    env = {
        k: os.environ[k]
        for k in ("HOME", "PATH", "LANG", "WSL_INTEROP", "WSL_DISTRO_NAME")
        if k in os.environ
    }
    result = subprocess.run(
        args,
        env=env,
        cwd=cwd,
        stdin=stdin,
        stdout=subprocess.PIPE if capture else None,
        text=True,
        check=True,
    )
    return result.stdout.strip() if capture else ""


def gh_api(path: str) -> bytes:
    gh = shutil.which("gh") or shutil.which("gh.exe")
    if gh is None:
        raise RuntimeError(
            "Install or connect the authenticated GitHub CLI for this private repository"
        )
    return subprocess.check_output([gh, "api", f"repos/{REPO}/{path}"])


def get_pr(pr: int) -> dict[str, Any]:
    data = json.loads(gh_api(f"pulls/{pr}"))
    if not isinstance(data, dict):
        raise ValueError("Expected a GitHub pull request object")
    if data["state"] == "open":
        base = data["base"]
        branch = urllib.parse.quote(base["ref"], safe="/")
        tip = json.loads(gh_api(f"git/ref/heads/{branch}"))["object"]["sha"]
        # GitHub can still report the previous base and merge ref after the branch advances.
        if tip != base["sha"]:
            data["merge_commit_sha"] = None
    return data


def identity(pr: dict[str, Any]) -> dict[str, str] | None:
    if pr["state"] != "open" or (pr["head"].get("repo") or {}).get("full_name") != REPO:
        raise ValueError("Preview requires an open, trusted same-repository PR")
    ids = dict(
        source_head_sha=pr["head"]["sha"],
        base_sha=pr["base"]["sha"],
        tested_candidate_sha=pr["merge_commit_sha"],
    )
    if not all(isinstance(s, str) and SHA.fullmatch(s) for s in ids.values()):
        return None
    if ids["tested_candidate_sha"] == ids["source_head_sha"]:
        return None
    return ids


def verify_gate(pr: int, run_id: int, ids: dict[str, str]) -> None:
    info = json.loads(gh_api(f"actions/runs/{run_id}"))
    if (
        info["event"] != "pull_request"
        or info["path"] != ".github/workflows/quality.yml"
        or info["conclusion"] != "success"
        or info["head_sha"] != ids["source_head_sha"]
        or not any(row["number"] == pr for row in info["pull_requests"])
    ):
        raise ValueError("The specified Actions run has not verified this PR")
    attempt = info["run_attempt"]
    jobs = json.loads(gh_api(f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"))["jobs"]
    if [j["conclusion"] for j in jobs if j["name"] == "Eureka Quality Gate"] != ["success"]:
        raise ValueError("Missing successful Eureka Quality Gate on the selected attempt")
    name = f"verdict-{ids['tested_candidate_sha']}-{attempt}"
    artifacts = json.loads(gh_api(f"actions/runs/{run_id}/artifacts?name={name}"))["artifacts"]
    if len(artifacts) != 1 or artifacts[0]["expired"]:
        raise ValueError("Candidate verdict is missing or expired")
    data = gh_api(f"actions/artifacts/{artifacts[0]['id']}/zip")
    if artifacts[0].get("digest") != "sha256:" + hashlib.sha256(data).hexdigest():
        raise ValueError("Verdict artifact digest mismatch")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        verdict = json.loads(archive.read("verdict.json"))
    if (
        verdict.get("passed") is not True
        or verdict.get("head_only") is not False
        or verdict.get("event_name") != "pull_request"
        or any(verdict.get(k) != v for k, v in ids.items())
    ):
        raise ValueError("Gate verdict differs from the current merge candidate")


def write_json(path: Path, data: dict[str, Any], *, public: bool = False) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        handle.write((json.dumps(data, indent=2) + "\n").encode())
        if public:
            os.fchmod(handle.fileno(), 0o644)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(handle.name, path)


def configure_networks(slot: Path, project: str) -> None:
    """Optional host IPAM override; the exact five networks stay owned by the slot."""
    configured = os.environ.get("EUREKA_PREVIEW_IPV4_POOL")
    if not configured:
        return
    pool = ipaddress.IPv4Network(configured)
    private = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    if not 16 <= pool.prefixlen <= 24 or not any(
        pool.subnet_of(ipaddress.IPv4Network(block)) for block in private
    ):
        raise ValueError("Preview pool requires an RFC 1918 /16 through /24")
    routes = json.loads(run("ip", "-j", "-4", "route", "show", "table", "all", capture=True))
    busy = [
        ipaddress.IPv4Network(r["dst"], strict=False)
        for r in routes
        if r.get("dst") and r["dst"] not in {"default", "0.0.0.0/0"}
    ]
    for block in pool.subnets(new_prefix=24):
        if any(block.overlaps(route) for route in busy):
            continue
        # Docker atomically creates a named volume or returns the existing one. The owner
        # label of the first creator is immutable, including across OS users and PR locks.
        reservation = f"eureka-preview-ipam-{int(block.network_address):08x}"
        run(
            *DOCKER,
            "volume",
            "create",
            "--label",
            f"eureka.preview.ipam-owner={project}",
            reservation,
            capture=True,
        )
        owner = run(
            *DOCKER,
            "volume",
            "inspect",
            "--format",
            '{{index .Labels "eureka.preview.ipam-owner"}}',
            reservation,
            capture=True,
        )
        if owner != project:
            continue
        names = ("database", "storage", "vault", "frontend", "arp-ingress")
        nets = {
            name: {"ipam": {"config": [{"subnet": str(subnet)}]}}
            for name, subnet in zip(names, block.subnets(new_prefix=27), strict=False)
        }
        write_json(slot / "compose.networks.json", {"networks": nets})
        return
    raise ValueError("No unrouted /24 remains in the configured Preview pool")


def stack(slot: Path, *args: str, capture: bool = False) -> str:
    src = slot / "src"
    owner = json.loads((slot / "owner.json").read_text())
    if owner["project"] != f"eureka-preview-{slot.parent.name}-{slot.name}":
        raise ValueError("Preview ownership marker differs from its slot")
    network_file = slot / "compose.networks.json"
    return run(
        *DOCKER,
        "compose",
        "-p",
        owner["project"],
        "--env-file",
        str(slot / "preview.env"),
        "-f",
        str(src / "compose.yaml"),
        "-f",
        str(src / "compose.private.yaml"),
        "-f",
        str(src / "compose.preview.yaml"),
        *(["-f", str(network_file)] if network_file.is_file() else []),
        *args,
        capture=capture,
    )


def set_freshness(slot: Path, fresh: bool) -> None:
    path = slot / "public/build.json"
    facts = json.loads(path.read_text())
    label = "current" if fresh else "stale"
    if facts["freshness"] != label:
        facts["freshness"] = label
        write_json(path, facts, public=True)


def extract_candidate(blob: bytes, src: Path) -> None:
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        files = tar.getmembers()
        prefix = files[0].name.split("/")[0] + "/"
        for member in files:
            if member.name == prefix[:-1]:
                continue
            if not member.name.startswith(prefix) or not (member.isfile() or member.isdir()):
                raise ValueError("Unexpected candidate archive member")
            member.name = member.name[len(prefix) :]
            if Path(member.name).is_absolute() or ".." in Path(member.name).parts:
                raise ValueError("Invalid candidate archive path")
            tar.extract(member, src, filter="data")
            if member.isdir():
                # data_filter leaves directory modes to the private operator umask.
                # The candidate image runs as a different user and must traverse Git directories.
                (src / member.name).chmod(0o755)


def study_bootstrap(work_package: str) -> list[str]:
    if work_package == "WP-04":
        return ["--bounded-goal", "Study how permitted input arrangements affect observed work"]
    samples = (("a",), ("a", "b"))
    # WP-02 and WP-03 expose only the observed inputs and outputs of this public counter.
    counts = [
        len(sample) if work_package == "WP-01" else sum(2 for _ in sample) for sample in samples
    ]
    observation = dict(
        previous=len(samples[0]),
        current=len(samples[1]),
        previous_score=counts[0],
        current_score=counts[1],
        previous_config="synthetic",
        current_config="synthetic",
    )
    flags = {"WP-01": ["--wp01-preview"], "WP-02": [], "WP-03": ["--wp03-preview"]}
    return [*flags[work_package], "--study", json.dumps(observation)]


def prepare(
    root: Path, pr: int, ids: dict[str, str], port: int, run_id: int, work_package: str
) -> Path:
    name = ids["tested_candidate_sha"][:12] + "-" + secrets.token_hex(4)
    slot = root / name
    slot.mkdir(mode=0o700)
    project = f"eureka-preview-{pr}-{name}"
    for kind in ("volume", "network"):
        if run(
            *DOCKER,
            kind,
            "ls",
            "-q",
            "--filter",
            f"label=com.docker.compose.project={project}",
            capture=True,
        ):
            raise ValueError(f"Existing Docker {kind} for new preview")
    write_json(
        slot / "owner.json",
        dict(project=project, port=port, run_id=run_id, candidate=ids["tested_candidate_sha"]),
    )
    configure_networks(slot, project)
    src = slot / "src"
    src.mkdir()
    extract_candidate(gh_api("tarball/" + ids["tested_candidate_sha"]), src)
    images = {}
    for component, context, options in (
        ("runtime", src, ["--target", "runtime"]),
        ("web", src / "apps/web", []),
    ):
        tag = f"{project}-{component}:{ids['tested_candidate_sha']}"
        labels = [arg for key, value in ids.items() for arg in ("--label", f"eureka.{key}={value}")]
        # Send the checked-out modes and bytes explicitly, including after a failed deployment.
        with tempfile.TemporaryFile() as build_input:
            with tarfile.open(fileobj=build_input, mode="w:gz") as archive:
                archive.add(context, arcname=".")
            build_input.seek(0)
            run(
                *DOCKER,
                "build",
                *options,
                *labels,
                "--label",
                "eureka.event=pull_request",
                "-t",
                tag,
                "-",
                stdin=build_input,
            )
        images[component + "_image"] = run(
            *DOCKER, "image", "inspect", "--format", "{{.Id}}", tag, capture=True
        )
    heads = run(
        *DOCKER,
        "run",
        "--rm",
        "--network",
        "none",
        images["runtime_image"],
        "alembic",
        "heads",
        capture=True,
    )
    if not heads or not all(line.endswith("(head)") for line in heads.splitlines()):
        raise ValueError("Runtime user cannot read the candidate migration graph")
    public = slot / "public"
    public.mkdir(mode=0o755)
    public.chmod(
        0o755
    )  # Only public build facts are mounted into the non-root workspace container.
    write_json(
        public / "build.json",
        dict(
            pr=pr,
            **ids,
            **images,
            work_package=work_package,
            data_type="synthetic",
            freshness="current",
            updated_at=datetime.now(UTC).isoformat(),
        ),
        public=True,
    )
    env = dict(
        POSTGRES_DB="preview_" + secrets.token_hex(6),
        POSTGRES_USER="preview_" + secrets.token_hex(6),
        WEB_PORT=str(port),
        PREVIEW_BUILD_DIR=str(public),
        PREVIEW_RUNTIME_IMAGE=images["runtime_image"],
        PREVIEW_WEB_IMAGE=images["web_image"],
    )
    if work_package == "WP-04":
        # Keep the normal bounded consumer in the slot lifecycle, including stop and rollback.
        env["COMPOSE_PROFILES"] = "study"
    for key in (
        "POSTGRES_PASSWORD",
        "RECOVERY_PASSWORD",
        "EVENT_WORKER_PASSWORD",
        "S3_ACCESS_KEY",
        "S3_SECRET_KEY",
        "MATERIAL_ACCESS_KEY",
        "MATERIAL_SECRET_KEY",
        "TEST_VAULT_PASSWORD",
    ):
        env[key] = secrets.token_hex(24)
    (slot / "preview.env").write_text("".join(f"{k}='{v}'\n" for k, v in env.items()))
    try:
        stack(slot, "up", "-d", "--no-build", "--wait", "postgres", "objects", "deny-vault")
        for service in ("migrate", "material-buckets"):
            stack(slot, "run", "--rm", "--no-deps", service)
        if work_package in {"WP-01", "WP-02", "WP-03", "WP-04"}:
            stack(
                slot,
                "run",
                "--rm",
                "--no-deps",
                "--env",
                "EUREKA_PRIVATE_PREVIEW=1",
                "--volume",
                f"{public}:/run/eureka-preview:ro",
                "private-bootstrap",
                "python",
                "-m",
                "eureka.private_bootstrap",
                *study_bootstrap(work_package),
            )
        else:
            stack(slot, "run", "--rm", "--no-deps", "private-bootstrap")
        stack(
            slot,
            "up",
            "-d",
            "--no-build",
            "--wait",
            "api",
            "private-objects",
            "private-workspace",
            "worker",
            "recovery",
        )
    except BaseException:
        stack(slot, "--profile", "*", "down", "--volumes")
        raise
    return slot


def browser_code(slot: Path) -> str:
    return stack(
        slot,
        "exec",
        "-T",
        "api",
        "python",
        "-m",
        "eureka.private_runtime",
        "browser-code",
        capture=True,
    )


def inspect_live(slot: Path) -> dict[str, Any]:
    owner = json.loads((slot / "owner.json").read_text())
    facts = json.loads((slot / "public/build.json").read_text())
    if facts["tested_candidate_sha"] != owner["candidate"] or facts["pr"] != int(slot.parent.name):
        raise ValueError("Build facts differ from the selected Preview slot")
    for service, key in (("web", "web_image"), ("private-workspace", "runtime_image")):
        container = stack(slot, "ps", "-q", service, capture=True)
        if run(*DOCKER, "inspect", "--format", "{{.Image}}", container, capture=True) != facts[key]:
            raise ValueError(f"Unexpected running {service} image")
        labels = json.loads(
            run(
                *DOCKER,
                "image",
                "inspect",
                "--format",
                "{{json .Config.Labels}}",
                facts[key],
                capture=True,
            )
        )
        if any(
            labels.get("eureka." + k) != facts[k]
            for k in ("tested_candidate_sha", "source_head_sha", "base_sha")
        ):
            raise ValueError(f"Unexpected candidate labels on {service} image")
    address = stack(slot, "port", "web", "3000", capture=True)
    if address != f"127.0.0.1:{owner['port']}":
        raise ValueError("Unexpected Preview browser binding")
    req = urllib.request.Request(
        "http://" + address + "/workspace",
        data=b'{"view":"entry"}',
        headers={
            "Content-Type": "application/json",
            "Origin": "http://" + address,
            "Authorization": "Bearer " + browser_code(slot),
        },
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        entry = json.load(response)
    # Query the selected container over the operator channel, including when rolling back.
    live = json.loads(
        stack(
            slot,
            "exec",
            "-T",
            "private-workspace",
            "python",
            "-c",
            """import json
import yaml
from eureka.private_runtime import CONTRACT, Deployment

deployment = Deployment.load()
deployment.check()
print(json.dumps({
    "project": str(deployment.config.ref("project")),
    "migration": ", ".join(sorted(deployment.heads)),
    "protocol": "ARP " + str(yaml.safe_load(CONTRACT.read_bytes())["info"]["version"]),
}))
""",
            capture=True,
        )
    )
    if live["project"] != entry["project_id"]:
        raise ValueError("Studio project differs from the selected deployment")
    return dict(
        url="http://" + address + "/studio", **live, **facts, status="ready", run_id=owner["run_id"]
    )


def isolation(current: Path, control: Path) -> dict[str, Any]:
    """Use a second disposable synthetic release as the foreign environment."""
    own = json.loads((current / "owner.json").read_text())
    other = json.loads((control / "owner.json").read_text())
    for kind in ("volume", "network"):
        resources = [
            set(
                run(
                    *DOCKER,
                    kind,
                    "ls",
                    "-q",
                    "--filter",
                    "label=com.docker.compose.project=" + o["project"],
                    capture=True,
                ).split()
            )
            for o in (own, other)
        ]
        if not all(resources) or resources[0] & resources[1]:
            raise ValueError(f"Preview shares {kind} resources with the control")
    try:
        stack(control, "up", "--no-build", "-d", "--wait", "api")
        ids = [
            stack(
                s,
                "exec",
                "-T",
                "postgres",
                "sh",
                "-ec",
                'psql -X -At -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT id FROM project"',
                capture=True,
            )
            for s in (current, control)
        ]
        if len(set(ids)) != 2 or not all(re.fullmatch("[0-9a-f-]{36}", s) for s in ids):
            raise ValueError("Expected independent single-project data sets")
        credentials = {}
        for name, slot in (("local", current), ("foreign", control)):
            env = dict(
                line.split("=", 1) for line in (slot / "preview.env").read_text().splitlines()
            )
            credentials[name] = {
                k: env[k].strip("'")
                for k in ("POSTGRES_USER", "POSTGRES_PASSWORD", "S3_ACCESS_KEY", "S3_SECRET_KEY")
            }
        # Stream temporary synthetic credentials to the isolated checker, never pass them as CLI arguments.
        container = stack(current, "ps", "-q", "private-workspace", capture=True)
        check = """
import json, os, sys
import boto3, psycopg
from botocore.exceptions import ClientError
from eureka.private_config import PrivateConfig, Connections
from psycopg.conninfo import make_conninfo
pair = json.load(sys.stdin)
dsn = Connections.runtime(PrivateConfig.load()).pg
def connect(creds):
    return psycopg.connect(make_conninfo(dsn, user=creds["POSTGRES_USER"],
                                        password=creds["POSTGRES_PASSWORD"]))
def store(creds):
    return boto3.client("s3",endpoint_url=os.environ["S3_ENDPOINT"],region_name="us-east-1",
                        aws_access_key_id=creds["S3_ACCESS_KEY"],aws_secret_access_key=creds["S3_SECRET_KEY"])
with connect(pair["local"]) as conn:
    assert conn.execute("SELECT 1").fetchone() == (1,)
store(pair["local"]).list_buckets()
try:
    connect(pair["foreign"]).close()
except psycopg.OperationalError as exc:
    if "password authentication failed" not in str(exc):
        raise RuntimeError("Unexpected database refusal") from None
else:
    raise RuntimeError("Foreign database credential accepted")
try:
    store(pair["foreign"]).list_buckets()
except ClientError as exc:
    if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 403:
        raise RuntimeError("Unexpected object-store refusal") from None
else:
    raise RuntimeError("Foreign object-store credential accepted")
"""
        subprocess.run(
            [*DOCKER, "exec", "-i", container, "python", "-c", check],
            input=json.dumps(credentials),
            text=True,
            check=True,
        )
        origin = "http://127.0.0.1:" + str(own["port"])
        request = urllib.request.Request(
            origin + "/workspace",
            data=b'{"view":"entry"}',
            headers={
                "Authorization": "Bearer " + browser_code(control),
                "Origin": origin,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=10):
                raise ValueError("Foreign browser credential was accepted")
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                raise
        return dict(
            environment="disposable synthetic control",
            project_ids=ids,
            local_database_and_storage_passed=True,
            database_denied=True,
            object_store_denied=True,
            browser_denied=True,
            networks_disjoint=True,
            volumes_disjoint=True,
        )
    finally:
        stack(control, "stop")


def activate(root: Path, state: dict[str, Any], slot: Path, *, fresh: bool) -> dict[str, Any]:
    current = root / state["active"] if state.get("active") else None
    write_json(root / "switch.json", {"old": current.name if current else None, "new": slot.name})
    try:
        if current and current != slot:
            stack(current, "stop", "web")
        set_freshness(slot, fresh)
        stack(slot, "up", "-d", "--no-build", "--wait", "--wait-timeout", "150")
        status = inspect_live(slot)
        if current and current != slot:
            stack(current, "stop")
            set_freshness(current, False)
        write_json(
            root / "state.json",
            dict(
                active=slot.name,
                previous=current.name if current and current != slot else state.get("previous"),
            ),
        )
    except BaseException:
        recover_switch(root, state)
        raise
    (root / "switch.json").unlink()
    return status


def recover_switch(root: Path, state: dict[str, Any]) -> None:
    journal = root / "switch.json"
    if not journal.is_file():
        return
    switch = json.loads(journal.read_text())
    if state.get("active") != switch["new"]:
        stack(root / switch["new"], "stop")
        if switch["old"]:
            stack(root / switch["old"], "up", "-d", "--no-build", "--wait")
    journal.unlink()


def remove_slot(slot: Path) -> None:
    owner = json.loads((slot / "owner.json").read_text())
    if owner["project"] != f"eureka-preview-{slot.parent.name}-{slot.name}" or not SHA.fullmatch(
        owner["candidate"]
    ):
        raise ValueError("Cleanup ownership mismatch")
    if (slot / "preview.env").exists():
        stack(slot, "--profile", "*", "down", "--volumes")
    for kind in ("volume", "network"):
        remaining = run(
            *DOCKER,
            kind,
            "ls",
            "-q",
            "--filter",
            "label=com.docker.compose.project=" + owner["project"],
            capture=True,
        )
        if remaining:
            raise RuntimeError(f"Preview cleanup left owned {kind} resources: {remaining}")
    for component in ("runtime", "web"):
        tag = f"{owner['project']}-{component}:{owner['candidate']}"
        if run(*DOCKER, "image", "ls", "-q", tag, capture=True):
            run(*DOCKER, "image", "rm", tag)
    # A crash can leave a claim even before the network file or env has been written.
    claims = run(
        *DOCKER,
        "volume",
        "ls",
        "-q",
        "--filter",
        f"label=eureka.preview.ipam-owner={owner['project']}",
        capture=True,
    ).splitlines()
    for claim in claims:
        if not re.fullmatch(r"eureka-preview-ipam-[0-9a-f]{8}", claim):
            raise ValueError("Unexpected Preview IPAM reservation name")
        run(*DOCKER, "volume", "rm", claim, capture=True)
    shutil.rmtree(slot)


def prune_slots(root: Path) -> None:
    # Reload the committed pointer before cleanup, including after an interrupted promotion.
    statefile = root / "state.json"
    keep = set(json.loads(statefile.read_text()).values()) if statefile.exists() else set()
    for marker in root.glob("*/owner.json"):
        if marker.parent.name not in keep:
            remove_slot(marker.parent)


def operate(args: argparse.Namespace, root: Path) -> None:
    statefile = root / "state.json"
    state = json.loads(statefile.read_text()) if statefile.exists() else {}
    recover_switch(root, state)
    current = root / state["active"] if state.get("active") else None
    if args.command == "check-isolation":
        if current is None or not state.get("previous"):
            raise ValueError("Isolation drill needs two separately verified synthetic releases")
        print(json.dumps(isolation(current, root / state["previous"]), indent=2))
        return
    if args.command == "stop":
        if current:
            stack(current, "stop")
        return
    if args.command == "code":
        if not current:
            raise ValueError("No active preview")
        print(browser_code(current))
        return
    pr = get_pr(args.pr)
    if args.command == "clean" or (args.command == "sync" and pr["state"] == "closed"):
        if pr["state"] != "closed":
            raise ValueError("Cleanup requires a closed PR")
        for marker in root.glob("*/owner.json"):
            remove_slot(marker.parent)
        statefile.unlink(missing_ok=True)
        print("Closed PR preview removed")
        return
    ids = identity(pr)
    if current:
        facts = json.loads((current / "public/build.json").read_text())
        fresh = ids is not None and all(facts[k] == v for k, v in ids.items())
        set_freshness(current, fresh)
    if args.command == "status":
        if not current:
            raise ValueError("No active preview")
        result = inspect_live(current)
    elif args.command in {"seed-foundation", "discover", "mechanism"}:
        package = {"seed-foundation": "WP-01", "discover": "WP-02", "mechanism": "WP-03"}[
            args.command
        ]
        if current is None or ids is None or not fresh or facts["work_package"] != package:
            raise ValueError(f"This operation requires the current verified {package} Preview")
        status = inspect_live(current)
        if package == "WP-01":
            helper = current / "src/tools/seed_foundation_preview.py"
            command = ["-c", helper.read_text()]
        else:
            module = "private_discovery" if package == "WP-02" else "private_mechanism"
            command = ["-m", f"eureka.{module}"]
        result = json.loads(
            stack(
                current,
                "exec",
                "-T",
                "private-workspace",
                "python",
                *command,
                status["project"],
                ids["tested_candidate_sha"],
                capture=True,
            )
        )
        if (
            result["project_id"] != status["project"]
            or result["tested_candidate_sha"] != ids["tested_candidate_sha"]
            or identity(get_pr(args.pr)) != ids
        ):
            raise ValueError("Candidate or project changed during the fixture export")
    elif args.command == "rollback":
        if not state.get("previous"):
            raise ValueError("No previously verified release")
        slot = root / state["previous"]
        past = json.loads((slot / "public/build.json").read_text())
        result = activate(
            root, state, slot, fresh=ids is not None and all(past[k] == v for k, v in ids.items())
        )
    elif current and fresh:
        result = activate(root, state, current, fresh=True)
    else:
        if ids is None:
            raise ValueError("GitHub has no verified merge candidate for this PR")
        if not args.run:
            raise ValueError("Supply --run with the successful candidate Quality Gate run ID")
        verify_gate(args.pr, args.run, ids)
        prune_slots(root)
        try:
            slot = prepare(root, args.pr, ids, args.port, args.run, args.work_package)
            if identity(get_pr(args.pr)) != ids:
                raise ValueError("PR changed during build; active preview was preserved")
            result = activate(root, state, slot, fresh=True)
        finally:
            # A failed recovery may still need both slots named in its durable journal.
            if not (root / "switch.json").exists():
                prune_slots(root)
    print(json.dumps(result, indent=2))


def watch(args: argparse.Namespace, root: Path) -> None:
    """Maintain only an explicitly started PR on this private host; retry on the next observation."""
    import fcntl

    if not (root / "state.json").is_file():
        raise ValueError("Start a verified release with sync before watching this PR")
    while True:
        try:
            with (root / "operator.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                state = json.loads((root / "state.json").read_text())
                recover_switch(root, state)
                pr = get_pr(args.pr)
                if pr["state"] == "closed":
                    args.command = "clean"
                    operate(args, root)
                    return
                ids = identity(pr)
                current = root / state["active"]
                facts = json.loads((current / "public/build.json").read_text())
                fresh = ids is not None and all(facts[k] == v for k, v in ids.items())
                set_freshness(current, fresh)
                if not fresh and ids is not None:
                    runs = json.loads(
                        gh_api(
                            "actions/workflows/quality.yml/runs?event=pull_request&status=success&head_sha="
                            + ids["source_head_sha"]
                        )
                    )
                    for candidate in runs["workflow_runs"]:
                        if not any(p["number"] == args.pr for p in candidate["pull_requests"]):
                            continue
                        try:
                            verify_gate(args.pr, candidate["id"], ids)
                        except ValueError:
                            continue
                        args.command, args.run = "sync", candidate["id"]
                        args.work_package = facts["work_package"]
                        args.port = json.loads((current / "owner.json").read_text())["port"]
                        operate(args, root)
                        break
        except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
            print(f"Preview reconciliation deferred: {type(exc).__name__}", flush=True)
        time.sleep(60)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=[
            "sync",
            "status",
            "code",
            "rollback",
            "stop",
            "clean",
            "watch",
            "check-isolation",
            "seed-foundation",
            "discover",
            "mechanism",
        ],
    )
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--run", type=int)
    parser.add_argument("--work-package", default="WP-00")
    parser.add_argument("--port", type=int, default=3000)
    args = parser.parse_args()
    if not re.fullmatch(r"WP-[0-9]{2}", args.work_package):
        parser.error("Invalid work package ID")
    if args.pr < 1 or not 1024 <= args.port <= 65535:
        parser.error("Invalid PR or non-privileged loopback port")
    import fcntl

    os.umask(0o077)
    root = Path.home() / ".local/state/eureka/preview" / str(args.pr)
    root.mkdir(parents=True, exist_ok=True)
    if args.command == "watch":
        watch(args, root)
        return
    with (root / "operator.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        operate(args, root)


if __name__ == "__main__":
    main()
