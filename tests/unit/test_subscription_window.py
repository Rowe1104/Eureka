import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from eureka.dare.subscription_window import SubscriptionApproval


def test_window_contract_and_limits() -> None:
    assert (
        json.loads(Path("docs/standards/contracts/subscription-window.schema.json").read_bytes())
        == SubscriptionApproval.model_json_schema()
    )
    now = datetime.now(UTC)
    good = dict(
        schema_version="subscription-window@1",
        decision="owner_released_local_subscription",
        owner_event="test",
        study=uuid4(),
        project=uuid4(),
        goal=uuid4(),
        grant=uuid4(),
        goal_sha256="1" * 64,
        candidate="a" * 40,
        runtime_image="sha256:" + "c" * 64,
        client="local_orca_codex_cli",
        client_version="0.174.0",
        client_sha256="d" * 64,
        account_ref="test",
        orca_account=uuid4(),
        model="gpt-6.2-sol",
        effort="medium",
        destination="existing_chatgpt_subscription",
        inputs="public_synthetic_sort_counts_and_verified_results",
        incremental_cost_limit=0,
        issued_at=now,
        not_after=now + timedelta(seconds=1800),
        window_seconds=1800,
    )
    SubscriptionApproval.model_validate(good)
    for fields in (
        dict(window_seconds=1801),
        dict(not_after=now + timedelta(seconds=1800, microseconds=1)),
        dict(not_after=now),
        dict(incremental_cost_limit=1),
        dict(destination="paid_api"),
        dict(submission_limit=3),
    ):
        with pytest.raises(ValidationError):
            SubscriptionApproval.model_validate(good | fields)
