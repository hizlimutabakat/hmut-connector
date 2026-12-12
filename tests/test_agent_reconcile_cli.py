"""Heartbeat/komutlar, kimlik yenileme, reconcile, validate/query test ve CLI uçtan uca akışı."""

from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest
from typer.testing import CliRunner

from hmut.agent import Agent
from hmut.config import load_config
from hmut.database import ConnectionInfo, Source
from hmut.reconcile import Totals, compare, source_totals
from hmut.validate import query_test, validate

from .conftest import COMPANY_ID


def _source(erp):
    return Source(ConnectionInfo(dialect="sqlite", database=str(erp.path)))


# --------------------------------------------------------------------------- agent


def test_heartbeat_reports_counts_only_and_handles_commands(workspace, state, api, server):
    server.commands = [
        {"id": "a1", "command": "sync_now", "payload": {"entity": "transactions"}},
        {"id": "a2", "command": "run_shell", "payload": {"cmd": "rm -rf /"}},
        {"id": "a3", "command": "pause", "payload": {}},
    ]
    ran: list[tuple[str, bool]] = []
    agent = Agent(
        state,
        api,
        load=lambda: load_config(workspace),
        run_entity=lambda n, dry: ran.append((n, dry)),
    )
    agent.tick()
    hb = server.heartbeats[0]
    assert hb["config_fingerprint"].startswith("sha256:")
    assert "password" not in json.dumps(hb).lower()
    assert state.get("paused_locally") is True
    # bilinmeyen komut çalıştırılmadı, failed raporlanacak
    results = {r["id"]: r["status"] for r in state.unreported_command_results()}
    assert results == {"a1": "done", "a2": "failed", "a3": "done"}
    # onay yokken manuel senkron yalnızca dry-run
    assert ran == [("transactions", True)]
    agent.heartbeat()
    sent = {r["id"]: r["status"] for r in server.heartbeats[-1]["command_results"]}
    assert sent == results
    # aynı komut tekrar gelirse ikinci kez çalışmaz
    server.commands = [{"id": "a1", "command": "sync_now", "payload": {}}]
    agent.tick()
    assert len(ran) == 1


def test_production_schedule_and_fingerprint_drift(workspace, state, api, server):
    server.approved, server.status = True, "production"
    ran: list[tuple[str, bool]] = []
    agent = Agent(
        state,
        api,
        load=lambda: load_config(workspace),
        run_entity=lambda n, dry: ran.append((n, dry)),
    )
    agent.tick()
    assert ran == [("cari_cards", False), ("transactions", False)]
    agent.tick()  # periyot dolmadı
    assert len(ran) == 2
    # yerel SQL değişti: heartbeat sonrası ayar sapması → zamanlanmış senkron çalışmaz
    q = workspace / "queries" / "transactions.sql"
    q.write_text(q.read_text(encoding="utf-8") + "\n", encoding="utf-8")  # boşluk: parmak izi aynı
    agent.heartbeat()
    q.write_text(
        q.read_text(encoding="utf-8").replace("ORDER BY", "AND 1 = 1 ORDER BY"), encoding="utf-8"
    )
    for key in ("next_run:cari_cards", "next_run:transactions"):
        state.delete(key)
    from datetime import UTC, datetime

    assert agent.due_entities(datetime.now(UTC)) == []


def test_credential_rotation_saved(workspace, state, api, server):
    saved = []
    server.rotate_to = "hmc_newkey"
    agent = Agent(state, api, load=lambda: load_config(workspace), on_new_key=saved.append)
    agent.heartbeat()
    assert saved == ["hmc_newkey"] and api.api_key == "hmc_newkey"
    agent.heartbeat()  # yeni anahtarla çalışmaya devam eder
    assert len(server.heartbeats) == 2


def test_revoked_credential_stops_agent(workspace, state, api, server):
    server.api_key = "baska"
    agent = Agent(state, api, load=lambda: load_config(workspace))
    from hmut.errors import HmutError

    with pytest.raises(HmutError) as exc:
        agent.tick()
    assert exc.value.code == "HMUT-AUTH-002"


# --------------------------------------------------------------------------- reconcile


