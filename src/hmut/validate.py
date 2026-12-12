"""`hmut validate` ve `hmut query test`.

validate: yapılandırma + sorgu güvenliği + strateji güvenliği + eşleştirme + (bağlantı varsa)
kolonların varlığı ve DB kullanıcısının yazma yetkisi. Satır verisi okumaz (kolon listesi için
sorgu ``WHERE 1=0`` ile sarılır).

query test: sorguyu sınırlı sayıda satırla çalıştırır ve **istatistik** döner. Örnek satırlar
yalnızca ``--sample`` ile ve maskeli verilir (B9).
"""

from __future__ import annotations

import time
from collections import Counter
from decimal import Decimal
from typing import Any

import sqlglot
from sqlglot import exp

from hmut.config import EntityConfig, LoadedConfig, period_scope, placeholders, render_sql
from hmut.contracts import CONTRACTS
from hmut.database import Source
from hmut.errors import HmutError
from hmut.mapping import check_mapping, map_rows, referenced_columns
from hmut.sqlguard import DIALECTS, check_query
from hmut.sync import query_params

_MASK_FIELDS = {"cari_unvan", "vkn", "email", "phone", "aciklama", "belge_no", "cari_kod"}


def strategy_warnings(name: str, entity: EntityConfig) -> list[dict[str, str]]:
    out = []
    if name != "transactions":
        return out
    if entity.strategy in ("timestamp", "id") and not entity.rolling_window:
        out.append(
            {
                "code": "HMUT-STR-001",
                "message": "Geriye tarihli düzeltmeler yalnızca cursor alanı güncellenirse "
                "yakalanır; ERP bunu garanti etmiyorsa rolling_window ekleyin.",
            }
        )
    if entity.strategy in ("timestamp", "id") and not entity.deletion_check:
        every = entity.full_refresh.every_days if entity.full_refresh else None
        if every is None or every > 1:
            out.append(
                {
                    "code": "HMUT-STR-001",
                    "message": "ERP'den silinen hareket "
                    + (f"{every} güne kadar" if every else "süresiz")
                    + " HızlıMutabakat'ta kalır. deletion_check (yalnızca kimlikleri okuyan günlük "
                    "sorgu) veya full_refresh.every_days: 1 ekleyin.",
                }
            )
    if entity.history is None:
        out.append(
            {
                "code": "HMUT-STR-001",
                "message": "history tanımlı değil: geçmişin başladığı gün ve öncesindeki bakiyenin "
                "DEVIR satırıyla gönderilip gönderilmediği beyan edilmeli.",
            }
        )
    elif not entity.history.opening_included:
        out.append(
            {
                "code": "HMUT-STR-001",
                "message": "opening_included: false — bu geçmişten bakiye ve açık kalem üretilmez. "
                "Devir bakiyesini belge_turu: DEVIR satırı olarak gönderin.",
            }
        )
    if "belge_turu" not in entity.mapping:
        out.append(
            {
                "code": "HMUT-MAP-001",
                "message": "belge_turu eşleştirilmemiş; ERP kodlarını standart türlere eşleyin.",
            }
        )
    if "kapanan_belge_no" not in entity.mapping:
        out.append(
            {
                "code": "HMUT-MAP-001",
                "message": "kapanan_belge_no yok: açık kalemler tahmini (en eski faturadan) kapanır. "
                "ERP hangi tahsilatın hangi faturayı kapattığını tutuyorsa gönderin.",
            }
        )
    return out


def control_warnings(loaded: LoadedConfig, mode: str | None) -> list[str]:
    entities = {n: e for n, e in loaded.config.entities.items() if e.enabled}
    wanted = ["transactions"] if mode != "balances" else ["period_balances", "open_items"]
    return [
        f"{name}: balances_check_query yok. ERP'nin kendi bakiyesini okuyan ayrı bir sorgu ekleyin; "
        "yoksa üretim onayı için `hmut reconcile --erp-report` gerekir ve günlük kontrol yapılmaz."
        for name in wanted
        if name in entities and not entities[name].balances_check_query
    ]


def _zero_row_sql(sql: str, dialect: str) -> str:
    """Kolon adlarını veri okumadan almak için sorguyu ``WHERE 1=0`` ile sarar."""
    read = DIALECTS.get(dialect)
    tree = sqlglot.parse_one(sql, read=read)
    # Bağlama parametreleri `:ad` biçiminde kalmalı: sqlglot bazı lehçelerde (PostgreSQL:
    # `%(ad)s`) placeholder'ı yeniden yazar; bağlayıcı parametreleri `:ad` ile bağladığı için
    # yeniden yazılan sorguda tarih/cursor değerleri bağlanmaz.
    for placeholder in list(tree.find_all(exp.Placeholder)):
        if placeholder.name:
            placeholder.replace(exp.var(f":{placeholder.name}"))
    if isinstance(tree, exp.Select):
        tree = tree.copy()
        tree.set("order", None)
        tree.set("limit", None)
    wrapped = exp.select("*").from_(tree.subquery("hmut_q")).where("1 = 0")
    return wrapped.sql(dialect=read)


