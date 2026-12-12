"""ERP bakiyesiyle tutmayan cariler listesi: ne gönderilir, ne zaman gönderilir, ne gönderilmez."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from typer.testing import CliRunner

from hmut import cli
from hmut.cli import _approval_control, _checked_control, _publish_control
from hmut.errors import EXIT_LOCKED, HmutError
from hmut.reconcile import ControlReport, ReconcileResult, Totals, compare, independent_control

from .conftest import COMPANY_ID
from .test_contract import SERVER
from .test_universal import _two_columns, build, service


def _report(source, target, **kw):
    result = compare(
        {k: Totals(1, Decimal(d), Decimal(c)) for k, (d, c) in source.items()},
        {k: Totals(1, Decimal(d), Decimal(c)) for k, (d, c) in target.items()},
        **kw,
    )
    return ControlReport("check_query", date(2026, 12, 1), result)


def _ctx(env):
    return SimpleNamespace(
        state=env.state, source=lambda loaded: env.db, identity={"company_id": COMPANY_ID}
    )


def _ready(tmp_path, name="liste"):
    env = build(tmp_path, name, _two_columns)
    service(env).heartbeat()
    env.run()
    return env


def _control(env, resync=None):
    c = _ctx(env)
    report = _checked_control(c, env.loaded, env.api, resync or env.run)
    return _publish_control(c, env.loaded, env.api, report)


def test_list_has_only_balance_differences_largest_first():
    report = _report(
        {
            ("A", "yerel", "TRY"): ("10.00", "0"),
            ("B", "acik:borc", "USD"): ("0", "500.005"),
            ("C", "yerel", "TRY"): ("50", "40"),  # net aynı, toplam farklı
            ("D", "yerel", "TRY"): ("7", "0"),
            ("E", "yerel", "TRY"): ("1.01", "0"),  # kuruş farkı sayılmaz
        },
        {
            ("A", "yerel", "TRY"): ("12.50", "0"),
            ("C", "yerel", "TRY"): ("10", "0"),
            ("D", "yerel", "TRY"): ("7", "0"),
            ("E", "yerel", "TRY"): ("1.00", "0"),
        },
    )
    data = report.balance_list()
    assert [(r["cari_kod"], r["tur"], r["erp_bakiye"], r["bakiye"]) for r in data["farklar"]] == [
        ("B", "acik_borc", "-500.00", "0.00"),
        ("A", "yerel", "10.00", "12.50"),
    ]
    assert (data["farkli_hesap"], data["yalniz_toplam_farkli"]) == (2, 1)
    assert data["karsilastirilan_hesap"] == 5 and data["kesildi"] is False
    assert set(data["farklar"][0]) == set(SERVER["entities"]["balance_differences"])


def test_list_is_cut_at_limit_and_blank_code_is_not_hidden():
    rows = {(f"C{i}", "yerel", "TRY"): (str(i), "0") for i in range(1, 6)}
    data = _report(rows, {}).balance_list(limit=2)
    assert [r["cari_kod"] for r in data["farklar"]] == ["C5", "C4"]
    assert data["kesildi"] is True and data["farkli_hesap"] == 5
    blank = _report({("", "yerel", "TRY"): ("9", "0")}, {}).balance_list()
    assert blank["farklar"] == [] and blank["farkli_hesap"] == 1 and blank["kesildi"] is True


def test_only_differences_seen_twice_are_kept():
    first = _report({("A", "yerel", "TRY"): ("1", "0"), ("B", "yerel", "TRY"): ("1", "0")}, {})
    second = _report({("B", "yerel", "TRY"): ("1", "0"), ("C", "yerel", "TRY"): ("1", "0")}, {})
    second.keep_confirmed(first)
    assert [m["cari_kod"] for m in second.result.mismatches] == ["B"]


def test_control_publishes_list_with_same_time_as_heartbeat(tmp_path):
    env = _ready(tmp_path)
    assert _control(env) is True
    assert env.server.balance_checks[-1]["farklar"] == []  # boş liste de yayınlanır
    env.conn.execute("UPDATE BAKIYE SET bakiye = 1100.25 WHERE cari_kod = 'M1'")
    env.conn.commit()
    assert _control(env) is True
    sent = env.server.balance_checks[-1]
    assert sent["company_id"] == COMPANY_ID
    assert [(r["cari_kod"], r["erp_bakiye"], r["bakiye"]) for r in sent["farklar"]] == [
        ("M1", "1100.25", "1000.25")
    ]
    assert env.server.fingerprints[-1] == env.loaded.fingerprint
    service(env).heartbeat()
    control = env.server.heartbeats[-1]["control"]
    assert control["checked_at"] == sent["kontrol_zamani"]
    assert control["mismatched_accounts"] == sent["farkli_hesap"] == 1
    # Cari kodu ve tutar yalnızca listede taşınır; yerel durumda ve heartbeat'te yoktur
    assert "M1" not in json.dumps(env.server.heartbeats)
    assert "1100.25" not in json.dumps(env.state.get("last_control"))


def test_record_entered_during_control_is_not_reported(tmp_path):
    env = _ready(tmp_path)
    env.conn.execute("INSERT INTO FIS VALUES (6,'T1','G2','FATURA','2026-03-02',0,9.90,NULL,NULL)")
    env.conn.execute("UPDATE BAKIYE SET bakiye = -100.00 WHERE cari_kod = 'T1'")
    env.conn.commit()
    _control(env)
    assert env.server.balance_checks[-1]["farklar"] == []


def test_running_sync_does_not_block_control(tmp_path):
    env = _ready(tmp_path)
    env.conn.execute("UPDATE BAKIYE SET bakiye = 0 WHERE cari_kod = 'T1'")
    env.conn.commit()

    def locked():
        raise HmutError("HMUT-SYNC-001", "çalışıyor", EXIT_LOCKED)

    assert _control(env, locked) is True
    assert len(env.server.balance_checks[-1]["farklar"]) == 1


def test_list_is_not_sent_to_old_or_unapproved_server(tmp_path):
    env = build(tmp_path, "eski", _two_columns)
    env.server.features.remove("balance_differences")
    agent = service(env)
    agent.heartbeat()
    env.run()
    assert _control(env) is None
    env.state.set("control_attempt_at", (datetime.now(UTC) - timedelta(hours=2)).isoformat())
    assert agent._control_due() is False  # eski sunucuda günlük aralık değişmez
    # Sunucu özelliği duyurunca ilk liste ertesi günü beklemez
    env.server.features.append("balance_differences")
    agent.heartbeat()
    assert agent._control_due() is True
    env.server.approved = False
    agent.heartbeat()
    assert _control(env) is None and env.server.balance_checks == []


def test_failed_publish_is_recorded_and_retried_hourly(tmp_path):
    env = _ready(tmp_path)
    env.server.fail_on_path["/api/v1/public/balance-checks"] = ["500"] * 10
    assert _control(env) is False
    assert env.state.get("last_control") and env.state.get("last_published_control") is None
    agent = service(env, reconcile=lambda: None)
    agent.heartbeat()
    env.state.set("control_attempt_at", datetime.now(UTC).isoformat())
    assert agent._control_due() is False
    env.state.set("control_attempt_at", (datetime.now(UTC) - timedelta(hours=2)).isoformat())
    assert agent._control_due() is True
    env.server.fail_on_path.clear()
    assert _control(env) is True
    assert agent._control_due() is False


def test_approval_lists_largest_differences_only_when_supported(tmp_path):
    env = build(tmp_path, "onay", _two_columns)
    env.conn.execute("UPDATE BAKIYE SET bakiye = bakiye + 5")
    env.conn.commit()
    c = _ctx(env)
    assert "differences" not in _approval_control(c, env.loaded, details=False)
    payload = _approval_control(c, env.loaded, details=True)
    assert {r["cari_kod"] for r in payload["differences"]} == {"M1", "T1", "M2"}
    assert all(r["cari_unvan"] is None for r in payload["differences"])  # cari kart sorgusu yok
    assert "M1" not in json.dumps(env.state.get("last_control"))


def test_empty_control_is_consistent(tmp_path):
    env = _ready(tmp_path)
    report = independent_control(env.loaded, env.db)
    assert report.balance_list()["farkli_hesap"] == 0
    assert (
        ControlReport("check_query", date.today(), ReconcileResult()).balance_list()["farklar"]
        == []
    )


def test_manual_reconcile_in_production_publishes_same_result(tmp_path, monkeypatch):
    env = _ready(tmp_path)
    env.conn.execute("UPDATE BAKIYE SET bakiye = 1100.25 WHERE cari_kod = 'M1'")
    env.conn.commit()
    ctx = _ctx(env)
    ctx.loaded, ctx.api = (lambda: env.loaded), (lambda: env.api)
    monkeypatch.setattr(cli, "ctx", lambda: ctx)
    result = CliRunner().invoke(cli.app, ["reconcile", "--details", "--json"])
    out = json.loads(result.stdout)
    assert result.exit_code == 8 and out["published"] is True
    sent = env.server.balance_checks[-1]
    assert out["mismatched_accounts"] == sent["farkli_hesap"] == 1
    assert out["mismatches"][0]["cari_kod"] == sent["farklar"][0]["cari_kod"] == "M1"
    assert env.state.get("last_control")["checked_at"] == sent["kontrol_zamani"]
