"""Farklı ERP yapıları aynı standart veriyi üretir; bağımsız bakiye kontrolü yanlış sorguyu yakalar."""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from hmut.agent import Agent
from hmut.api import ApiClient
from hmut.config import load_config
from hmut.database import ConnectionInfo, Source
from hmut.errors import HmutError
from hmut.reconcile import independent_control, parse_report_number, read_erp_report
from hmut.state import State
from hmut.sync import SyncEngine

from .conftest import COMPANY_ID, FakeServer, today
from .test_integrity import approve

#: (id, cari, belge, tür, gün, borç, alacak, döviz, döviz borç) — sentetik
ROWS = [
    (1, "M1", "AC", "DEVIR", "2026-01-01", "500.00", "0", None, None),
    (2, "M1", "F1", "FATURA", "2026-02-01", "1200.50", "0", None, None),
    (3, "M1", "T1", "TAHSILAT", "2026-02-10", "0", "700.25", None, None),
    (4, "T1", "G1", "FATURA", "2026-03-01", "0", "90.10", None, None),
    (5, "M2", "F2", "FATURA", "2026-03-05", "4000.00", "0", "USD", "100.00"),
]
EXPECTED = {("M1", "TRY"): "1000.25", ("T1", "TRY"): "-90.10", ("M2", "TRY"): "4000.00"}


def _signed(conn):
    """ERP A: işaretli tek tutar, sayısal belge ve döviz kodları."""
    conn.execute(
        "CREATE TABLE HRK (NO INT, HESAP TEXT, EVRAK TEXT, TIP INT, GUN TEXT, TUTAR NUMERIC,"
        " DKOD INT, DTUTAR NUMERIC)"
    )
    kinds = {"DEVIR": 9, "FATURA": 1, "TAHSILAT": 2}
    for i, c, b, t, g, d, a, cur, fx in ROWS:
        net = str(Decimal(d) - Decimal(a))
        conn.execute(
            "INSERT INTO HRK VALUES (?,?,?,?,?,?,?,?)",
            (i, c, b, kinds[t], g, net, 1 if cur else 0, fx),
        )
    return {
        "sql": "SELECT NO, HESAP, EVRAK, TIP, GUN, TUTAR, DKOD, DTUTAR FROM HRK",
        "mapping": {
            "erp_kayit_id": "NO",
            "cari_kod": "HESAP",
            "belge_no": "EVRAK",
            "belge_turu": {"column": "TIP", "map": {"9": "DEVIR", "1": "FATURA", "2": "TAHSILAT"}},
            "belge_tarihi": "GUN",
            "signed_amount": {"column": "TUTAR", "positive": "borc"},
            "para_birimi": {"const": "TRY"},
            "doviz_cinsi": {"column": "DKOD", "map": {"0": None, "1": "USD"}},
            "doviz_borc": "DTUTAR",
        },
    }


def _two_columns(conn):
    """ERP B: ayrı borç/alacak kolonları, metin kodlar."""
    conn.execute(
        "CREATE TABLE FIS (ID INT, KOD TEXT, BELGE TEXT, TUR TEXT, TARIH TEXT, B NUMERIC,"
        " A NUMERIC, PB TEXT, DB NUMERIC)"
    )
    conn.executemany("INSERT INTO FIS VALUES (?,?,?,?,?,?,?,?,?)", ROWS)
    return {
        "sql": "SELECT ID, KOD, BELGE, TUR, TARIH, B, A, PB, DB FROM FIS",
        "mapping": {
            "erp_kayit_id": "ID",
            "cari_kod": "KOD",
            "belge_no": "BELGE",
            "belge_turu": "TUR",
            "belge_tarihi": "TARIH",
            "borc": "B",
            "alacak": "A",
            "para_birimi": {"const": "TRY"},
            "doviz_cinsi": "PB",
            "doviz_borc": "DB",
        },
    }