def validate(
    loaded: LoadedConfig,
    source: Source | None,
    *,
    allow_writable_user: bool = False,
    mode: str | None = None,
) -> dict[str, Any]:
    cfg = loaded.config
    dialect = cfg.source.dialect
    result: dict[str, Any] = {"ok": True, "fingerprint": loaded.fingerprint, "entities": {}}
    db: dict[str, Any] = {"checked": source is not None}
    if source is not None:
        try:
            privileges = source.write_privileges()
            db["writable"] = privileges["writable"]
            db["evidence"] = privileges["evidence"]
        except HmutError as exc:
            db["error"] = exc.as_dict()
            result["ok"] = False
    result["database"] = db
    if db.get("writable") and not allow_writable_user:
        result["ok"] = False
        db["problem"] = {
            "code": "HMUT-DB-002",
            "message": "Veritabanı kullanıcısının yazma yetkisi var. Yalnızca SELECT yetkili bir "
            "kullanıcı kullanın (examples/readonly_user.sql).",
        }
    if mode == "transactions" and "transactions" not in cfg.entities:
        result["ok"] = False
        result["mode_problem"] = "Hareket modunda transactions entity'si gerekli."
    result["warnings"] = control_warnings(loaded, mode)
    for name, entity in cfg.entities.items():
        problems: list[dict[str, str]] = []
        warnings: list[dict[str, str]] = []
        if not entity.enabled:
            result["entities"][name] = {"enabled": False, "problems": [], "warnings": []}
            continue
        if not CONTRACTS[name].supported:
            problems.append(
                {"code": "HMUT-CFG-005", "message": f"'{name}' bu sürümde desteklenmiyor."}
            )
        problems += check_mapping(name, entity.mapping) if CONTRACTS[name].supported else []
        files = [(entity.query_file, entity.strategy)]
        if entity.rolling_window:
            files.append((entity.rolling_window.query_file, None))
            check = check_query(_sample(loaded, entity.rolling_window.query_file), dialect)
            if check.ok and "window_start" not in check.params:
                problems.append(
                    {
                        "code": "HMUT-SQL-004",
                        "message": "rolling_window sorgusunda :window_start parametresi olmalı.",
                    }
                )
        if name == "period_balances":
            pb = check_query(_sample(loaded, entity.query_file), dialect)
            if pb.ok and "period_end" not in pb.params:
                problems.append(
                    {
                        "code": "HMUT-SQL-004",
                        "message": "period_balances sorgusunda :period_end parametresi olmalı "
                        "(bakiye o tarihe kadar hesaplanır).",
                    }
                )
        if entity.full_refresh and entity.full_refresh.query_file:
            files.append((entity.full_refresh.query_file, None))
        if entity.balances_check_query:
            files.append((entity.balances_check_query, None))
        if entity.deletion_check:
            files.append((entity.deletion_check.query_file, None))
        for rel, strategy in files:
            unknown = _undefined_variables(loaded, rel)
            if unknown:
                problems.append(
                    {
                        "code": "HMUT-CFG-002",
                        "message": "source.periods altında tanımsız değişken: "
                        + ", ".join(unknown),
                        "file": rel,
                    }
                )
                continue
            sql = _sample(loaded, rel)
            check = check_query(sql, dialect, strategy=strategy)
            problems += [{**p, "file": rel} for p in check.problems]
            if "NOLOCK" in sql.upper() or "READUNCOMMITTED" in sql.upper():
                warnings.append(
                    {
                        "code": "HMUT-SQL-005",
                        "message": "NOLOCK/READ UNCOMMITTED tutarsız okuma yapabilir; finansal "
                        "toplamlar bozulabilir. Kaldırmanız önerilir.",
                        "file": rel,
                    }
                )
            if check.ok and source is not None:
                _check_columns(loaded, source, name, entity, rel, problems, warnings)
        warnings += strategy_warnings(name, entity)
        if problems:
            result["ok"] = False
        result["entities"][name] = {
            "enabled": True,
            "strategy": entity.strategy,
            "problems": problems,
            "warnings": warnings,
        }
    return result