def test_reconcile_detects_difference_with_decimal(make_engine, erp, server, workspace):
    server.approved, server.status = True, "production"
    erp.add(1, 1, borc="0.10", ts="2026-11-01 10:00:00")
    erp.add(2, 1, borc="0.20", ts="2026-11-01 10:00:01")
    erp.add(3, 2, alacak="99.99", ts="2026-11-01 10:00:02", iptal=1)
    make_engine().run("transactions", dry_run=False)
    loaded = load_config(workspace)
    src, kind = source_totals(loaded, _source(erp))
    from hmut.reconcile import target_totals

    tgt, _ = target_totals(make_engine().api)
    result = compare(src, tgt)
    assert result.ok and result.compared == 1
    assert src[("M001", "yerel", "TRY")].debit == Decimal("0.30")
    tgt[("M001", "yerel", "TRY")] = Totals(2, Decimal("0.31"), Decimal("0"))
    assert compare(src, tgt).ok  # 0,01 fark tolerans içinde (sunucu AMOUNT_TOLERANCE ile aynı)
    tgt[("M001", "yerel", "TRY")] = Totals(2, Decimal("0.32"), Decimal("0"))
    bad = compare(src, tgt)
    assert not bad.ok and bad.max_abs_difference == Decimal("0.02")
    strict = compare(src, tgt, tolerance=Decimal("0.001"))
    assert len(strict.mismatches) == 1
    summary = strict.as_dict(details=False)
    assert "mismatches" not in summary  # varsayılan çıktıda cari kodu yok


# --------------------------------------------------------------------------- validate


def test_validate_and_query_test(workspace, erp):
    erp.add(1, 1, borc="10.00", ts="2026-11-01 10:00:00")
    erp.add(2, 1, alacak="3.00", ts="2026-11-01 10:00:01")
    loaded = load_config(workspace)
    result = validate(loaded, _source(erp), mode="transactions")
    assert result["ok"], result
    assert result["database"]["writable"] is False
    stats = query_test(loaded, _source(erp), "queries/transactions.sql", "transactions", sample=2)
    assert stats["ok"] and stats["rows_valid"] == 2
    assert stats["debit_total"] == "10.00" and stats["credit_total"] == "3.00"
    sample = stats["sample_masked"][0]
    assert "*" in sample["cari_kod"] and sample.get("borc") in ("10–100", "0")
    # kolon adı yanlış → validate yakalar
    q = workspace / "queries" / "transactions.sql"
    q.write_text(
        q.read_text(encoding="utf-8").replace("AS BELGE_NO", "AS BELGE_NUMARASI"), encoding="utf-8"
    )
    broken = validate(load_config(workspace), _source(erp))
    problems = broken["entities"]["transactions"]["problems"]
    assert not broken["ok"] and problems[0]["code"] == "HMUT-MAP-002"
    q.write_text("DELETE FROM CARI_HAREKET", encoding="utf-8")
    unsafe = validate(load_config(workspace), None)
    assert unsafe["entities"]["transactions"]["problems"][0]["code"] == "HMUT-SQL-002"
    # SQLite bağlantısı salt okunur: yazma denemesi DB seviyesinde de engellenir
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    with pytest.raises(OperationalError, match="readonly"):
        with _source(erp).connection() as conn:
            conn.execute(text("DELETE FROM CARI_HAREKET"))


# --------------------------------------------------------------------------- CLI uçtan uca


