"""Dönem bakiyesi ve açık kalem tam görüntüsü: ya hep ya hiç."""

from __future__ import annotations

import pytest

from hmut.errors import HmutError

from .conftest import today
from .test_integrity import approve
from .test_sync import balance_ws  # noqa: F401 - fixture


@pytest.fixture
def ready(balance_ws, server, state):  # noqa: F811
    approve(server)
    state.set("last_heartbeat", {"features": server.features, "write_allowed": True})
    return balance_ws


def edit_yaml(ws, old, new):
    path = ws / "connector.yaml"
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def many_balances(erp, count):
    erp.conn.executemany(
        "INSERT INTO CARI_KART (ID, KOD, UNVAN) VALUES (?,?,'Sentetik')",
        [(i, f"C{i:05d}") for i in range(10, 10 + count)],
    )
    erp.conn.executemany(
        "INSERT INTO CARI_HAREKET (ID, CARI_ID, TARIH, BORC, ALACAK, IPTAL)"
        " VALUES (?,?,'2026-01-05',10,0,0)",
        [(i, i) for i in range(10, 10 + count)],
    )
    erp.conn.commit()


def test_balances_are_published_in_parts_with_value_date(ready, make_engine, erp, server):
    many_balances(erp, 4500)
    stats = make_engine().run("period_balances", dry_run=False)
    month = today().strftime("%Y-%m")
    assert len(server.balances[month]) == 4500
    snap = next(s for s in server.snapshots.values() if s["open"]["donem"] == month)
    assert len(snap["parts"]) == 3 and snap["open"]["deger_tarihi"] == today().isoformat()
    assert stats.rows_sent >= 4500


def test_interrupted_snapshot_leaves_published_balances_untouched(
    ready, make_engine, erp, server, api
):
    many_balances(erp, 10_000)
    edit_yaml(ready, "periods_back: 1", "periods_back: 0")
    make_engine().run("period_balances", dry_run=False)
    before = dict(server.balances)
    erp.conn.execute("UPDATE CARI_HAREKET SET BORC = 99")
    erp.conn.commit()
    original = api.put_snapshot_part

    def fail_at_60_percent(snapshot_id, seq, items):
        if seq == 4:
            raise HmutError("HMUT-NET-001", "kesinti", 6)
        return original(snapshot_id, seq, items)

    api.put_snapshot_part = fail_at_60_percent
    with pytest.raises(HmutError):
        make_engine().run("period_balances", dry_run=False)
    assert server.balances == before
    api.put_snapshot_part = original
    make_engine().run("period_balances", dry_run=False)
    latest = server.balances[today().strftime("%Y-%m")]
    assert len(latest) == 10_000
    assert {b["tutar"] for c in latest.values() for b in c["bakiye"]} == {"99.00"}


def test_invalid_row_prevents_publishing(ready, make_engine, erp, server, state):
    make_engine().run("open_items", dry_run=False)
    erp.conn.execute("INSERT INTO ACIK_KALEM VALUES ('M001','A','F9',NULL,'50')")  # vadesiz alacak
    erp.conn.commit()
    with pytest.raises(HmutError) as exc:
        make_engine().run("open_items", dry_run=False)
    assert exc.value.code == "HMUT-SYNC-004" and "Önceki veri" in exc.value.message
    assert [i["belge_no"] for i in server.open_items["alacak"]] == ["F1"]
    assert state.get("runtime:open_items")["state"] == "error"
    assert state.get("runtime:open_items")["unresolved_rows"] == 1


