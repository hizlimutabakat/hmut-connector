"""Hiçbir satır sessizce kaybolmaz: eksik satır, kapsam, silme, durdurma, yeniden gönderim."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from hmut.errors import HmutError
from hmut.state import State
from hmut.sync import write_guard

from .conftest import today

HASH_STRATEGY = ("strategy: timestamp", "strategy: hash")


def approve(server):
    server.approved, server.status = True, "production"


def edit(workspace, *pairs):
    path = workspace / "connector.yaml"
    text = path.read_text(encoding="utf-8")
    for old, new in pairs:
        assert old in text, old
        text = text.replace(old, new)
    path.write_text(text, encoding="utf-8")


def use_hash(workspace):
    """Her turda tüm tabloyu okuyan, değişiklik izi gerektirmeyen yöntem."""
    import yaml

    path = workspace / "connector.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    tx = data["entities"]["transactions"]
    tx["strategy"] = "hash"
    for key in ("rolling_window", "full_refresh", "cursor"):
        tx.pop(key, None)
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    sql = workspace / "queries" / "transactions.sql"
    sql.write_text(sql.read_text(encoding="utf-8").split("WHERE")[0], encoding="utf-8")


def last_session(server):
    return list(server.sessions.values())[-1]


@pytest.mark.parametrize("attr", ["skip_ids", "reject_ids"])
def test_unaccepted_rows_are_resent_until_fixed(make_engine, erp, server, state, attr):
    approve(server)
    erp.add(1, 1, borc="10", ts="2026-01-02 10:00:00", tarih="2026-01-02")  # pencere dışında
    erp.add(2, 1, borc="20", ts="2026-01-02 10:00:00", tarih="2026-01-02")
    setattr(server, attr, {"2"})
    first = make_engine().run("transactions", dry_run=False)
    assert first.unresolved_rows == 1 and first.mode == "full_partial"
    assert state.cursor("transactions") is None  # eksik varken cursor ilerlemez
    assert any(d["record_id"] == "2" for d in state.dead_letters())
    # ERP'de hiçbir şey değişmedi; satır yine de tekrar gönderilir, kabul edilen gönderilmez
    second = make_engine().run("transactions", dry_run=False)
    assert second.mode == "delta" and second.rows_sent == 1 and second.unresolved_rows == 1
    assert "2" not in server.transactions and state.cursor("transactions") is None
    setattr(server, attr, set())
    third = make_engine().run("transactions", dry_run=False)
    assert third.unresolved_rows == 0 and set(server.transactions) == {"1", "2"}
    assert state.cursor("transactions") is not None


def test_truncated_error_list_keeps_no_hash(make_engine, erp, server, state):
    """Sunucu atladığı satırların hepsini bildirmediyse hiçbiri 'gönderildi' sayılmaz."""
    approve(server)
    for i in range(1, 11):
        erp.add(i, 1, borc="1", ts=f"2026-11-01 10:00:{i:02d}")
    server.skip_ids, server.max_session_errors = {"3", "4", "5"}, 1
    stats = make_engine().run("transactions", dry_run=False)
    assert stats.unresolved_rows == 3 and not state.has_hashes("transactions")
    server.skip_ids = set()
    make_engine().run("transactions", dry_run=False)
    assert len(server.transactions) == 10


def test_locally_invalid_row_is_declared_and_blocks_cursor(make_engine, erp, server, state):
    approve(server)
    erp.add(1, 1, borc="10", ts="2026-11-01 10:00:00")
    erp.add(2, 1, borc="5", alacak="5", ts="2026-11-01 10:00:01")  # iki taraf birden dolu
    stats = make_engine().run("transactions", dry_run=False)
    assert stats.rows_invalid == 1 and stats.unresolved_rows == 1
    assert last_session(server)["finalized"]["eksik_satir"] == 1
    assert state.cursor("transactions") is None
    assert state.get("runtime:transactions")["unresolved_rows"] == 1
    erp.update(2, ALACAK="0")
    fixed = make_engine().run("transactions", dry_run=False)
    assert fixed.unresolved_rows == 0 and "2" in server.transactions
    assert state.get("runtime:transactions")["unresolved_rows"] == 0


def test_same_id_on_different_rows_is_unresolved(make_engine, workspace, erp, server):
    approve(server)
    use_hash(workspace)
    sql = workspace / "queries" / "transactions.sql"
    sql.write_text(
        sql.read_text(encoding="utf-8").replace(
            "H.ID                                   AS HAREKET_ID", "1 AS HAREKET_ID"
        ),
        encoding="utf-8",
    )
    erp.add(1, 1, borc="10")
    erp.add(2, 1, borc="20")
    stats = make_engine().run("transactions", dry_run=False)
    assert stats.unresolved_rows == 1
    assert "Aynı kimlik" in make_engine().state.dead_letters()[0]["error"]


def test_coverage_never_claims_today(make_engine, workspace, erp, server):
    approve(server)
    edit(
        workspace,
        (
            "    batch_size: 2000\n",
            "    batch_size: 2000\n    history: {start: 2026-01-01, opening_included: true}\n",
        ),
    )
    erp.add(1, 1, borc="10", tarih=today().isoformat())
    stats = make_engine().run("transactions", dry_run=False)
    opened = last_session(server)["opened"]
    yesterday = (today() - timedelta(days=1)).isoformat()
    assert opened["kapsam_bitis"] == yesterday == stats.covered_through
    assert datetime.fromisoformat(opened["okuma_zamani"]).tzinfo is not None
    assert opened["gecmis_baslangic"] == "2026-01-01" and opened["devir_dahil"] is True


def test_every_data_request_carries_fingerprint(make_engine, erp, server):
    approve(server)
    erp.add(1, 1, borc="10")
    engine = make_engine()
    engine.run("transactions", dry_run=False)
    assert server.fingerprints and set(server.fingerprints) == {engine.loaded.fingerprint}


# --------------------------------------------------------------------------- silinen kayıt


def test_hash_strategy_cancels_deleted_row_in_same_run(make_engine, workspace, erp, server):
    approve(server)
    use_hash(workspace)
    for i in (1, 2, 3):
        erp.add(i, 1, borc="10")
    make_engine().run("transactions", dry_run=False)
    erp.delete(2)
    stats = make_engine().run("transactions", dry_run=False)
    assert stats.rows_deleted == 1 and "2" in server.inactive
    again = make_engine().run("transactions", dry_run=False)
    assert again.rows_sent == 0 and again.rows_deleted == 0  # bir kez bildirilir
    erp.add(2, 1, borc="10")  # kayıt geri geldi
    make_engine().run("transactions", dry_run=False)
    assert "2" in server.transactions


def test_unexpected_mass_deletion_is_held(make_engine, workspace, erp, server, state):
    approve(server)
    use_hash(workspace)
    for i in range(1, 201):
        erp.add(i, 1, borc="1")
    make_engine().run("transactions", dry_run=False)
    erp.conn.execute("DELETE FROM CARI_HAREKET WHERE ID > 50")
    erp.conn.commit()
    held = make_engine().run("transactions", dry_run=False)
    assert held.deletions_held == 150 and held.unresolved_rows == 150
    assert len(server.transactions) == 200  # hiçbiri pasife alınmadı
    assert last_session(server)["finalized"]["eksik_satir"] == 150
    engine = make_engine()
    engine.accept_drop = True
    assert engine.run("transactions", dry_run=False).rows_deleted == 150
    assert len(server.transactions) == 50


def test_empty_hash_read_never_deletes(make_engine, workspace, erp, server):
    approve(server)
    use_hash(workspace)
    erp.add(1, 1, borc="1")
    make_engine().run("transactions", dry_run=False)
    erp.delete(1)
    with pytest.raises(HmutError) as exc:
        make_engine().run("transactions", dry_run=False)
    assert exc.value.code == "HMUT-SYNC-002" and "1" in server.transactions


def test_invalid_row_is_not_mistaken_for_deleted(make_engine, workspace, erp, server):
    approve(server)
    use_hash(workspace)
    erp.add(1, 1, borc="1")
    erp.add(2, 1, borc="2")
    make_engine().run("transactions", dry_run=False)
    erp.update(2, TARIH=None)
    stats = make_engine().run("transactions", dry_run=False)
    assert stats.rows_invalid == 1 and stats.rows_deleted == 0 and "2" in server.transactions


def test_deletion_check_for_timestamp_strategy(make_engine, workspace, erp, server, state):
    approve(server)
    (workspace / "queries" / "ids.sql").write_text(
        "SELECT ID AS HAREKET_ID FROM CARI_HAREKET", encoding="utf-8"
    )
    edit(
        workspace,
        (
            "    batch_size: 2000\n",
            "    batch_size: 2000\n    deletion_check: {query_file: queries/ids.sql}\n",
        ),
    )
    for i in (1, 2):
        erp.add(i, 1, borc="10", ts="2026-01-02 10:00:00", tarih="2026-01-02")
    make_engine().run("transactions", dry_run=False)
    make_engine().run("transactions", dry_run=False)  # ilk kontrol: silinen yok
    erp.delete(1)
    assert make_engine().run("transactions", dry_run=False).rows_deleted == 0  # günde bir
    old = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    state.set("deletion_check:transactions", old)
    stats = make_engine().run("transactions", dry_run=False)
    assert stats.rows_deleted == 1 and "1" in server.inactive


# --------------------------------------------------------------------------- büyük ve kesilen aktarım


def test_large_transfer_with_rejects_and_crash_is_complete(make_engine, erp, server, state):
    approve(server)
    erp.conn.executemany(
        "INSERT INTO CARI_HAREKET (ID, CARI_ID, BELGE_NO, TARIH, BORC, ALACAK, IPTAL,"
        " DEGISIKLIK_ZAMANI) VALUES (?,1,?,'2026-11-01',1.25,0,0,'2026-11-01 10:00:00')",
        [(i, f"B{i}") for i in range(1, 6501)],
    )
    erp.conn.commit()
    server.reject_ids = {str(i) for i in range(1000, 1080)}
    server.chunk_error_limit = 50  # ayrıntı listesi kısa, rejected_ids tam

    class Killed(BaseException):
        pass

    calls = {"n": 0}

    def crash(_server):
        calls["n"] += 1
        if calls["n"] == 3:
            raise Killed

    server.on_chunk = crash
    with pytest.raises(Killed):  # süreç 3. parçada öldü
        make_engine().run("transactions", dry_run=False)
    assert server.transactions == {} and state.unfinished_runs("transactions")
    server.on_chunk = None
    stats = make_engine().run("transactions", dry_run=False)
    assert stats.unresolved_rows == 80 and len(server.transactions) == 6420
    server.reject_ids = set()
    stats = make_engine().run("transactions", dry_run=False)
    assert stats.rows_sent == 80 and len(server.transactions) == 6500
    assert not state.unfinished_runs("transactions")


def test_resume_of_partial_session_keeps_cursor(make_engine, erp, server, state, monkeypatch):
    approve(server)
    erp.add(1, 1, borc="10", ts="2026-01-02 10:00:00", tarih="2026-01-02")
    erp.add(2, 1, borc="20", ts="2026-01-02 10:00:00", tarih="2026-01-02")
    server.skip_ids = {"2"}
    engine = make_engine()
    monkeypatch.setattr(engine, "_wait_session", lambda sid, timeout=0: {"status": "processing"})
    assert engine.run("transactions", dry_run=False).server_status == "processing"
    stats = make_engine().run("transactions", dry_run=False)  # önce eski oturum sonuçlanır
    assert stats.mode == "delta" and stats.rows_sent == 1  # yalnızca atlanan satır
    assert state.cursor("transactions") is None


def test_future_dated_row_is_not_lost_by_full_refresh(make_engine, workspace, erp, server, state):
    approve(server)
    future = (today() + timedelta(days=20)).isoformat()
    erp.add(1, 1, borc="10", ts="2026-01-02 10:00:00", tarih="2026-01-02")
    erp.add(2, 1, borc="20", ts="2026-01-03 10:00:00", tarih=future)
    first = make_engine().run("transactions", dry_run=False)
    assert first.mode == "full" and first.rows_deferred == 1
    assert state.cursor("transactions") is None
    make_engine().run("transactions", dry_run=False)
    assert "2" in server.transactions


# --------------------------------------------------------------------------- durdurma


def test_pause_stops_running_transfer_at_next_chunk(make_engine, workspace, erp, server, state):
    approve(server)
    edit(workspace, ("batch_size: 2000", "batch_size: 50"))
    for i in range(1, 301):
        erp.add(i, 1, borc="1", ts=f"2026-11-01 10:{i % 60:02d}:00")
    engine = make_engine()
    state.set(
        "last_heartbeat", {"write_allowed": True, "_sent_fingerprint": engine.loaded.fingerprint}
    )
    engine.guard = write_guard(state, engine.loaded.fingerprint)

    def pause(srv):
        if len(last_session(srv)["chunks"]) == 2:
            state.set("paused_locally", True)

    server.on_chunk = pause
    with pytest.raises(HmutError) as exc:
        engine.run("transactions", dry_run=False)
    assert exc.value.code == "HMUT-SYNC-003"
    assert server.transactions == {} and last_session(server)["status"] == "aborted"
    assert len(last_session(server)["chunks"]) <= 3


@pytest.mark.parametrize(
    "change",
    [{"write_allowed": False}, {"_sent_fingerprint": "sha256:baska"}],
)
def test_guard_blocks_when_approval_or_config_changes(state, change):
    state.set("last_heartbeat", {"write_allowed": True, "_sent_fingerprint": "sha256:a"})
    check = write_guard(state, "sha256:a")
    check()
    state.set("last_heartbeat", {**state.get("last_heartbeat"), **change})
    with pytest.raises(HmutError):
        check()


# --------------------------------------------------------------------------- yerel durum


def test_old_credential_residue_is_scrubbed(tmp_path):
    path = tmp_path / "state.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    secret = "hmc_" + "z" * 40
    conn.execute(
        "INSERT INTO kv VALUES ('last_heartbeat', ?)",
        (f'{{"credential": {{"api_key": "{secret}"}}, "write_allowed": true}}',),
    )
    conn.execute("INSERT INTO kv VALUES ('eski', ?)", (secret * 50,))
    conn.execute("DELETE FROM kv WHERE key = 'eski'")  # silinmiş sayfada kalan iz
    conn.commit()
    conn.close()
    assert secret.encode() in path.read_bytes()
    state = State(path)
    assert state.get("last_heartbeat") == {"write_allowed": True}
    for file in tmp_path.iterdir():
        assert secret.encode() not in file.read_bytes(), file


def test_lock_of_dead_process_is_taken_over_and_live_lock_is_renewed(state):
    with state._conn() as conn:
        conn.execute("INSERT INTO locks VALUES ('transactions', '999999999:x', 99999999999)")
    with state.lock("transactions", ttl_seconds=1):
        import time

        time.sleep(1.4)  # süre doldu ama sahibi yeniliyor
        with pytest.raises(HmutError), state.lock("transactions"):
            pass
