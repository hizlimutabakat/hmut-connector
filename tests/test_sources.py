"""SQL dışı kaynaklar (dosya, HTTP API) ve firma/mali yıl dönemleri."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime

import httpx
import pytest
import yaml

from hmut.config import load_config, render_sql, source_identity
from hmut.database import ConnectionInfo, Source, build_source
from hmut.errors import HmutError
from hmut.sync import SyncEngine
from hmut.tablesource import RestSource
from hmut.validate import validate

from .conftest import COMPANY_ID, today
from .test_integrity import approve

MAPPING = {
    "erp_kayit_id": "ID",
    "cari_kod": "CARI",
    "belge_no": "BELGE",
    "belge_tarihi": "TARIH",
    "borc": "BORC",
    "alacak": "ALACAK",
    "para_birimi": {"const": "TRY"},
}
SQL = "SELECT ID, CARI, BELGE, TARIH, BORC, ALACAK FROM HAREKET"


def workspace(tmp_path, source, *, sql=SQL, entity=None):
    root = tmp_path / "ws"
    (root / "queries").mkdir(parents=True, exist_ok=True)
    (root / "queries" / "t.sql").write_text(sql, encoding="utf-8")
    data = {
        "version": 1,
        "source": {"connection": "X", **source},
        "entities": {
            "transactions": {
                "query_file": "queries/t.sql",
                "strategy": "hash",
                "mapping": MAPPING,
                **(entity or {}),
            }
        },
    }
    (root / "connector.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    return load_config(root)


def files_source(tmp_path, **table):
    folder = tmp_path / "export"
    folder.mkdir(exist_ok=True)
    loaded = workspace(
        tmp_path,
        {
            "dialect": "files",
            "files": [
                {
                    "table": "HAREKET",
                    "path": "hareket_*.csv",
                    "numbers": ["BORC", "ALACAK"],
                    "decimal": "comma",
                    "dates": {"TARIH": "%d.%m.%Y"},
                    **table,
                }
            ],
        },
    )
    return folder, loaded


def open_source(loaded, folder):
    return build_source(
        {"dialect": "files", "database": str(folder)},
        timeout=30,
        fetch_size=1000,
        config=loaded.config.source,
    )


def write_old(path, text, age=3600):
    path.write_text(text, encoding="utf-8")
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))


CSV = (
    "ID;CARI;BELGE;TARIH;BORC;ALACAK\n"
    "1;M001;F1;05.11.2026;1.234,56;\n"
    "2;M001;T1;06.11.2026;;1.000,00\n"
)


def test_csv_export_syncs_like_database(tmp_path, state, api, server):
    approve(server)
    folder, loaded = files_source(tmp_path)
    write_old(folder / "hareket_01.csv", CSV, age=2 * 86_400)
    source = open_source(loaded, folder)
    assert validate(loaded, source)["ok"]
    stats = SyncEngine(loaded, open_source(loaded, folder), api, state, company_id=COMPANY_ID).run(
        "transactions", dry_run=False
    )
    assert server.transactions["1"]["borc"] == "1234.56"
    assert server.transactions["1"]["belge_tarihi"] == "2026-11-05"
    # Veri dosyanın yazıldığı ana aittir: kapsam bugüne göre değil, dosyaya göre bildirilir
    exported = datetime.fromtimestamp((folder / "hareket_01.csv").stat().st_mtime, UTC).date()
    assert stats.read_at[:10] == exported.isoformat()
    assert stats.covered_through < exported.isoformat() < today().isoformat()


@pytest.mark.parametrize(
    ("content", "age", "fragment"),
    [
        (None, 0, "dosya yok"),
        (CSV, 1, "yazılıyor"),
        (CSV.replace("1.234,56", "bozuk"), 3600, "2. satırda 'BORC'"),
        (CSV + "3;M001\n", 3600, "kolon"),
    ],
)
def test_bad_export_is_an_error_never_an_empty_result(tmp_path, content, age, fragment):
    folder, loaded = files_source(tmp_path)
    if content:
        write_old(folder / "hareket_01.csv", content, age)
    with pytest.raises(HmutError) as exc:
        list(open_source(loaded, folder).stream(SQL, {}))
    assert fragment in exc.value.message and "bozuk" not in exc.value.message


def test_export_path_cannot_leave_folder(tmp_path):
    folder, loaded = files_source(tmp_path, path="../*.csv")
    write_old(tmp_path / "gizli.csv", CSV)
    with pytest.raises(HmutError, match="dışına"):
        list(open_source(loaded, folder).stream(SQL, {}))


def test_size_limit(tmp_path):
    folder, loaded = files_source(tmp_path)
    write_old(folder / "hareket_01.csv", CSV)
    source = open_source(loaded, folder)
    source.max_bytes = 10
    with pytest.raises(HmutError) as exc:
        list(source.stream(SQL, {}))
    assert exc.value.code == "HMUT-SRC-002"


# --------------------------------------------------------------------------- HTTP API


def rest(tmp_path, handler, *, host="https://erp.invalid", pagination=None, options=None):
    loaded = workspace(
        tmp_path,
        {
            "dialect": "rest",
            "rest": [
                {
                    "table": "HAREKET",
                    "path": "/api/hareketler",
                    "params": {"durum": "hepsi"},
                    "items": "data.items",
                    "columns": {
                        "ID": "id",
                        "CARI": "cari.kod",
                        "BELGE": "no",
                        "TARIH": "tarih",
                        "BORC": "borc",
                        "ALACAK": "alacak",
                    },
                    "pagination": pagination or {"type": "none"},
                }
            ],
        },
    )
    info = ConnectionInfo(dialect="rest", host=host, password="gizli-jeton", options=options or {})
    return loaded, RestSource(info, loaded.config.source, transport=httpx.MockTransport(handler))


def item(i):
    return {"id": i, "cari": {"kod": "M001"}, "no": f"F{i}", "tarih": "2026-11-05", "borc": 0.1}


@pytest.mark.parametrize("kind", ["page", "offset", "cursor"])
def test_rest_pages_are_read_completely(tmp_path, kind):
    seen = []

    def handler(request):
        seen.append(request)
        q = request.url.params
        items = [item(i) for i in range(1, 8)]
        if kind == "cursor":
            start = int(q.get("c", 0))
            nxt = start + 3 if start + 3 < len(items) else None
            return httpx.Response(
                200, json={"data": {"items": items[start : start + 3]}, "next": nxt}
            )
        start = (int(q["p"]) - 1) * 3 if kind == "page" else int(q["p"])
        return httpx.Response(200, json={"data": {"items": items[start : start + 3]}})

    pagination = {
        "page": {"type": "page", "param": "p"},
        "offset": {"type": "offset", "param": "p"},
        "cursor": {"type": "cursor", "param": "c", "next": "next"},
    }[kind]
    _, source = rest(tmp_path, handler, pagination=pagination)
    rows = [r for chunk in source.stream(SQL, {}) for r in chunk]
    assert len(rows) == 7 and rows[0]["BORC"] == "0.1" and rows[0]["CARI"] == "M001"
    assert all(r.method == "GET" for r in seen)
    assert seen[0].headers["Authorization"] == "Bearer gizli-jeton"


def test_rest_refuses_http_redirect_and_errors(tmp_path):
    _, plain = rest(tmp_path, lambda r: httpx.Response(200, json={}), host="http://erp.invalid")
    with pytest.raises(HmutError, match="https"):
        list(plain.stream(SQL, {}))
    for status in (302, 401, 500):
        _, source = rest(
            tmp_path,
            lambda r, s=status: httpx.Response(s, headers={"Location": "https://baska.invalid"}),
        )
        with pytest.raises(HmutError) as exc:
            list(source.stream(SQL, {}))
        assert str(status) in exc.value.message
        assert "gizli-jeton" not in json.dumps(exc.value.as_dict())


# --------------------------------------------------------------------------- dönemler


def period_db(tmp_path):
    import sqlite3

    path = tmp_path / "erp.sqlite"
    conn = sqlite3.connect(path)
    for year, rows in (("2025", [(1, 100)]), ("2026", [(1, 30)])):
        conn.execute(
            f"CREATE TABLE F01_{year}_HAREKET (ID INT, CARI TEXT, BELGE TEXT, TARIH TEXT,"
            " BORC NUMERIC, ALACAK NUMERIC)"
        )
        conn.executemany(
            f"INSERT INTO F01_{year}_HAREKET VALUES (?, 'M001', 'F', '{year}-03-01', ?, 0)", rows
        )
    conn.commit()
    return path, conn


PERIOD_SQL = (
    "SELECT '{{FIRMA}}-{{YIL}}-' || ID AS ID, CARI, BELGE, TARIH, BORC, ALACAK"
    " FROM F{{FIRMA}}_{{YIL}}_HAREKET"
)


def periods(*years):
    return [{"valid_from": f"{y}-01-01", "vars": {"FIRMA": "01", "YIL": str(y)}} for y in years]


def test_new_fiscal_year_continues_with_preapproved_config(tmp_path, state, api, server):
    approve(server)
    path, conn = period_db(tmp_path)
    next_year = today().year + 1
    loaded = workspace(
        tmp_path,
        {"dialect": "sqlite", "periods": periods(2025, 2026, next_year)},
        sql=PERIOD_SQL,
    )
    source = Source(ConnectionInfo(dialect="sqlite", database=str(path)))
    check = validate(loaded, source)
    assert check["ok"]  # gelecek yılın tablosu henüz yok: yalnızca uyarı
    assert any(
        "Gelecek dönem" in w["message"] for w in check["entities"]["transactions"]["warnings"]
    )

    def run():
        return SyncEngine(loaded, source, api, state, company_id=COMPANY_ID).run(
            "transactions", dry_run=False
        )

    run()
    assert set(server.transactions) == {"01-2025-1", "01-2026-1"}  # aynı ID iki yılda çakışmadı
    approved = loaded.fingerprint
    conn.execute(
        f"CREATE TABLE F01_{next_year}_HAREKET AS SELECT 1 AS ID, 'M001' AS CARI, 'Y' AS BELGE,"
        f" '{next_year}-01-02' AS TARIH, 7 AS BORC, 0 AS ALACAK"
    )
    conn.commit()
    # Yeni yılın ilk günü: yapılandırma ve parmak izi aynı, yeni tablo kendiliğinden okunur
    from datetime import date

    sqls = loaded.renderings("queries/t.sql", as_of=date(next_year, 1, 1))
    assert len(sqls) == 3 and loaded.fingerprint == approved
    assert [r["ID"] for c in source.stream(sqls[-1], {}) for r in c] == [f"01-{next_year}-1"]


def test_period_values_cannot_inject_sql(tmp_path):
    with pytest.raises(HmutError):
        workspace(
            tmp_path,
            {
                "dialect": "sqlite",
                "periods": [{"valid_from": "2026-01-01", "vars": {"YIL": "1; DROP TABLE X"}}],
            },
        )
    with pytest.raises(HmutError, match="YOK"):
        render_sql("SELECT {{YOK}}", {"VAR": "1"})
    loaded = workspace(
        tmp_path, {"dialect": "sqlite", "periods": periods(2026)}, sql="SELECT {{DONEM}}"
    )
    assert not validate(loaded, None)["ok"]


# --------------------------------------------------------------------------- kaynak kimliği


def test_fingerprint_covers_source_but_not_password(tmp_path):
    loaded = workspace(tmp_path, {"dialect": "sqlite"})
    base = {
        "dialect": "mssql",
        "host": "SRV1",
        "database": "ERP01",
        "username": "u",
        "password": "a",
    }

    def fp(**changes):
        loaded.source_identity = source_identity({**base, **changes})
        return loaded.fingerprint

    original = fp()
    assert fp(password="b") == original and fp(username="baska") == original
    assert fp(host="srv1") == original
    assert fp(database="ERP02") != original and fp(host="srv2") != original
    assert "password" not in json.dumps(source_identity(base))
