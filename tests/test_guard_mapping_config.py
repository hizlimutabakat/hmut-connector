"""SQL güvenliği, eşleştirme, yapılandırma ve parmak izi."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from hmut.config import ConnectorConfig, fingerprint, load_config
from hmut.errors import HmutError
from hmut.mapping import check_mapping, map_rows, row_hash
from hmut.sqlguard import check_query, strip_comments

TS_SQL = "SELECT ID, TS FROM H WHERE TS > :cursor_ts OR (TS = :cursor_ts AND ID > :cursor_id)"


@pytest.mark.parametrize(
    ("dialect", "sql"),
    [
        ("mssql", "UPDATE t SET a = 1"),
        ("mssql", "DELETE FROM t"),
        ("mssql", "SELECT * INTO yedek FROM t"),
        ("mssql", "SELECT 1; DROP TABLE t"),
        ("mssql", "EXEC xp_cmdshell 'dir'"),
        ("mssql", "TRUNCATE TABLE t"),
        ("mssql", "MERGE INTO t USING s ON t.id = s.id WHEN MATCHED THEN DELETE"),
        ("postgresql", "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d"),
        ("postgresql", "SELECT pg_sleep(30)"),
        ("postgresql", "SELECT a FROM t FOR UPDATE"),
        ("postgresql", "ALTER TABLE t ADD COLUMN x int"),
        ("postgresql", "CREATE TABLE x (a int)"),
        ("mysql", "INSERT INTO t VALUES (1)"),
        ("sqlite", "PRAGMA writable_schema = 1"),
        ("postgresql", "sElEcT 1; dElEtE fRoM t"),
    ],
)
def test_unauthorized_sql_rejected(dialect, sql):
    result = check_query(sql, dialect)
    assert not result.ok
    assert result.problems[0]["code"].startswith("HMUT-SQL-")


@pytest.mark.parametrize(
    ("dialect", "sql"),
    [
        ("mssql", "SELECT 'DELETE FROM x' AS a FROM t -- DROP TABLE t"),
        ("mssql", "SELECT TOP 10 a FROM dbo.T"),
        ("postgresql", "WITH c AS (SELECT 1 AS a) SELECT a FROM c"),
        ("mysql", "SELECT a FROM t UNION ALL SELECT b FROM u"),
        ("sqlite", "SELECT a, 'update' AS kind FROM t"),
    ],
)
def test_readonly_sql_allowed(dialect, sql):
    assert check_query(sql, dialect).ok


def test_invalid_sql_and_strategy_params():
    assert check_query("SELEC a FROM", "postgresql").problems[0]["code"] in (
        "HMUT-SQL-001",
        "HMUT-SQL-002",
    )
    missing = check_query("SELECT a FROM t", "sqlite", strategy="timestamp")
    assert not missing.ok and missing.problems[0]["code"] == "HMUT-SQL-004"
    assert check_query(TS_SQL, "mssql", strategy="timestamp").ok
    unknown = check_query("SELECT a FROM t WHERE x = :bad", "sqlite")
    assert not unknown.ok


def test_strip_comments_keeps_strings():
    sql = (
        "SELECT '--not' AS a, \"x--y\" -- yorum :cursor_ts\nFROM t /* :cursor_id */ WHERE b='it''s'"
    )
    out = strip_comments(sql)
    assert ":cursor_ts" not in out and ":cursor_id" not in out
    assert "'--not'" in out and "'it''s'" in out


# --------------------------------------------------------------------------- eşleştirme


MAPPING = {
    "erp_kayit_id": {"template": "{FIRMA}-{DONEM}-{ID}"},
    "cari_kod": "CARI",
    "belge_tarihi": {"column": "TARIH", "date_format": "%d.%m.%Y"},
    "signed_amount": {"column": "TUTAR", "positive": "borc"},
    "para_birimi": {"column": "DOVIZ", "map": {"0": "TRY", "1": "USD"}, "default": "TRY"},
    "islem": {"column": "IPTAL", "map": {"1": "iptal"}, "default": "kaydet"},
    "belge_turu": {"const": "FATURA"},
}


def test_mapping_transforms_and_decimal():
    rows = [
        {
            "FIRMA": 1,
            "DONEM": 2,
            "ID": 10,
            "CARI": " M1 ",
            "TARIH": "05.11.2026",
            "TUTAR": -12.5,
            "DOVIZ": 0,
            "IPTAL": 0,
        },
        {
            "firma": 1,
            "donem": 3,
            "id": 10,
            "cari": "M1",
            "tarih": "06.11.2026",
            "tutar": Decimal("3.333"),
            "doviz": "1",
            "iptal": "1",
        },
    ]
    result = map_rows("transactions", MAPPING, rows)
    assert not result.errors
    a, b = result.rows
    assert a["erp_kayit_id"] == "1-2-10" and b["erp_kayit_id"] == "1-3-10"  # dönem çakışmaz
    assert a["cari_kod"] == "M1" and a["belge_tarihi"] == "2026-11-05"
    assert a["alacak"] == "12.50" and a["borc"] == "0.00"
    assert b["borc"] == "3.33" and b["para_birimi"] == "USD" and b["islem"] == "iptal"
    assert "TUTAR" in result.float_columns  # float uyarısı
    assert row_hash(a) != row_hash(b)


def test_mapping_errors_have_no_values():
    rows = [
        {
            "FIRMA": 1,
            "DONEM": 1,
            "ID": 1,
            "CARI": None,
            "TARIH": "05.11.2026",
            "TUTAR": 5,
            "DOVIZ": 0,
            "IPTAL": 0,
        }
    ]
    result = map_rows("transactions", MAPPING, rows)
    assert len(result.errors) == 1
    assert "5" not in result.errors[0]["hata"]


def test_check_mapping_static():
    assert check_mapping("transactions", MAPPING) == []
    problems = check_mapping("transactions", {"cari_kod": "X", "uydurma": "Y"})
    codes = {p["code"] for p in problems}
    assert codes == {"HMUT-MAP-001"}
    assert any("erp_kayit_id" in p["message"] for p in problems)
    assert any("uydurma" in p["message"] for p in problems)
    both = check_mapping("transactions", {**MAPPING, "borc": "B"})
    assert any("birlikte" in p["message"] for p in both)
    open_problems = check_mapping("open_items", {"cari_kod": "C"})
    assert {p["code"] for p in open_problems} == {"HMUT-MAP-001"}
    assert any("belge_no" in p["message"] for p in open_problems)


# --------------------------------------------------------------------------- yapılandırma


def _cfg(**entity):
    base = {
        "query_file": "q.sql",
        "strategy": "timestamp",
        "cursor": {"timestamp_column": "TS", "id_column": "ID"},
        "mapping": {"erp_kayit_id": "ID"},
    }
    base.update(entity)
    return {
        "version": 1,
        "source": {"dialect": "sqlite", "connection": "ERP"},
        "entities": {"transactions": base},
    }


def test_config_rejects_unsafe_strategies():
    with pytest.raises(ValueError):
        ConnectorConfig.model_validate(_cfg(cursor={"timestamp_column": "TS"}))
    with pytest.raises(ValueError):
        ConnectorConfig.model_validate(_cfg(strategy="id", cursor={"id_column": "ID"}))
    ok = ConnectorConfig.model_validate(
        _cfg(strategy="id", cursor={"id_column": "ID"}, records_immutable=True)
    )
    assert ok.entities["transactions"].strategy == "id"
    with pytest.raises(ValueError):
        ConnectorConfig.model_validate({**_cfg(), "entities": {"faturalar": {}}})
    with pytest.raises(ValueError):  # kimlik yaml'a girmez
        ConnectorConfig.model_validate(
            {**_cfg(), "source": {"dialect": "sqlite", "connection": "ERP", "password": "x"}}
        )


def test_fingerprint_changes_with_sql_not_with_whitespace_or_alias(workspace):
    loaded = load_config(workspace)
    fp = loaded.fingerprint
    assert fp.startswith("sha256:") and len(fp) == 71
    queries = dict(loaded.queries)
    rel = "queries/transactions.sql"
    queries[rel] = queries[rel].replace("\n", "   \r\n")
    assert fingerprint(loaded.config, queries) == fp
    other = loaded.config.model_copy(deep=True)
    other.source.connection = "BASKA"
    assert fingerprint(other, loaded.queries) == fp
    queries[rel] = queries[rel] + "\n AND 1 = 1"
    assert fingerprint(loaded.config, queries) != fp


def test_missing_config_and_query_file(tmp_path):
    with pytest.raises(HmutError) as exc:
        load_config(tmp_path)
    assert exc.value.code in ("HMUT-CFG-001",)
    (tmp_path / "connector.yaml").write_text(
        "version: 1\nsource: {dialect: sqlite, connection: ERP}\n"
        "entities:\n  cari_cards: {query_file: yok.sql, strategy: hash, mapping: {cari_kod: K}}\n",
        encoding="utf-8",
    )
    with pytest.raises(HmutError) as exc:
        load_config(tmp_path)
    assert exc.value.code == "HMUT-CFG-003"
    (tmp_path / "connector.yaml").write_text(
        "version: 1\nsource: {dialect: sqlite, connection: ERP}\n"
        "entities:\n  cari_cards: {query_file: ../../etc/passwd, strategy: hash, "
        "mapping: {cari_kod: K}}\n",
        encoding="utf-8",
    )
    with pytest.raises(HmutError) as exc:
        load_config(tmp_path)
    assert exc.value.code == "HMUT-CFG-002"


def test_query_params_bound_not_embedded():
    from hmut.config import EntityConfig
    from hmut.sync import advance_cursor, query_params

    entity = EntityConfig.model_validate(
        {
            "query_file": "q.sql",
            "strategy": "timestamp",
            "cursor": {"timestamp_column": "TS", "id_column": "ID", "lookback_seconds": 0},
            "mapping": {"erp_kayit_id": "ID"},
        }
    )
    first = query_params(entity, None, full=False, today=date(2026, 11, 28))
    assert first["cursor_ts"] == datetime(1900, 1, 1)
    cur = advance_cursor(
        entity,
        None,
        [
            {"TS": "2026-11-01 10:00:00", "ID": 5},
            {"TS": "2026-11-01 10:00:00", "ID": 7},
            {"TS": "2026-10-01 10:00:00", "ID": 9},
        ],
    )
    assert cur == {"ts": "2026-11-01T10:00:00", "id": 7}
    nxt = query_params(entity, cur, full=False, today=date(2026, 11, 28))
    assert nxt["cursor_ts"] == datetime(2026, 11, 1, 10) and nxt["cursor_id"] == 7


@pytest.mark.parametrize("dialect", ["mssql", "postgresql", "mysql", "sqlite", "odbc"])
def test_zero_row_sql_keeps_bind_placeholders(dialect):
    """Kolon kontrolü için sarılan sorguda parametreler `:ad` kalır (PostgreSQL'de bozuluyordu)."""
    from hmut.validate import _zero_row_sql

    sql = (
        "SELECT ID, TARIH FROM H WHERE TARIH >= :range_start AND TARIH < :range_end "
        "AND X > :cursor_ts ORDER BY ID"
    )
    wrapped = _zero_row_sql(sql, dialect)
    for name in ("range_start", "range_end", "cursor_ts"):
        assert f":{name}" in wrapped
    assert "%(" not in wrapped and "ORDER BY" not in wrapped.upper()
    assert wrapped.rstrip().endswith("1 = 0")