def test_cli_end_to_end(tmp_path, monkeypatch, erp, server):
    import hmut.cli as cli
    from hmut.api import ApiClient

    monkeypatch.setenv("HMUT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HMUT_SECRET_BACKEND", "file")
    monkeypatch.setenv("HMUT_SERVER", "https://test.invalid")
    transport = httpx.MockTransport(server.handler)
    real = ApiClient

    def fake_client(base, key=None, **kw):
        return real(base, key, transport=transport, sleep=lambda s: None)

    monkeypatch.setattr(cli, "ApiClient", fake_client)
    monkeypatch.chdir(tmp_path)
    run = CliRunner()

    def call(*args):
        res = run.invoke(cli.app, [*args, "--json"])
        return res.exit_code, (json.loads(res.stdout) if res.stdout.strip() else {})

    code, out = call("connect", "--code", "HM-WRONG-00000")
    assert code != 0 and out["error"]["code"] == "HMUT-API-001"
    code, out = call("connect", "--code", "HM-ABCDE-23456")
    assert code == 0 and out["company_id"] == COMPANY_ID
    assert "api_key" not in json.dumps(out)
    secrets_file = tmp_path / "home" / "secrets.json"
    assert server.api_key.encode() not in secrets_file.read_bytes()  # şifreli

    code, out = call("init", "--dialect", "sqlite")
    assert code == 0
    ws = tmp_path / "hizlimutabakat-integration"
    assert (ws / "CLAUDE.md").exists() and (ws / "AGENTS.md").exists()
    assert (ws / "schemas" / "transactions.json").exists()
    assert "Hareket modu" in (ws / "CLAUDE.md").read_text(encoding="utf-8")
    monkeypatch.chdir(ws)
    yaml_text = (ws / "connector.yaml").read_text(encoding="utf-8")
    (ws / "connector.yaml").write_text(
        yaml_text.replace('"2024-01-01"', '"2026-01-01"'), encoding="utf-8"
    )

    code, out = call("validate")
    assert code == 2 and out["error"]["code"] == "HMUT-CFG-004"  # bağlantı yok
    code, out = call("db", "configure", "--dialect", "sqlite", "--database", str(erp.path))
    assert code == 0
    assert str(erp.path) not in (ws / "connector.yaml").read_text(encoding="utf-8")
    code, out = call("db", "test")
    assert code == 0 and out["writable"] is False
    code, out = call("db", "inspect", "--like", "CARI%")
    assert code == 0 and {t["name"] for t in out["tables"]} == {"CARI_KART", "CARI_HAREKET"}
    assert all("rows" not in t for t in out["tables"])

    erp.add(1, 1, borc="10.00", ts="2026-11-01 10:00:00")
    erp.add(2, 2, alacak="4.00", ts="2026-11-01 11:00:00")
    code, out = call("validate")
    assert code == 0 and out["ok"]
    code, out = call("query", "test", "queries/transactions.sql")
    assert code == 0 and out["rows_valid"] == 2

    code, out = call("approval", "request")
    assert code == 1 and "dry-run" in out["error"]["message"]
    code, out = call("sync")  # onaysız gerçek senkron
    assert code == 5 and out["error"]["code"] == "HMUT-API-002"
    code, out = call("sync", "--dry-run")
    assert code == 0 and all(r["dry_run"] for r in out["results"])
    assert server.transactions == {}
    # ERP'nin kendi bakiyesiyle karşılaştırma olmadan rapor gönderilemez
    code, out = call("approval", "request")
    assert code == 1 and out["error"]["code"] == "HMUT-REC-002"
    erp_report = tmp_path / "bakiye.csv"
    erp_report.write_text(
        "cari_kod;para_birimi;bakiye\nM001;TRY;10,00\nT001;TRY;-4,00\n", encoding="utf-8"
    )
    code, out = call("reconcile", "--erp-report", str(erp_report))
    assert code == 0 and out["independent"] is True and out["compared_accounts"] == 2
    code, out = call("approval", "request")
    assert code == 0 and server.status == "awaiting_approval"
    report = server.approval_requests[0]
    assert report["reconcile"]["independent"] and report["reconcile"]["source"] == "erp_report"
    assert report["reconcile"]["totals"]["TRY"] == {
        "erp": "6.00",
        "sent": "6.00",
        "difference": "0.00",
    }
    assert report["entities"]["transactions"]["row_count"] == 2
    assert report["entities"]["transactions"]["debit_total"] == "10.00"
    assert "M001" not in json.dumps(report)  # raporda cari/satır yok

    server.approved, server.status = True, "production"  # panelden onaylandı
    code, out = call("sync")
    assert code == 0 and set(server.transactions) == {"1", "2"}
    assert set(server.cards) == {"M001", "T001"}
    code, out = call("reconcile")
    assert code == 0 and out["ok"] and out["mismatched_accounts"] == 0
    assert out["independent"] is False and "onay" in out["note"]
    # Üretimde ERP raporuyla kontrol de fark listesini yayınlar; tolerans genişletilirse yayınlamaz
    code, out = call("reconcile", "--erp-report", str(erp_report))
    assert code == 0 and out["published"] is True
    assert server.balance_checks[-1]["karsilastirilan_hesap"] == 2
    assert server.balance_checks[-1]["farklar"] == []
    code, out = call("reconcile", "--erp-report", str(erp_report), "--tolerance", "5")
    assert code == 0 and out["published"] is None and len(server.balance_checks) == 1
    code, out = call("status")
    assert out["connected"] and out["write_allowed"] is True
    code, out = call("doctor", "--codes")
    assert "HMUT-SQL-002" in out["codes"]
    code, out = call("disconnect", "--yes")
    assert code == 0
    code, out = call("sync")
    assert out["error"]["code"] == "HMUT-AUTH-001"
