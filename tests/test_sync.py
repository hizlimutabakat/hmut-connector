"""Senkron motoru senaryoları (sentetik ERP + sahte sunucu)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from hmut.errors import HmutError


def approve(server):
    server.approved = True
    server.status = "production"


def seed(erp):
    erp.add(1, 1, borc="100.10", ts="2026-11-01 10:00:00")
    erp.add(2, 1, alacak="40.05", ts="2026-11-01 10:00:00")  # aynı zaman damgası
    erp.add(3, 2, alacak="7.5", ts="2026-11-02 09:00:00", doviz="USD", doviz_borc=None)


def test_dry_run_writes_nothing_and_keeps_cursor(make_engine, erp, server, state):
    seed(erp)
    stats = make_engine().run("transactions", dry_run=True)
    assert stats.server_status == "validated"
    assert stats.rows_sent == 3
    assert server.transactions == {}
    assert state.cursor("transactions") is None


def test_unapproved_real_sync_rejected(make_engine, erp, server):
    seed(erp)
    with pytest.raises(HmutError) as exc:
        make_engine().run("transactions", dry_run=False)
    assert exc.value.code == "HMUT-API-002"
    assert server.transactions == {}


def test_initial_full_then_incremental_with_timestamp_collision(make_engine, erp, server, state):
    approve(server)
    seed(erp)
    engine = make_engine()
    first = engine.run("transactions", dry_run=False)
    assert first.mode == "full"  # ilk çalışma tam yenileme
    assert set(server.transactions) == {"1", "2", "3"}
    assert first.debit_total == Decimal("100.10")
    assert first.credit_total == Decimal("47.55")
    cursor = state.cursor("transactions")
    assert cursor["ts"].startswith("2026-11-02T09:00") and cursor["id"] == 3

    # Aynı zaman damgasıyla yeni kayıt (bileşik cursor/lookback ile kaçmamalı) + değişmeyenler
    erp.add(4, 2, borc="1.00", ts="2026-11-02 09:00:00")
    second = make_engine().run("transactions", dry_run=False)
    assert second.mode == "delta"
    assert "4" in server.transactions
    assert second.rows_sent == 1 and second.rows_new == 1
    assert second.rows_unchanged >= 1  # lookback penceresindeki 3 numara tekrar gönderilmedi


def test_updated_historical_record_and_cancel(make_engine, erp, server):
    approve(server)
    seed(erp)
    make_engine().run("transactions", dry_run=False)
    # Geçmiş tarihli kayıt değişti ama ERP zaman damgasını güncellemedi → rolling window yakalar
    erp.update(1, BORC="120.10")
    erp.update(2, IPTAL=1, DEGISIKLIK_ZAMANI="2026-11-03 08:00:00")
    stats = make_engine().run("transactions", dry_run=False)
    assert server.transactions["1"]["borc"] == "120.10"
    assert "2" not in server.transactions and "2" in server.inactive
    assert stats.rows_cancelled == 1
    assert stats.rows_changed == 2


def test_deleted_record_detected_only_by_full_refresh(make_engine, erp, server, state):
    approve(server)
    seed(erp)
    make_engine().run("transactions", dry_run=False)
    erp.delete(3)
    make_engine().run("transactions", dry_run=False)  # delta: silme görülmez
    assert "3" in server.transactions
    make_engine().run("transactions", dry_run=False, force_full=True)
    assert "3" not in server.transactions


def test_empty_full_refresh_never_deactivates(make_engine, erp, server):
    approve(server)
    seed(erp)
    make_engine().run("transactions", dry_run=False)
    for hid in (1, 2, 3):
        erp.delete(hid)
    with pytest.raises(HmutError) as exc:
        make_engine().run("transactions", dry_run=False, force_full=True)
    assert exc.value.code == "HMUT-SYNC-002"
    assert set(server.transactions) == {"1", "2", "3"}


def test_retry_after_5xx_and_429_does_not_duplicate(make_engine, erp, server):
    approve(server)
    seed(erp)
    server.fail_on_path["/api/v1/public/cari-transactions/sessions/"] = ["500", "429", "network"]
    stats = make_engine().run("transactions", dry_run=False)
    assert stats.server_status == "completed"
    assert len(server.transactions) == 3
    assert len(server.sessions) == 1  # aynı oturum, tekrar çift oturum açmadı


def test_network_outage_keeps_run_and_resumes(make_engine, erp, server, state):
    approve(server)
    seed(erp)
    make_engine().run("transactions", dry_run=False)
    erp.add(5, 1, borc="5.00", ts="2026-11-05 10:00:00")
    before = state.cursor("transactions")
    server.fail_on_path["/api/v1/public/cari-transactions/sessions/"] = ["network"] * 6
    with pytest.raises(HmutError) as exc:
        make_engine().run("transactions", dry_run=False)
    assert exc.value.code == "HMUT-NET-001"
    assert state.cursor("transactions") == before  # cursor ilerlemedi
    assert state.unfinished_runs("transactions")
    # Bağlantı geri geldi; yeniden başlatma sonrası (yeni motor) yarım oturum iptal edilip
    # aynı cursor'dan tekrar okunur
    stats = make_engine().run("transactions", dry_run=False)
    assert "5" in server.transactions
    assert stats.server_status == "completed"
    assert not state.unfinished_runs("transactions")
    aborted = [s for s in server.sessions.values() if s["status"] == "aborted"]
    assert len(aborted) == 1


def test_server_still_processing_then_resume_commits_cursor(
    make_engine, erp, server, state, monkeypatch
):
    approve(server)
    seed(erp)
    server.processing_polls = 10_000  # sunucu çok uzun işliyor
    engine = make_engine()
    monkeypatch.setattr(engine, "_wait_session", lambda sid, timeout=0: {"status": "processing"})
    stats = engine.run("transactions", dry_run=False)
    assert stats.server_status == "processing"
    assert state.cursor("transactions") is None
    server.processing_polls = 0
    make_engine().run("transactions", dry_run=False)
    assert state.cursor("transactions") is not None
    assert len(server.transactions) == 3


def test_partial_rejects_go_to_dead_letters_and_retry_later(make_engine, erp, server, state):
    approve(server)
    seed(erp)
    server.reject_ids = {"2"}
    stats = make_engine().run("transactions", dry_run=False)
    assert stats.rows_rejected == 1
    assert "2" not in server.transactions and "1" in server.transactions
    letters = state.dead_letters()
    assert any(d["record_id"] == "2" for d in letters)
    assert all("40.05" not in str(d) for d in letters)  # değer saklanmaz
    server.reject_ids = set()
    make_engine().run("transactions", dry_run=False)  # hash kaydedilmediği için yeniden gider
    assert "2" in server.transactions


def test_high_reject_ratio_aborts_without_writing(make_engine, erp, server, state):
    approve(server)
    for i in range(1, 80):
        erp.add(i, 1, borc="1.00", ts=f"2026-11-01 10:{i % 60:02d}:00")
    server.reject_ids = {str(i) for i in range(1, 70)}
    with pytest.raises(HmutError) as exc:
        make_engine().run("transactions", dry_run=False)
    assert exc.value.code == "HMUT-VAL-001"
    assert server.transactions == {}
    assert any(s["status"] == "aborted" for s in server.sessions.values())


def test_concurrent_sync_prevented(make_engine, erp, server, state):
    approve(server)
    seed(erp)
    with state.lock("transactions"):
        with pytest.raises(HmutError) as exc:
            make_engine().run("transactions", dry_run=False)
    assert exc.value.code == "HMUT-SYNC-001"


def test_currency_precision_decimal(make_engine, erp, server):
    approve(server)
    erp.add(1, 1, borc="0.1", ts="2026-11-01 10:00:00")
    erp.add(2, 1, borc="0.2", ts="2026-11-01 10:00:01")
    erp.add(3, 1, borc="12345678901234.56", ts="2026-11-01 10:00:02")
    stats = make_engine().run("transactions", dry_run=False)
    assert stats.debit_total == Decimal("12345678901234.86")
    assert server.transactions["1"]["borc"] == "0.10"


def test_cari_cards_hash_strategy(make_engine, erp, server):
    approve(server)
    engine = make_engine()
    first = engine.run("cari_cards", dry_run=False)
    assert first.rows_sent == 2 and set(server.cards) == {"M001", "T001"}
    again = make_engine().run("cari_cards", dry_run=False)
    assert again.rows_sent == 0 and again.rows_unchanged == 2
    erp.conn.execute("UPDATE CARI_KART SET UNVAN = 'Yeni Ünvan' WHERE ID = 2")
    erp.conn.commit()
    changed = make_engine().run("cari_cards", dry_run=False)
    assert changed.rows_sent == 1 and changed.rows_changed == 1
    assert server.cards["T001"]["cari_tipi"] == "tedarikci"


def test_cari_cards_dry_run_is_local_only(make_engine, server):
    stats = make_engine().run("cari_cards", dry_run=True)
    assert stats.rows_sent == 2
    assert server.cards == {}
    assert not any(p.endswith("cari-balance-sync") for _, p in server.calls)


# --------------------------------------------------------------------------- Bakiye + Açık Kalem modu


BALANCE_YAML = """
  period_balances:
    query_file: queries/period_balances.sql
    strategy: full
    periods_back: 1
    mapping:
      cari_kod: KOD
      tutar: BAKIYE
      para_birimi: DOVIZ
  open_items:
    query_file: queries/open_items.sql
    strategy: full
    directions: [alacak, borc]
    mapping:
      yon: {column: YON, map: {"A": alacak, "B": borc}}
      cari_kod: KOD
      belge_no: BELGE
      vade_tarihi: VADE
      tutar: KALAN
      para_birimi: {const: TRY}
