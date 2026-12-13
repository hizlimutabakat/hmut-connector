"""`hmut menu`: durum özeti, sıradaki adım ve seçimlerin gerçek komutlara bağlanması."""

from __future__ import annotations

import io
from dataclasses import replace

import pytest
import typer
from typer.testing import CliRunner

import hmut.cli as cli
from hmut import menu
from hmut.menu import ITEMS, Overview, next_step, overview, run_menu

READY = Overview(
    paired=True, status="test", connection=True, dry_run=True, control=True, service="missing"
)


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setenv("HMUT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HMUT_SECRET_BACKEND", "file")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(menu, "service_state", lambda: None)
    return cli.ctx()


@pytest.fixture
def answer(monkeypatch):
    """Sırayla verilen yanıtları yazar; yanıt biterse Ctrl+D gibi davranır."""

    def _answer(*lines):
        monkeypatch.setattr("sys.stdin", io.StringIO("".join(f"{x}\n" for x in lines)))

    return _answer


def number(key: str) -> str:
    return str([i.key for i in ITEMS].index(key) + 1)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"paired": False}, "connect"),
        ({"status": "revoked"}, "connect"),
        ({"config_error": "HMUT-CFG-001"}, "init"),
        ({"config_error": "HMUT-CFG-002"}, "validate"),
        ({"connection": False}, "db-configure"),
        ({"dry_run": False}, "dry-run"),
        ({"control": False}, "reconcile"),
        ({}, "approval"),
        ({"status": "awaiting_approval"}, "doctor"),
        ({"write_allowed": True}, "service-install"),
        ({"write_allowed": True, "service": "stopped"}, "service-start"),
        ({"write_allowed": True, "service": "active"}, None),
        ({"write_allowed": True, "paused": True}, None),
    ],
)
def test_next_step(changes, expected):
    assert next_step(replace(READY, **changes))[0] == expected


def test_every_item_is_a_real_command():
    root = typer.main.get_command(cli.app)
    assert len({i.key for i in ITEMS}) == len(ITEMS)
    for item in ITEMS:
        node = root
        for part in item.args:
            if part.startswith("--"):
                assert any(part in p.opts for p in node.params), item
            else:
                node = node.commands[part]


def test_overview_follows_configuration_changes(c, workspace, monkeypatch):
    assert next_step(overview(c))[0] == "connect"
    c.state.set("identity", {"connector_id": "x", "company_name": "Acme", "status": "test"})
    assert next_step(overview(c))[0] == "init"
    c.state.set("workspace", str(workspace))
    alias = c.loaded().config.source.connection
    assert next_step(overview(c))[0] == "db-configure"
    c.secrets.set_connection(alias, {"dialect": "sqlite", "database": "erp.sqlite"})
    assert next_step(overview(c))[0] == "dry-run"

    fingerprint = c.loaded().fingerprint
    c.state.set("last_heartbeat", {"write_allowed": True, "_sent_fingerprint": fingerprint})
    assert overview(c).write_allowed is True
    c.state.set("last_heartbeat", {"write_allowed": True, "_sent_fingerprint": "eski"})
    assert overview(c).write_allowed is False  # onay eski ayarlar içindi


def test_runs_choice_then_returns_to_menu(c, answer, capsys):
    calls = []
    answer("99", "abc", number("doctor"), "", "0")
    run_menu(c, calls.append)
    out = capsys.readouterr().out
    assert calls == [["doctor"]]
    assert "$ hmut doctor" in out and out.count("Sıradaki adım") == 2


def test_root_command_is_shown_not_run(c, answer, capsys, monkeypatch):
    monkeypatch.setattr(menu.os, "geteuid", lambda: 1000)
    monkeypatch.setenv("HMUT_INSTANCE", "ikinci")
    calls = []
    answer(number("service-install"), "", "0")
    run_menu(c, calls.append)
    assert calls == []
    assert "sudo hmut service install --instance ikinci" in capsys.readouterr().out


def test_cancelled_command_returns_to_menu(c, answer, capsys):
    def cancel(args):
        raise typer.Abort()

    answer(number("sync"), "", "0")
    run_menu(c, cancel)
    out = capsys.readouterr().out
    assert "Vazgeçildi." in out and out.count("Sıradaki adım") == 2


def test_extra_questions(c, answer):
    calls = []
    c.state.set("identity", {"connector_id": "x", "company_name": "Acme"})
    answer(number("connect"), "n", number("init"), "1", "", number("init"), "0", "0")
    run_menu(c, calls.append)
    assert len(calls) == 1 and calls[0][:2] == ["init", "--template"]


def test_end_of_input_exits(c, answer):
    answer()
    run_menu(c, lambda args: None)


def test_menu_needs_terminal(c):
    res = CliRunner().invoke(cli.app, ["menu"], input="1\n")
    assert res.exit_code == 2 and "HMUT-CFG-007" in res.output


def test_command_failure_does_not_close_menu(c, answer, capsys):
    """Gerçek komut hata koduyla biter; menü açık kalır."""
    command = typer.main.get_command(cli.app)
    answer(number("sync"), "", "0")
    run_menu(c, lambda args: command.main(args=args, prog_name="hmut", standalone_mode=False))
    captured = capsys.readouterr()
    assert "Hata [" in captured.err and captured.out.count("Sıradaki adım") == 2