def _period_tables(conn):
    """ERP C: tablo adında firma/dönem, yön kolonu, her dönemde yeniden başlayan numara."""
    for period, rows in (("01", ROWS[:3]), ("02", ROWS[3:])):
        conn.execute(
            f"CREATE TABLE F7_{period}_LINE (REF INT, ACC TEXT, DOC TEXT, KIND TEXT, D TEXT,"
            " AMT NUMERIC, SIGN INT, CUR TEXT, FX NUMERIC)"
        )
        for n, (_, c, b, t, g, d, a, cur, fx) in enumerate(rows, start=1):
            debit = Decimal(d) > 0
            conn.execute(
                f"INSERT INTO F7_{period}_LINE VALUES (?,?,?,?,?,?,?,?,?)",
                (n, c, b, t, g, d if debit else a, 0 if debit else 1, cur, fx),
            )
    return {
        "sql": "SELECT 'F{{FIRMA}}-{{DONEM}}-' || REF AS KEYID, ACC, DOC, KIND, D,"
        " CASE WHEN SIGN = 0 THEN AMT ELSE 0 END AS DEBIT,"
        " CASE WHEN SIGN = 1 THEN AMT ELSE 0 END AS CREDIT, CUR, FX"
        " FROM F{{FIRMA}}_{{DONEM}}_LINE",
        "periods": [
            {"valid_from": "2026-01-01", "vars": {"FIRMA": "7", "DONEM": "01"}},
            {"valid_from": "2026-03-01", "vars": {"FIRMA": "7", "DONEM": "02"}},
        ],
        "mapping": {
            "erp_kayit_id": "KEYID",
            "cari_kod": "ACC",
            "belge_no": "DOC",
            "belge_turu": "KIND",
            "belge_tarihi": "D",
            "borc": "DEBIT",
            "alacak": "CREDIT",
            "para_birimi": {"const": "TRY"},
            "doviz_cinsi": "CUR",
            "doviz_borc": "FX",
        },
    }


