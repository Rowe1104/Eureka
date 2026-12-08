import importlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest


def test_research_bridge_accepts_text_and_rejects_tool_activity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(Path("tools").resolve()))
    bridge = importlib.import_module("run_sort_study")
    header = {"type": "turn.started"}
    answer = {
        "type": "item.completed",
        "item": {"type": "agent_message", "text": "arbitrary declarative answer"},
    }
    for case in (
        "command_execution",
        "mcp_tool_call",
        "collab_tool_call",
        "file_change",
        "web_search",
        "unknown",
    ):
        tool = {"type": "item.completed", "item": {"type": case}}
        with pytest.raises(ValueError, match="unexpected_research_client_activity"):
            bridge.verify_text_turn(
                b"\n".join(json.dumps(r).encode() for r in (header, tool, answer))
            )
    bridge.verify_text_turn(b"\n".join(json.dumps(r).encode() for r in (header, answer)))


@pytest.mark.parametrize(
    "case",
    [
        "covered",
        "api",
        "provider_account",
        "managed_account",
        "ordinary_denied",
        "quota_exhausted",
        "credits_enabled",
        "unlimited_credits",
        "positive_balance",
        "spend_control",
        "fallback",
        "unknown_balance",
        "unknown_spend",
        "invalid_window",
    ],
)
def test_native_subscription_uses_only_standard_included_capacity(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path("tools").resolve()))
    bridge = importlib.import_module("run_sort_study")
    client = importlib.import_module("orca_c1_client")
    monkeypatch.setenv("ORCA_CLI_COMMAND", "verified-orca")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-unusable")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://invalid.test")
    clean = client.product_env()
    assert "OPENAI_API_KEY" not in clean and "OPENAI_BASE_URL" not in clean
    window = {
        "usedPercent": 10,
        "windowDurationMins": 120,
        "resetsAt": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
    }
    bucket: dict[str, Any] = {
        "limitId": "codex",
        "planType": "prolite",
        "primary": window,
        "secondary": None,
        "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
        "rateLimitReachedType": None,
        "spendControlReached": False,
    }
    limits = {
        "rateLimitsByLimitId": {"codex": bucket},
        "accountId": "other" if case == "provider_account" else "acct",
        "ordinaryUsageAllowed": case != "ordinary_denied",
    }
    if case == "quota_exhausted":
        window["usedPercent"] = 100
    if case == "credits_enabled":
        bucket["credits"]["hasCredits"] = True
    if case == "unlimited_credits":
        bucket["credits"]["unlimited"] = True
    if case == "positive_balance":
        bucket["credits"]["balance"] = "1"
    if case == "spend_control":
        bucket["spendControlReached"] = True
    if case == "fallback":
        bucket["rateLimitReachedType"] = "credits"
    if case == "unknown_balance":
        del bucket["credits"]["balance"]
    if case == "unknown_spend":
        del bucket["spendControlReached"]
    if case == "invalid_window":
        del window["usedPercent"]

    def native(_: Path, methods: list[Any], **kwargs: Any) -> list[Any]:
        assert (
            kwargs["binary"] == "verified-codex"
            and kwargs["options"] == client.STANDARD_SUBSCRIPTION
        )
        assert [m[0] for m in methods] == ["account/read", "account/rateLimits/read"]
        return [
            {"account": {"type": "apiKey" if case == "api" else "chatgpt", "planType": "prolite"}},
            limits,
        ]

    monkeypatch.setattr(client, "metadata", native)
    monkeypatch.setattr(
        bridge,
        "execute",
        lambda _: {
            "result": {
                "activeAccountId": "managed",
                "accounts": [
                    {
                        "id": "managed",
                        "providerAccountId": "other" if case == "managed_account" else "acct",
                    }
                ],
            }
        },
    )
    command = bridge.proposal_command("verified-codex")
    assert 'service_tier="default"' in command and 'model_provider="openai"' in command
    for feature in ("fast_mode", "ultrafast_mode"):
        assert command[command.index(feature) - 1] == "--disable"
    if case != "covered":
        with pytest.raises(RuntimeError):
            bridge.subscription_snapshot("acct", tmp_path, "verified-codex")
        return
    observed = bridge.subscription_snapshot("acct", tmp_path, "verified-codex")
    assert observed["auto_reload"] is None and observed["credit_balance"] == "0"
    assert (
        observed["orca_account"] == "managed"
        and observed["source"] == "codex_account_and_rate_limits"
    )
    assert bridge.covered_interval(observed, observed)
    assert not bridge.covered_interval(
        observed, {**observed, "windows": [{**window, "resetsAt": window["resetsAt"] + 100}]}
    )