"""


@pytest.fixture
def balance_ws(workspace, erp):
    erp.conn.executescript("""
        CREATE TABLE ACIK_KALEM (KOD TEXT, YON TEXT, BELGE TEXT, VADE TEXT, KALAN NUMERIC);
        INSERT INTO ACIK_KALEM VALUES ('M001','A','F1','2026-12-10','100.00'),
                                      ('T001','B','G7','2026-12-15','40.00');
        """)
    erp.conn.commit()
    (workspace / "queries" / "period_balances.sql").write_text(
        "SELECT C.KOD AS KOD, 'TRY' AS DOVIZ,\n"
        "  CAST(SUM(H.BORC) - SUM(H.ALACAK) AS DECIMAL(18,2)) AS BAKIYE\n"
        "FROM CARI_HAREKET H JOIN CARI_KART C ON C.ID = H.CARI_ID\n"
        "WHERE H.TARIH <= :period_end AND H.IPTAL = 0 GROUP BY C.KOD",
        encoding="utf-8",
    )
    (workspace / "queries" / "open_items.sql").write_text(
        "SELECT KOD, YON, BELGE, VADE, KALAN FROM ACIK_KALEM", encoding="utf-8"
    )
    text = (workspace / "connector.yaml").read_text(encoding="utf-8")
    (workspace / "connector.yaml").write_text(text + BALANCE_YAML, encoding="utf-8")
    return workspace


def test_period_balances_snapshot_and_unchanged_skip(balance_ws, make_engine, erp, server):
    approve(server)
    erp.add(1, 1, borc="100.00", tarih="2026-10-05")
    erp.add(2, 2, alacak="30.00", tarih="2026-10-06")
    stats = make_engine().run("period_balances", dry_run=False)
    assert stats.rows_sent >= 2 and stats.chunks >= 1
    months = sorted(server.balances)
    latest = server.balances[months[-1]]
    assert latest["M001"]["bakiye"][0]["tutar"] == "100.00"
    assert latest["T001"]["bakiye"][0]["tutar"] == "-30.00"
    again = make_engine().run("period_balances", dry_run=False)
    assert again.rows_sent == 0 and again.rows_unchanged >= 2


def test_period_balances_never_finalizes_empty(balance_ws, make_engine, server):
    approve(server)
    stats = make_engine().run("period_balances", dry_run=False)  # ERP'de hareket yok
    assert stats.rows_sent == 0
    assert server.balances == {}
    assert any("gönderilmedi" in w for w in stats.warnings)


def test_open_items_full_list_and_safety(balance_ws, make_engine, erp, server):
    approve(server)
    stats = make_engine().run("open_items", dry_run=False)
    assert stats.rows_sent == 2
    assert [i["belge_no"] for i in server.open_items["alacak"]] == ["F1"]
    assert [i["belge_no"] for i in server.open_items["borc"]] == ["G7"]
    assert make_engine().run("open_items", dry_run=False).rows_sent == 0  # değişmedi
    erp.conn.execute("DELETE FROM ACIK_KALEM WHERE YON = 'A'")
    erp.conn.commit()
    with pytest.raises(HmutError) as exc:
        make_engine().run("open_items", dry_run=False)
    assert exc.value.code == "HMUT-SYNC-002"
    assert [i["belge_no"] for i in server.open_items["alacak"]] == ["F1"]  # korundu


def test_large_bodies_are_gzipped_when_server_supports(make_engine, erp, server, api):
    approve(server)
    for i in range(1, 400):
        erp.add(i, 1, borc="1.00", ts=f"2026-11-01 10:{i % 60:02d}:{i % 60:02d}")
    api.gzip = True
    make_engine().run("transactions", dry_run=False)
    assert server.gzip_requests >= 1
    assert len(server.transactions) == 399
