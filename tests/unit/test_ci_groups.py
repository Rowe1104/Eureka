"""Unit tests for the WP-00 integration test group registry."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = REPO_ROOT / "tools" / "ci_groups.py"


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("eureka_ci_groups", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_real_integration_registry_maps_every_file_exactly_once() -> None:
    mod = _load_module()
    mapping = mod.validate_group_registry(REPO_ROOT)
    discovered = mod.discover_integration_test_files(REPO_ROOT)
    assert len(mapping) == len(discovered) >= 30
    assert set(mod.INTEGRATION_GROUPS.keys()) == {
        "kernel-authority",
        "storage-migration-recovery",
        "agent-execution",
        "research-evidence",
        "web-workspace",
        "system-acceptance",
    }
    assert mod.group_for_path("tests/integration/test_authority.py") == "kernel-authority"
    assert (
        mod.group_for_path("tests/integration/test_disaster_recovery.py")
        == "storage-migration-recovery"
    )
    assert mod.group_for_path("tests/integration/test_arp.py") == "agent-execution"
    assert mod.group_for_path("tests/integration/test_research.py") == "research-evidence"
    assert mod.group_for_path("tests/integration/test_web_workspace.py") == "web-workspace"
    assert mod.group_for_path("tests/integration/test_compose.py") == "system-acceptance"


def test_resolve_group_targets_returns_deterministic_files_and_rejects_unknown() -> None:
    mod = _load_module()
    web_targets = mod.resolve_group_targets(["web-workspace"], REPO_ROOT)
    assert web_targets == ("tests/integration/test_web_workspace.py",)

    combined = mod.resolve_group_targets(["web-workspace", "system-acceptance"], REPO_ROOT)
    assert combined == (
        "tests/integration/test_web_workspace.py",
        "tests/integration/test_compose.py",
    )

    with pytest.raises(ValueError, match="At least one integration group"):
        mod.resolve_group_targets([], REPO_ROOT)
    with pytest.raises(ValueError, match="Unknown integration group"):
        mod.resolve_group_targets(["nonexistent-group"], REPO_ROOT)


def test_validate_group_registry_fails_closed_on_unmapped_or_missing_file(tmp_path: Path) -> None:
    mod = _load_module()
    integ = tmp_path / "tests" / "integration"
    integ.mkdir(parents=True)
    for rel in mod.file_to_group_map():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")
    assert len(mod.validate_group_registry(tmp_path)) >= 30

    extra = integ / "test_unmapped_new_feature.py"
    extra.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="Unmapped integration test files"):
        mod.validate_group_registry(tmp_path)
    extra.unlink()

    removed = tmp_path / "tests" / "integration" / "test_compose.py"
    removed.unlink()
    with pytest.raises(ValueError, match="missing on disk"):
        mod.validate_group_registry(tmp_path)