def build(tmp_path, name, erp, *, entity=None, server=None):
    root = tmp_path / name
    (root / "queries").mkdir(parents=True)
    conn = sqlite3.connect(root / "erp.sqlite")
    spec = erp(conn)
    # ERP'nin kendi bakiye tablosu (aktarım sorgusundan bağımsız)
    conn.execute("CREATE TABLE BAKIYE (cari_kod TEXT, para_birimi TEXT, bakiye NUMERIC)")
    conn.executemany("INSERT INTO BAKIYE VALUES (?,?,?)", [(*k, v) for k, v in EXPECTED.items()])
    conn.commit()
    (root / "queries" / "t.sql").write_text(spec["sql"], encoding="utf-8")
    (root / "queries" / "b.sql").write_text(
        "SELECT cari_kod, para_birimi, bakiye FROM BAKIYE", encoding="utf-8"
    )
    source = {"dialect": "sqlite", "connection": "X"}
    if "periods" in spec:
        source["periods"] = spec["periods"]
    config = {
        "version": 1,
        "source": source,
        "entities": {
            "transactions": {
                "query_file": "queries/t.sql",
                "balances_check_query": "queries/b.sql",
                "strategy": "hash",
                "mapping": spec["mapping"],
                "history": {"start": "2026-01-01", "opening_included": True},
                **(entity or {}),
            }
        },
    }
    (root / "connector.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    server = server or FakeServer()
    approve(server)
    api = ApiClient(
        "https://test.invalid",
        server.api_key,
        transport=httpx.MockTransport(server.handler),
        sleep=lambda s: None,
    )
    loaded = load_config(root)
    db = Source(ConnectionInfo(dialect="sqlite", database=str(root / "erp.sqlite")))
    state = State(root / "state.sqlite")
    return SimpleNamespace(
        root=root,
        conn=conn,
        loaded=loaded,
        db=db,
        server=server,
        api=api,
        state=state,
        run=lambda: SyncEngine(loaded, db, api, state, company_id=COMPANY_ID).run(
            "transactions", dry_run=False
        ),
    )


ERPS = {"isaretli": _signed, "ayri_kolon": _two_columns, "donem_tablolu": _period_tables}


def _normalized(server):
    rows = []
    for r in server.transactions.values():
        row = {k: v for k, v in r.items() if k != "erp_kayit_id" and v not in (None, "0", "0.00")}
        rows.append(row)
    return sorted(rows, key=lambda r: r["belge_no"])


def test_different_erps_produce_identical_standard_data(tmp_path):
    results = {}
    for name, erp in ERPS.items():
        env = build(tmp_path, name, erp)
        stats = env.run()
        assert stats.unresolved_rows == 0 and stats.rows_sent == len(ROWS)
        report = independent_control(env.loaded, env.db)
        assert report.result.ok and report.result.compared == 3, (name, report.result.mismatches)
        results[name] = _normalized(env.server)
    first = results["isaretli"]
    assert all(r == first for r in results.values())
    assert first[0]["belge_turu"] == "DEVIR"


@pytest.mark.parametrize(
    ("label", "wrong"),
    [
        ("ters işaret", ("B, A,", "A AS B, B AS A,")),
        ("eksik satır", ("FROM FIS", "FROM FIS WHERE TUR <> 'DEVIR'")),
    ],
)
def test_independent_control_catches_wrong_query(tmp_path, label, wrong):
    env = build(tmp_path, "hatali", _two_columns)
    sql = env.root / "queries" / "t.sql"
    sql.write_text(sql.read_text(encoding="utf-8").replace(*wrong), encoding="utf-8")
    report = independent_control(load_config(env.root), env.db)
    assert not report.result.ok, label
    payload = report.payload()
    assert payload["independent"] and Decimal(payload["totals"]["TRY"]["difference"]) != 0


def test_copying_transfer_query_is_not_independent(tmp_path):
    env = build(tmp_path, "kopya", _two_columns)
    (env.root / "queries" / "b.sql").write_text(
        "-- kontrol\n" + (env.root / "queries" / "t.sql").read_text(encoding="utf-8") + " ;",
        encoding="utf-8",
    )
    with pytest.raises(HmutError) as exc:
        independent_control(load_config(env.root), env.db)
    assert exc.value.code == "HMUT-REC-002"


def test_two_companies_on_one_server_stay_separate(tmp_path):
    a = build(tmp_path, "firma-a", _two_columns)
    b = build(tmp_path, "firma-b", _two_columns)
    b.conn.execute("DELETE FROM FIS WHERE ID > 2")
    b.conn.commit()
    a.run()
    b.run()
    assert len(a.server.transactions) == 5 and len(b.server.transactions) == 2
    assert a.state.live_ids("transactions") != b.state.live_ids("transactions")


def test_erp_report_numbers_and_ambiguity(tmp_path):
    assert parse_report_number("1.234,56", None) == Decimal("1234.56")
    assert parse_report_number("1,234.56", None) == Decimal("1234.56")
    assert parse_report_number("(10,5)", None) == Decimal("-10.5")
    assert parse_report_number("1.234", "comma") == Decimal("1234")
    with pytest.raises(ValueError):
        parse_report_number("1.234", None)
    path = tmp_path / "r.csv"
    path.write_text("cari_kod;para_birimi;bakiye\nM1;TRY;1.234\n", encoding="utf-8")
    with pytest.raises(HmutError) as exc:
        read_erp_report(path)
    assert "--decimal" in exc.value.hint and "1.234" not in exc.value.message


# --------------------------------------------------------------------------- servis


def service(env, **kw):
    return Agent(env.state, env.api, load=lambda: load_config(env.root), **kw)


def test_heartbeat_continues_during_long_sync(tmp_path):
    import time

    env = build(tmp_path, "uzun", _two_columns)
    seen = {}

    def slow(name, dry):
        before = len(env.server.heartbeats)
        deadline = time.time() + 10
        while len(env.server.heartbeats) < before + 2 and time.time() < deadline:
            time.sleep(0.02)
        seen["during"] = len(env.server.heartbeats) - before
        agent.stop()

    agent = service(env, run_entity=slow)
    agent._interval = lambda: 0.05
    agent.run_forever()
    assert seen["during"] >= 2


def test_full_resync_survives_restart_and_respects_local_choice(tmp_path):
    env = build(tmp_path, "resync", _two_columns)
    env.run()
    env.server.commands = [
        {"id": "c1", "command": "full_resync", "payload": {"entity": "transactions"}}
    ]
    service(env).heartbeat()
    env.server.commands = []
    # süreç yeniden başladı: istek kalıcı
    ran = []
    service(env, run_entity=lambda n, dry: ran.append((n, dry, env.run().rows_sent))).tick()
    assert ("transactions", False, 5) in ran
    assert env.run().rows_sent == 0  # istek bir kez uygulanır


def test_server_without_data_triggers_automatic_full(tmp_path):
    env = build(tmp_path, "bos-sunucu", _two_columns)
    env.run()
    env.server.transactions.clear()
    env.server.server_has_data = {"transactions": False}
    service(env).heartbeat()
    assert env.run().rows_sent == 5 and len(env.server.transactions) == 5


def test_daily_control_result_is_reported(tmp_path):
    env = build(tmp_path, "kontrol", _two_columns)

    def control():
        report = independent_control(env.loaded, env.db)
        env.state.set("last_control", report.record(env.loaded.fingerprint))

    agent = service(env, run_entity=lambda n, dry: env.run(), reconcile=control)
    agent.heartbeat()
    agent.tick()
    agent.heartbeat()
    entity = env.server.heartbeats[-1]["entities"]["transactions"]
    control_sent = env.server.heartbeats[-1]["control"]
    assert control_sent["source"] == "check_query"
    assert control_sent["mismatched_accounts"] == 0
    assert entity["unresolved_rows"] == 0 and entity["covered_through"] < today().isoformat()
    assert "M1" not in json.dumps(env.server.heartbeats)  # cari kodu taşınmaz


# --------------------------------------------------------------------------- komut satırı


def test_instances_have_separate_homes(tmp_path, monkeypatch):
    from hmut import paths
    from hmut.cli import _take_instance

    monkeypatch.setenv("HMUT_HOME", str(tmp_path))
    monkeypatch.setenv("HMUT_INSTANCE", "x")
    assert _take_instance(["sync", "--instance", "firma2", "--json"]) == ["sync", "--json"]
    assert paths.default_home() == tmp_path / "instances" / "firma2"
    assert paths.service_name() == "hmut-firma2"
    for bad in ("../x", "A B", ""):
        with pytest.raises(SystemExit):
            _take_instance(["--instance", bad, "status"])
    # servis birimi örnek klasörünü HMUT_HOME olarak verir
    monkeypatch.delenv("HMUT_INSTANCE")
    monkeypatch.setenv("HMUT_HOME", str(tmp_path / "instances" / "firma2"))
    assert paths.instance_name() == "firma2"


@pytest.fixture
def cli(tmp_path, monkeypatch):
    import hmut.cli as module

    server = FakeServer()
    monkeypatch.setenv("HMUT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HMUT_SECRET_BACKEND", "file")
    monkeypatch.setenv("HMUT_SERVER", "https://test.invalid")
    real = ApiClient
    monkeypatch.setattr(
        module,
        "ApiClient",
        lambda base, key=None, **kw: real(
            base, key, transport=httpx.MockTransport(server.handler), sleep=lambda s: None
        ),
    )

    def call(*args):
        res = CliRunner().invoke(module.app, [*args, "--json"])
        return res.exit_code, (json.loads(res.stdout) if res.stdout.strip() else {})

    return SimpleNamespace(call=call, server=server)


def _connected(cli, tmp_path, monkeypatch, erp=_two_columns):
    env = build(tmp_path, "ws", erp)
    monkeypatch.chdir(env.root)
    assert cli.call("connect", "--code", "HM-ABCDE-23456")[0] == 0
    code, out = cli.call(
        "db", "configure", "--alias", "X", "--dialect", "sqlite", "--database",
        str(env.root / "erp.sqlite"),
    )  # fmt: skip
    assert code == 0, out
    return env


def test_approval_uses_fresh_check_query(cli, tmp_path, monkeypatch):
    env = _connected(cli, tmp_path, monkeypatch)
    cli.server.mode = "transactions"
    assert cli.call("sync", "--dry-run")[0] == 0
    code, out = cli.call("approval", "request")
    assert code == 0, out
    sent = cli.server.approval_requests[-1]["reconcile"]
    assert sent["source"] == "check_query" and sent["mismatched_accounts"] == 0
    assert sent["as_of"] == today().isoformat()
    # ERP bakiyesi artık farklı: rapor eski sonucu değil yeni farkı taşır
    env.conn.execute("UPDATE BAKIYE SET bakiye = bakiye + 5 WHERE cari_kod = 'M1'")
    env.conn.commit()
    cli.call("approval", "request")
    assert cli.server.approval_requests[-1]["reconcile"]["mismatched_accounts"] == 1


def test_approval_fields_for_older_server(cli, tmp_path, monkeypatch):
    cli.server.features = ["gzip"]
    _connected(cli, tmp_path, monkeypatch)
    cli.call("sync", "--dry-run")
    assert cli.call("approval", "request")[0] == 0
    assert set(cli.server.approval_requests[-1]["reconcile"]) == {
        "compared_accounts",
        "mismatched_accounts",
        "max_abs_difference",
        "tolerance",
    }


def test_changing_database_changes_fingerprint(cli, tmp_path, monkeypatch):
    env = _connected(cli, tmp_path, monkeypatch)
    before = cli.call("status")[1]["config_fingerprint"]
    other = env.root / "baska.sqlite"
    other.write_bytes((env.root / "erp.sqlite").read_bytes())
    cli.call("db", "configure", "--alias", "X", "--dialect", "sqlite", "--database", str(other))
    assert cli.call("status")[1]["config_fingerprint"] != before


def test_reconnect_clears_local_pause_and_requests_full(cli, tmp_path, monkeypatch):
    _connected(cli, tmp_path, monkeypatch)
    state = State(tmp_path / "home" / "state.sqlite")
    state.set("paused_locally", True)
    state.set("identity", {**state.get("identity"), "connector_id": "eski"})
    run = state.start_run("transactions", "delta", False)
    state.stage_hashes(run["id"], "transactions", [("1", "h")])
    state.complete_run(run["id"], "transactions", cursor=None, stats={})
    assert cli.call("connect", "--code", "HM-ABCDE-23456")[0] == 0
    assert state.get("paused_locally") is False
    assert state.full_requested("transactions")  # yeni bağlayıcı baştan gönderir


def test_control_date_uses_same_cutoff_on_both_sides(tmp_path):
    env = build(tmp_path, "tarih", _two_columns)
    (env.root / "queries" / "b.sql").write_text(
        "SELECT KOD AS cari_kod, 'TRY' AS para_birimi, SUM(B) - SUM(A) AS bakiye FROM FIS"
        " WHERE TARIH <= :period_end GROUP BY KOD",
        encoding="utf-8",
    )
    report = independent_control(load_config(env.root), env.db, as_of=date(2026, 2, 5))
    assert report.result.ok and report.result.compared == 1
    assert report.payload()["totals"]["TRY"]["erp"] == "1700.50"
