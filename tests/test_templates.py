"""Hazır ERP şablonları: yaml şeması, SQL güvenliği, strateji parametreleri, eşleştirme."""

from __future__ import annotations

import shutil

import pytest

from hmut.config import load_config
from hmut.mapping import check_mapping, referenced_columns
from hmut.sqlguard import check_query
from hmut.validate import _sample
from hmut.workspace import init_workspace, list_templates, template_path

NAMES = [t["name"] for t in list_templates()]


def test_templates_listed_and_marked_unverified():
    assert {"generic_sql", "logo_tiger", "mikro", "netsis"} <= set(NAMES)
    assert all(t["status"] == "unverified" for t in list_templates())


@pytest.mark.parametrize("name", NAMES)
def test_template_is_valid_and_readonly(tmp_path, name):
    init_workspace(tmp_path, mode="transactions", template_dir=template_path(name))
    loaded = load_config(tmp_path)
    dialect = loaded.config.source.dialect
    for entity_name, entity in loaded.config.entities.items():
        assert check_mapping(entity_name, entity.mapping) == []
        main = check_query(_sample(loaded, entity.query_file), dialect, strategy=entity.strategy)
        assert main.ok, (name, entity_name, main.problems)
        if entity.rolling_window:
            window = check_query(_sample(loaded, entity.rolling_window.query_file), dialect)
            assert window.ok and "window_start" in window.params
        if entity.deletion_check:
            assert check_query(_sample(loaded, entity.deletion_check.query_file), dialect).ok
        if entity.balances_check_query:
            check = check_query(_sample(loaded, entity.balances_check_query), dialect)
            assert check.ok and "para_birimi" in _sample(loaded, entity.balances_check_query)
        # eşleştirmenin kullandığı kolonlar sorguda geçiyor (takma ad/kolon adı)
        sql = loaded.query(entity.query_file).lower()
        for column in referenced_columns(entity.mapping):
            assert column.lower() in sql, (name, entity_name, column)
    shutil.rmtree(tmp_path)


def test_balances_mode_workspace_has_snapshot_entities(tmp_path):
    init_workspace(tmp_path, mode="balances", dialect="mssql")
    loaded = load_config(tmp_path)
    assert {"period_balances", "open_items"} <= set(loaded.config.entities)
    assert loaded.config.entities["transactions"].enabled is False
    pb = check_query(loaded.query("queries/period_balances.sql"), "mssql")
    assert pb.ok and "period_end" in pb.params
    for name in ("period_balances", "open_items"):
        assert check_mapping(name, loaded.config.entities[name].mapping) == []
    assert "period_balances" in (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")


def test_validate_requires_period_end(tmp_path):
    from hmut.validate import validate

    init_workspace(tmp_path, mode="balances", dialect="mssql")
    q = tmp_path / "queries" / "period_balances.sql"
    q.write_text(
        q.read_text(encoding="utf-8").replace("H.TARIH <= :period_end AND ", ""), encoding="utf-8"
    )
    result = validate(load_config(tmp_path), None)
    codes = [p["code"] for p in result["entities"]["period_balances"]["problems"]]
    assert "HMUT-SQL-004" in codes and not result["ok"]


def test_service_user_is_state_owner_and_find_root_skips_unreadable(tmp_path, monkeypatch):
    import os
    import pwd

    from hmut.cli import _home_owner
    from hmut.config import find_root

    assert _home_owner(tmp_path) == pwd.getpwuid(os.getuid()).pw_name
    (tmp_path / "connector.yaml").write_text("version: 1\n", encoding="utf-8")
    locked = tmp_path / "locked"
    locked.mkdir()
    real_exists = type(tmp_path).exists

    def fake_exists(self, *a, **k):
        if self.parent == locked:
            raise PermissionError("okunamaz")
        return real_exists(self, *a, **k)

    monkeypatch.setattr(type(tmp_path), "exists", fake_exists)
    assert find_root(locked) == tmp_path


def test_system_install_detection(monkeypatch, tmp_path):
    import hmut.paths as paths

    monkeypatch.setattr(paths, "SYSTEM_HOME", tmp_path / "var-lib-hmut")
    monkeypatch.delenv("HMUT_HOME", raising=False)
    assert paths.is_system_install() is False  # klasör yok
    (tmp_path / "var-lib-hmut").mkdir()
    monkeypatch.setattr(paths, "current_user", lambda: "hmut")
    assert paths.is_system_install() is True
    assert paths.default_home() == tmp_path / "var-lib-hmut"
    monkeypatch.setenv("HMUT_HOME", str(tmp_path / "baska"))
    assert paths.is_system_install() is False
