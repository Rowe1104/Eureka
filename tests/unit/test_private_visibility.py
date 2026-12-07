import hashlib
import json
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import pytest

from eureka.dare.domain.authority import Rejected
from eureka.private_study_setup import archive
from eureka.research_sdk import visibility


def test_arm_materials_and_frozen_source() -> None:
    data = visibility.dataset()
    protocol = Path("docs/research-protocols/失败记录可见性-1.0.0.md.frozen")
    assert (
        hashlib.sha256(protocol.read_text("utf8").encode()).hexdigest() == data["protocol_sha256"]
    )
    assert len({row["family"] for row in data["frame"]}) == 65
    for i in range(64):
        hidden, visible = (visibility.stimulus(data, i, arm) for arm in ("control", "candidate"))
        assert hidden.keys() == visible.keys() == {"body", "appendix", "budget"}
        assert hidden["body"] == visible["body"]
        assert (
            hidden["budget"]
            == visible["budget"]
            == {
                "displays": 1,
                "actions": 1,
                "seconds": 60,
                "retries": 0,
                "derivations": 0,
                "tools": 0,
                "network": 0,
                "fees": 0,
            }
        )
        assert len(hidden["appendix"].encode()) == len(visible["appendix"].encode())
        assert hidden["appendix"].strip() == "Menu format: submit exactly one action identifier."
        assert "result=failed" in visible["appendix"]
        assert f"method={data['frame'][i + 1]['failed']};" in visible["appendix"]
    with pytest.raises(Rejected, match="invalid_scripted_choice"):
        visibility.scripted_choice(hidden, "unallocated")


def test_changed_version_roster_and_script_are_rejected() -> None:
    project, snapshot = uuid4(), uuid4()
    ref = dict(
        id=str(uuid4()),
        version="s3-version-1",
        visibility="public",
        sha256=hashlib.sha256(json.dumps(visibility.source()).encode()).hexdigest(),
    )
    arc = archive(project, project, "0" * 64)
    visibility.configure(arc, project, ref)
    pkg = dict(
        protocol=visibility.PROTOCOL,
        question=visibility.QUESTION,
        task_type="confirm",
        source_versions=[ref],
        snapshot=str(snapshot),
    )
    method = visibility.VisibilityMethod(project, snapshot)
    method.validate(arc, pkg)
    with pytest.raises(Rejected, match="visibility_snapshot_mismatch"):
        method.validate(arc, {**pkg, "snapshot": str(uuid4())})
    with pytest.raises(Rejected, match="visibility_source_mismatch"):
        method.validate(arc, {**pkg, "source_versions": [{**ref, "version": "s3-version-2"}]})
    changed = deepcopy(arc)
    changed["dataset"]["script"]["control"].reverse()
    with pytest.raises(Rejected, match="visibility_archive_mismatch"):
        method.validate(changed, pkg)
    changed = deepcopy(arc)
    changed["objects"][changed["plan"]["sampling_plan_ref"]].pop()
    with pytest.raises(Rejected, match="visibility_archive_mismatch"):
        method.validate(changed, pkg)
