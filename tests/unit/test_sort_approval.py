import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from eureka.dare.domain.authority import Rejected
from eureka.dare.sort_approval import SortApproval


def test_owner_release_binds_independent_digest_deployment_and_candidate() -> None:
    sample = json.loads(Path("tools/examples/item132-c2-approval.example.json").read_bytes())
    with pytest.raises(ValidationError):
        SortApproval.model_validate(sample)
    project, goal = uuid4(), uuid4()
    now = datetime.now(UTC)
    sample.update(
        decision="owner_c2_released",
        owner_event="offline-test-event",
        issued_at=now.isoformat(),
        start_by=(now + timedelta(minutes=2)).isoformat(),
        project=str(project),
        goal=str(goal),
        candidate="1" * 40,
        runtime_image="sha256:" + "3" * 64,
        client_sha256="4" * 64,
        goal_sha256="2" * 64,
    )
    raw = json.dumps(sample).encode()
    pin = hashlib.sha256(raw).hexdigest()
    assert SortApproval.verify(raw, pin, project, goal, "1" * 40).goal == goal
    with pytest.raises(Rejected, match="pin_mismatch"):
        SortApproval.verify(raw + b" ", pin, project, goal, "1" * 40)
    for other_project, other_goal, other_candidate in (
        (uuid4(), goal, "1" * 40),
        (project, uuid4(), "1" * 40),
        (project, goal, "3" * 40),
    ):
        with pytest.raises(Rejected, match="binding_mismatch"):
            SortApproval.verify(raw, pin, other_project, other_goal, other_candidate)
