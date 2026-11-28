"""Kaynak satır → sözleşme satırı eşleştirmesi (kod yürütmeden, bildirimsel).

connector.yaml'daki her hedef alan şu biçimlerden biridir:

    cari_kod: CARI_KOD                         # kolon adı
    belge_tarihi: {column: TARIH, date_format: "%d.%m.%Y"}
    para_birimi: {column: DOVIZ, map: {"0": TRY, "1": USD}, default: TRY}
    erp_kayit_id: {template: "{FIRMA}-{DONEM}-{LOGICALREF}"}   # dönem/firma çakışmasını önler
    islem: {column: IPTAL, map: {"1": iptal}, default: kaydet}
    belge_turu: {const: FATURA}
    signed_amount: {column: TUTAR, positive: borc}   # tek kolonda işaretli tutar → borc/alacak
    signed_fx_amount: {column: DOVIZ_TUTAR, positive: doviz_borc}

Dönüşümler: ``trim`` (varsayılan açık), ``upper``, ``date_format``, ``map``, ``default``.
Serbest ifade veya Python kodu yoktur.

Tutarlar Decimal'e çevrilir. DB sürücüsü float döndürürse (ör. FLOAT kolon) değer 2 haneye
yuvarlanır ve ``float_columns`` uyarısı üretilir: SQL'de CAST(... AS DECIMAL(18,2)) önerilir.
"""

from __future__ import annotations

import hashlib
import json
import string
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from pydantic import ValidationError

from hmut.contracts import CONTRACTS
from hmut.errors import validation_error

SPECIAL_TARGETS = {
    "signed_amount": ("borc", "alacak"),
    "signed_fx_amount": ("doviz_borc", "doviz_alacak"),
}
_CENT = Decimal("0.01")
_RATE = Decimal("0.000001")


@dataclass
class MapResult:
    rows: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    float_columns: set[str] = field(default_factory=set)


def _columns_of(spec: Any) -> set[str]:
    if isinstance(spec, str):
        return {spec}
    if isinstance(spec, dict):
        if "column" in spec:
            return {spec["column"]}
        if "template" in spec:
            return {f for _, f, _, _ in string.Formatter().parse(spec["template"]) if f}
    return set()


def referenced_columns(mapping: dict[str, Any]) -> set[str]:
    cols: set[str] = set()
    for spec in mapping.values():
        cols |= _columns_of(spec)
    return cols


def check_mapping(entity: str, mapping: dict[str, Any]) -> list[dict[str, str]]:
    """Eşleştirmenin sözleşmeyi karşılayıp karşılamadığı (statik)."""
    contract = CONTRACTS[entity]
    problems: list[dict[str, str]] = []
    if contract.model is None:
        return [
            {
                "code": "HMUT-CFG-005",
                "message": f"'{entity}' bu bağlayıcı sürümünde henüz desteklenmiyor.",
            }
        ]
    fields = set(contract.model.model_fields)
    for target, spec in mapping.items():
        if target not in fields and target not in SPECIAL_TARGETS:
            problems.append(
                {"code": "HMUT-MAP-001", "message": f"Sözleşmede '{target}' alanı yok."}
            )
            continue
        if not isinstance(spec, (str, dict)):
            problems.append({"code": "HMUT-MAP-001", "message": f"'{target}' geçersiz tanım."})
            continue
        if isinstance(spec, dict) and not ({"column", "const", "template"} & set(spec)):
            problems.append(
                {
                    "code": "HMUT-MAP-001",
                    "message": f"'{target}' için column, const veya template gerekir.",
                }
            )
        if target in SPECIAL_TARGETS and isinstance(spec, dict):
            if spec.get("positive", SPECIAL_TARGETS[target][0]) not in SPECIAL_TARGETS[target]:
                problems.append(
                    {
                        "code": "HMUT-MAP-001",
                        "message": f"{target}.positive {SPECIAL_TARGETS[target]} olmalı.",
                    }
                )
    provided = set(mapping)
    for special, (a, b) in SPECIAL_TARGETS.items():
        if special in provided:
            provided |= {a, b}
            if {a, b} & set(mapping):
                problems.append(
                    {
                        "code": "HMUT-MAP-001",
                        "message": f"{special} ile {a}/{b} birlikte kullanılamaz.",
                    }
                )
    for name in contract.required:
        if name not in provided:
            problems.append({"code": "HMUT-MAP-001", "message": f"Zorunlu alan eşleşmemiş: {name}"})
    for group in contract.one_of:
        if not (set(group) & provided):
            problems.append(
                {
                    "code": "HMUT-MAP-001",
                    "message": "Şu alanlardan en az biri eşleştirilmeli: " + ", ".join(group),
                }
            )
    return problems