def test_zero_open_items_need_explicit_declaration(ready, make_engine, erp, server):
    make_engine().run("open_items", dry_run=False)
    erp.conn.execute("DELETE FROM ACIK_KALEM WHERE YON = 'A'")
    erp.conn.commit()
    with pytest.raises(HmutError) as exc:
        make_engine().run("open_items", dry_run=False)
    assert "empty_is_valid" in exc.value.hint
    assert server.open_items["alacak"]  # beyansız boş liste hiçbir şeyi silmez
    edit_yaml(
        ready,
        "    directions: [alacak, borc]",
        "    empty_is_valid: true\n    directions: [alacak, borc]",
    )
    make_engine().run("open_items", dry_run=False)
    assert server.open_items["alacak"] == []
    assert [i["belge_no"] for i in server.open_items["borc"]] == ["G7"]  # diğer yön aynen
    erp.conn.execute("DELETE FROM ACIK_KALEM")
    erp.conn.commit()
    make_engine().run("open_items", dry_run=False)
    assert server.open_items == {"alacak": [], "borc": []}


def test_big_drop_needs_confirmation(ready, make_engine, erp, server):
    erp.conn.executemany(
        "INSERT INTO ACIK_KALEM VALUES ('M001','A',?,'2026-12-10','1')",
        [(f"X{i}",) for i in range(200)],
    )
    erp.conn.commit()
    make_engine().run("open_items", dry_run=False)
    erp.conn.execute("DELETE FROM ACIK_KALEM WHERE BELGE LIKE 'X%'")
    erp.conn.commit()
    with pytest.raises(HmutError) as exc:
        make_engine().run("open_items", dry_run=False)
    assert "--accept-drop" in exc.value.hint and len(server.open_items["alacak"]) == 201
    engine = make_engine()
    engine.accept_drop = True
    engine.run("open_items", dry_run=False)
    assert len(server.open_items["alacak"]) == 1


def test_installments_of_same_document_stay_separate(ready, make_engine, erp, server):
    erp.conn.executescript("""
        ALTER TABLE ACIK_KALEM ADD COLUMN TAKSIT TEXT;
        DELETE FROM ACIK_KALEM WHERE YON = 'A';
        INSERT INTO ACIK_KALEM VALUES ('M001','A','F5','2026-12-10','60','F5/1'),
                                      ('M001','A','F5','2026-12-10','40','F5/2');
        """)
    sql = ready / "queries" / "open_items.sql"
    sql.write_text("SELECT KOD, YON, BELGE, VADE, KALAN, TAKSIT FROM ACIK_KALEM", encoding="utf-8")
    edit_yaml(ready, "      belge_no: BELGE\n", "      belge_no: BELGE\n      kalem_id: TAKSIT\n")
    make_engine().run("open_items", dry_run=False)
    assert [(i["kalem_id"], i["tutar"]) for i in server.open_items["alacak"]] == [
        ("F5/1", "60.00"),
        ("F5/2", "40.00"),
    ]


def test_two_open_item_logics_differ_only_in_sql(ready, make_engine, erp, server):
    """Biri kısmi kapamayı düşer, diğeri fatura tam kapanana kadar tamamını açık sayar."""
    erp.conn.executescript("""
        CREATE TABLE FAT (KOD TEXT, NO TEXT, VADE TEXT, TUTAR NUMERIC);
        CREATE TABLE KAPAMA (NO TEXT, TUTAR NUMERIC);
        INSERT INTO FAT VALUES ('M001','A1','2026-12-10',100), ('M001','A2','2026-12-20',150);
        INSERT INTO KAPAMA VALUES ('A1',100), ('A2',40);
        """)
    base = "SELECT F.KOD, 'A' AS YON, F.NO AS BELGE, F.VADE, {kalan} AS KALAN FROM FAT F"
    paid = "COALESCE((SELECT SUM(K.TUTAR) FROM KAPAMA K WHERE K.NO = F.NO), 0)"
    edit_yaml(ready, "directions: [alacak, borc]", "directions: [alacak]")
    results = []
    for kalan in (f"F.TUTAR - {paid}", "F.TUTAR"):
        sql = base.format(kalan=kalan) + f" WHERE F.TUTAR > {paid}"
        (ready / "queries" / "open_items.sql").write_text(sql, encoding="utf-8")
        make_engine().run("open_items", dry_run=False)
        results.append([(i["belge_no"], i["tutar"]) for i in server.open_items["alacak"]])
    assert results == [[("A2", "110.00")], [("A2", "150.00")]]
