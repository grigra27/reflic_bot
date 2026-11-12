import json

import pytest

from deploy import rename_runtime


@pytest.mark.parametrize("name", ["previous-bot", "previous_bot", "a"])
def test_legacy_project_name_accepts_safe_directory_components(name):
    assert rename_runtime.validate_legacy_name(name) == name


@pytest.mark.parametrize("name", ["", "reflic_bot", "../other", "/opt/other", "a/b", "x;id", "-name", "AName", "name.with.dot", "a" * 64])
def test_legacy_project_name_rejects_path_traversal_and_shell_syntax(name):
    with pytest.raises(ValueError):
        rename_runtime.validate_legacy_name(name)


@pytest.mark.parametrize("phase", ["migrated", "verified", "complete"])
def test_repeated_migration_never_stops_an_already_moved_service(tmp_path, monkeypatch, phase):
    old = tmp_path / "old"
    new = tmp_path / "new"
    new.mkdir()
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"phase": phase}))
    monkeypatch.setattr(rename_runtime, "OLD_DIR", old)
    monkeypatch.setattr(rename_runtime, "NEW_DIR", new)
    monkeypatch.setattr(rename_runtime, "PLAN", plan)

    def forbidden():
        raise AssertionError("An already moved service must not be restarted")

    monkeypatch.setattr(rename_runtime, "prepare", forbidden)
    monkeypatch.setattr(rename_runtime, "cutover", forbidden)
    rename_runtime.ensure_migrated()


def test_ambiguous_directories_fail_before_any_server_change(tmp_path, monkeypatch):
    old = tmp_path / "old"
    new = tmp_path / "new"
    old.mkdir()
    new.mkdir()
    monkeypatch.setattr(rename_runtime, "OLD_DIR", old)
    monkeypatch.setattr(rename_runtime, "NEW_DIR", new)
    with pytest.raises(RuntimeError, match="Ambiguous"):
        rename_runtime.ensure_migrated()