def ci_get(row: dict[str, Any], key: str | None) -> Any:
    """Kolon değerini büyük/küçük harf duyarsız okur (PostgreSQL takma adları küçültür)."""
    if key is None:
        return None
    if key in row:
        return row[key]
    lowered = key.lower()
    for k, v in row.items():
        if str(k).lower() == lowered:
            return v
    return None


def _raw(row: dict[str, Any], spec: Any) -> Any:
    if isinstance(spec, str):
        return ci_get(row, spec)
    if "const" in spec:
        return spec["const"]
    if "template" in spec:
        fields = [f for _, f, _, _ in string.Formatter().parse(spec["template"]) if f]
        values = {}
        for name in fields:
            value = ci_get(row, name)
            if value is None and not any(str(k).lower() == name.lower() for k in row):
                raise ValueError(f"template kolonu yok: {name}")
            values[name] = "" if value is None else _text(value)
        return spec["template"].format(**values)
    return ci_get(row, spec["column"])


def _text(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, Decimal) and value == value.to_integral_value():
        return str(value.quantize(Decimal(1)))
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def to_decimal(
    value: Any, quantum: Decimal, floats: set[str], column: str | None
) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, float):
        if column:
            floats.add(column)
        value = repr(value)
    try:
        number = Decimal(str(value).strip().replace(" ", ""))
    except InvalidOperation as exc:
        raise ValueError(f"sayı değil: {str(value)[:20]!r}") from exc
    if not number.is_finite():
        raise ValueError("sonlu bir sayı değil")
    return number.quantize(quantum, rounding=ROUND_HALF_UP)


def to_date(value: Any, fmt: str | None) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if fmt:
        return datetime.strptime(text, fmt).date()
    return date.fromisoformat(text[:10])


def _convert(target: str, spec: Any, raw: Any, entity: str, floats: set[str]) -> Any:
    contract = CONTRACTS[entity]
    opts = spec if isinstance(spec, dict) else {}
    column = spec if isinstance(spec, str) else opts.get("column")
    if isinstance(raw, str) and opts.get("trim", True):
        raw = raw.strip()
    if "map" in opts and raw is not None:
        key = _text(raw)
        raw = opts["map"].get(key, opts["map"].get(raw, raw if "default" not in opts else None))
    if (raw is None or raw == "") and "default" in opts:
        raw = opts["default"]
    if target in contract.date_fields:
        return to_date(raw, opts.get("date_format"))
    if target in contract.amount_fields or target in SPECIAL_TARGETS:
        return to_decimal(raw, _RATE if target == "kur" else _CENT, floats, column)
    if raw is None:
        return None
    text = _text(raw)
    if opts.get("upper"):
        text = text.upper()
    return text or None


def map_row(entity: str, mapping: dict[str, Any], row: dict[str, Any], floats: set[str]) -> dict:
    out: dict[str, Any] = {}
    for target, spec in mapping.items():
        value = _convert(target, spec, _raw(row, spec), entity, floats)
        if target in SPECIAL_TARGETS:
            debit_field, credit_field = SPECIAL_TARGETS[target]
            positive = spec.get("positive", debit_field) if isinstance(spec, dict) else debit_field
            negative = credit_field if positive == debit_field else debit_field
            if value is None:
                continue
            if value >= 0:
                out[positive] = value
                out[negative] = Decimal("0.00")
            else:
                out[negative] = -value
                out[positive] = Decimal("0.00")
            continue
        if value is not None:
            out[target] = value
    if entity == "transactions":
        for name in ("borc", "alacak"):
            out.setdefault(name, Decimal("0.00"))
    return out


def map_rows(entity: str, mapping: dict[str, Any], rows: list[dict[str, Any]]) -> MapResult:
    """Satırları eşler ve sözleşmeyle doğrular. Hata mesajları değer içermez (B9)."""
    contract = CONTRACTS[entity]
    result = MapResult()
    for index, row in enumerate(rows, start=1):
        record_id = None
        try:
            mapped = map_row(entity, mapping, row, result.float_columns)
            record_id = mapped.get(contract.record_id_field)
            model = contract.model.model_validate(mapped)
            result.rows.append(model.model_dump(mode="json", exclude_none=True))
        except ValidationError as exc:
            first = exc.errors()[0]
            loc = ".".join(str(p) for p in first.get("loc") or ()) or None
            result.errors.append(
                {
                    "satir": index,
                    "kayit_id": record_id,
                    "alan": loc,
                    "hata": str(first.get("msg", "geçersiz")).removeprefix("Value error, ")[:200],
                }
            )
        except (ValueError, TypeError) as exc:
            result.errors.append(
                {"satir": index, "kayit_id": record_id, "alan": None, "hata": str(exc)[:200]}
            )
    return result


def row_hash(row: dict[str, Any]) -> str:
    encoded = json.dumps(
        row, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def require_mapping(entity: str, mapping: dict[str, Any]) -> None:
    problems = check_mapping(entity, mapping)
    if problems:
        raise validation_error(problems[0]["code"], problems[0]["message"], problems=problems)