def _sample(loaded: LoadedConfig, rel: str) -> str:
    """Sorgunun bugün geçerli dönemle hazırlanmış hali (statik kontrol için)."""
    periods = loaded.config.source.periods
    active = [p for p in periods if p.valid_from <= _today()] or periods
    return render_sql(loaded.query(rel), active[-1].vars if active else {})


def _undefined_variables(loaded: LoadedConfig, rel: str) -> list[str]:
    periods = loaded.config.source.periods
    defined = set(periods[0].vars) if periods else set()
    return sorted(placeholders(loaded.query(rel)) - defined)


def _needed_columns(entity: EntityConfig, rel: str) -> set[str]:
    if entity.deletion_check and rel == entity.deletion_check.query_file:
        return referenced_columns({"erp_kayit_id": entity.mapping.get("erp_kayit_id")})
    needed = referenced_columns(entity.mapping)
    if entity.cursor.timestamp_column:
        needed.add(entity.cursor.timestamp_column)
    if entity.cursor.id_column:
        needed.add(entity.cursor.id_column)
    return needed


def _check_columns(
    loaded: LoadedConfig,
    source: Source,
    name: str,
    entity: EntityConfig,
    rel: str,
    problems: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
) -> None:
    """Her dönemin tablosunda sorgunun çalıştığı ve gereken kolonları döndürdüğü (satır okumadan)."""
    today = _today()
    periods = loaded.config.source.periods
    sql = loaded.query(rel)
    if not periods or not placeholders(sql):
        variants = [(sql, False)]
    else:
        active = [p for p in periods if p.valid_from <= today]
        if not active:
            problems.append(
                {
                    "code": "HMUT-CFG-002",
                    "message": "source.periods: bugün geçerli bir dönem yok.",
                    "file": rel,
                }
            )
        if period_scope(name, entity) == "current" or rel == entity.balances_check_query:
            active = active[-1:]
        future = [p for p in periods if p.valid_from > today]
        variants = [(render_sql(sql, p.vars), False) for p in active]
        variants += [(render_sql(sql, p.vars), True) for p in future]
    dialect = loaded.config.source.dialect
    params = query_params(entity, None, full=True, today=today)
    for text, upcoming in variants:
        try:
            cols = {c.lower() for c in source.columns_of(_zero_row_sql(text, dialect), params)}
        except HmutError as exc:
            found = {**exc.as_dict(), "file": rel}
        except Exception as exc:  # noqa: BLE001 - sürücü hatası: sorgu bu tabloda çalışmıyor
            found = {
                "code": "HMUT-DB-005",
                "message": f"Sorgu çalıştırılamadı: {type(exc).__name__}",
                "file": rel,
            }
        else:
            if rel == entity.balances_check_query:
                needed = {"cari_kod", "para_birimi"}
            else:
                needed = _needed_columns(entity, rel)
            missing = sorted(c for c in needed if c.lower() not in cols)
            if not missing:
                continue
            found = {
                "code": "HMUT-MAP-002",
                "message": "Sorgu sonucunda olmayan kolon(lar): " + ", ".join(missing),
                "file": rel,
            }
        if upcoming:
            # Yeni yılın tablosu ERP'de henüz açılmamış olabilir; bugünkü aktarımı engellemez
            found["message"] = "Gelecek dönem henüz okunamıyor: " + found["message"]
            warnings.append(found)
        else:
            problems.append(found)


def _today():
    from datetime import UTC, datetime

    return datetime.now(UTC).date()


# --------------------------------------------------------------------------- query test


def _mask_text(value: str) -> str:
    if len(value) <= 2:
        return "*" * len(value)
    return value[0] + "*" * (min(len(value), 12) - 2) + value[-1]


def _bucket(value: str) -> str:
    amount = abs(Decimal(value))
    if amount == 0:
        return "0"
    digits = len(str(int(amount))) if amount >= 1 else 0
    return "<1" if digits == 0 else f"{10 ** (digits - 1)}–{10 ** digits}"


def mask_row(row: dict[str, Any], entity: str) -> dict[str, Any]:
    contract = CONTRACTS[entity]
    out: dict[str, Any] = {}
    for key, value in row.items():
        if value is None:
            continue
        if key in contract.amount_fields and key != "kur":
            out[key] = _bucket(str(value))
        elif key in _MASK_FIELDS or key == contract.record_id_field:
            out[key] = _mask_text(str(value))
        else:
            out[key] = value
    return out


def _plain_query_test(
    source: Source,
    sql: str,
    params: dict[str, Any],
    rel: str,
    entity_name: str,
    check: dict[str, Any],
    max_rows: int,
) -> dict[str, Any]:
    """Eşleştirmeden geçmeyen yardımcı sorgular (kontrol, silme listesi): kolon ve satır sayısı."""
    started = time.monotonic()
    rows_read = 0
    columns: list[str] = []
    for raw in source.stream(sql, params):
        columns = columns or list(raw[0].keys())
        rows_read += len(raw)
        if rows_read >= max_rows:
            break
    return {
        "ok": rows_read > 0,
        "file": rel,
        "entity": entity_name,
        "query": check,
        "columns": columns,
        "rows_read": rows_read,
        "duration_ms": int((time.monotonic() - started) * 1000),
    }


def query_test(
    loaded: LoadedConfig,
    source: Source,
    rel: str,
    entity_name: str,
    *,
    max_rows: int = 10_000,
    sample: int = 0,
) -> dict[str, Any]:
    if entity_name not in loaded.config.entities:
        raise HmutError("HMUT-CFG-002", f"connector.yaml'da '{entity_name}' yok.", 2)
    entity = loaded.config.entities[entity_name]
    sql = _sample(loaded, rel)
    strategy = entity.strategy if rel == entity.query_file else None
    check = check_query(sql, loaded.config.source.dialect, strategy=strategy)
    if not check.ok:
        return {"ok": False, "query": check.as_dict()}
    params = query_params(entity, None, full=True, today=_today())
    deletion = entity.deletion_check.query_file if entity.deletion_check else None
    if rel in (deletion, entity.balances_check_query):
        return _plain_query_test(source, sql, params, rel, entity_name, check.as_dict(), max_rows)
    started = time.monotonic()
    rows_read = 0
    invalid = 0
    errors: list[dict[str, Any]] = []
    nulls: Counter[str] = Counter()
    currencies: Counter[str] = Counter()
    ids: Counter[str] = Counter()
    debit = credit = Decimal("0")
    cancelled = 0
    date_min = date_max = None
    floats: set[str] = set()
    samples: list[dict[str, Any]] = []
    mapped_count = 0
    columns: list[str] = []
    truncated = False
    contract = CONTRACTS[entity_name]
    targets = [t for t in entity.mapping if t not in ("signed_amount", "signed_fx_amount")]
    for raw in source.stream(sql, params):
        if not columns and raw:
            columns = list(raw[0].keys())
        if rows_read + len(raw) > max_rows:
            raw = raw[: max_rows - rows_read]
            truncated = True
        rows_read += len(raw)
        mapped = map_rows(entity_name, entity.mapping, raw)
        floats |= mapped.float_columns
        invalid += len(mapped.errors)
        errors.extend(mapped.errors[: max(0, 20 - len(errors))])
        for row in mapped.rows:
            mapped_count += 1
            ids[str(row.get(contract.record_id_field))] += 1
            for t in targets:
                if row.get(t) in (None, ""):
                    nulls[t] += 1
            if entity_name == "transactions":
                if row.get("islem") == "iptal":
                    cancelled += 1
                debit += Decimal(str(row.get("borc", "0")))
                credit += Decimal(str(row.get("alacak", "0")))
                if row.get("para_birimi"):
                    currencies[row["para_birimi"]] += 1
                if row.get("doviz_cinsi"):
                    currencies[row["doviz_cinsi"]] += 1
                d = row.get("belge_tarihi") or row.get("kayit_tarihi")
                if d:
                    date_min = d if date_min is None or d < date_min else date_min
                    date_max = d if date_max is None or d > date_max else date_max
            if len(samples) < sample:
                samples.append(mask_row(row, entity_name))
        if truncated:
            break
    duplicates = sum(1 for c in ids.values() if c > 1)
    out: dict[str, Any] = {
        "ok": invalid == 0 and duplicates == 0,
        "file": rel,
        "entity": entity_name,
        "query": check.as_dict(),
        "columns": columns,
        "rows_read": rows_read,
        "truncated_at": max_rows if truncated else None,
        "rows_valid": mapped_count,
        "rows_invalid": invalid,
        "errors": errors,
        "duplicate_record_ids": duplicates,
        "null_ratio": (
            {t: round(nulls[t] / mapped_count, 3) for t in targets} if mapped_count else {}
        ),
        "duration_ms": int((time.monotonic() - started) * 1000),
        "float_columns": sorted(floats),
    }
    if entity_name == "transactions":
        out.update(
            rows_cancelled=cancelled,
            debit_total=str(debit),
            credit_total=str(credit),
            currencies=dict(currencies),
            date_min=date_min,
            date_max=date_max,
        )
    if duplicates:
        out["warnings"] = [
            {
                "code": "HMUT-VAL-002",
                "message": f"{duplicates} dış kimlik birden fazla satırda; erp_kayit_id benzersiz "
                "olmalı (firma/dönem bilgisini template ile ekleyin).",
            }
        ]
    if sample:
        out["sample_masked"] = samples
    return out
