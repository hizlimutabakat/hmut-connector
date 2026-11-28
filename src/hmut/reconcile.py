"""`hmut reconcile`: kaynak (ERP) ve hedef (HızlıMutabakat) toplamlarını karşılaştırır.

Karşılaştırma (cari, tür, para birimi) bazında satır sayısı, borç ve alacak toplamıdır; tür
``yerel`` (borc/alacak) veya ``doviz`` (doviz_borc/doviz_alacak). Kaynak tarafı:
- entity'de ``balances_check_query`` varsa ERP'nin kendi toplamı (daha bağımsız kontrol;
  kolonlar: cari_kod, tur, para_birimi, borc, alacak — tur yoksa 'yerel'),
- yoksa hareket sorgusunun tamamı eşleştirilip toplanır (iptaller hariç).

Varsayılan çıktı yalnızca özet içerir (B9); cari kodları ``--details`` ile gösterilir.
Tüm hesap Decimal ile yapılır.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from hmut.api import ApiClient
from hmut.config import LoadedConfig
from hmut.database import Source
from hmut.mapping import map_rows
from hmut.sqlguard import require_safe
from hmut.sync import query_params

DEFAULT_TOLERANCE = Decimal("0.01")
Key = tuple[str, str, str]


@dataclass
class Totals:
    rows: int = 0
    debit: Decimal = Decimal("0")
    credit: Decimal = Decimal("0")

    @property
    def net(self) -> Decimal:
        return self.debit - self.credit


@dataclass
class ReconcileResult:
    compared: int = 0
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    only_source: int = 0
    only_target: int = 0
    max_abs_difference: Decimal = Decimal("0")
    tolerance: Decimal = DEFAULT_TOLERANCE
    source_kind: str = "transactions_query"
    target_truncated: bool = False

    @property
    def ok(self) -> bool:
        return not self.mismatches

    def as_dict(self, *, details: bool) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": self.ok,
            "compared_accounts": self.compared,
            "mismatched_accounts": len(self.mismatches),
            "only_in_erp": self.only_source,
            "only_in_hizlimutabakat": self.only_target,
            "max_abs_difference": str(self.max_abs_difference),
            "tolerance": str(self.tolerance),
            "source": self.source_kind,
            "target_truncated": self.target_truncated,
        }
        if details:
            out["mismatches"] = self.mismatches[:200]
        return out

    def summary(self) -> dict[str, Any]:
        return {
            "compared_accounts": self.compared,
            "mismatched_accounts": len(self.mismatches),
            "max_abs_difference": str(self.max_abs_difference),
            "tolerance": str(self.tolerance),
        }


def source_totals(
    loaded: LoadedConfig, source: Source, entity_name: str = "transactions"
) -> tuple[dict[Key, Totals], str]:
    entity = loaded.config.entities[entity_name]
    dialect = loaded.config.source.dialect
    totals: dict[Key, Totals] = defaultdict(Totals)
    if entity.balances_check_query:
        sql = loaded.query(entity.balances_check_query)
        require_safe(sql, dialect)
        for rows in source.stream(sql, {}):
            for row in rows:
                lower = {str(k).lower(): v for k, v in row.items()}
                key = (
                    str(lower.get("cari_kod") or "").strip(),
                    str(lower.get("tur") or "yerel").strip(),
                    str(lower.get("para_birimi") or "TRY").strip().upper(),
                )
                t = totals[key]
                t.rows += int(lower.get("satir") or 0)
                t.debit += Decimal(str(lower.get("borc") or "0"))
                t.credit += Decimal(str(lower.get("alacak") or "0"))
        return dict(totals), "balances_check_query"

    from datetime import UTC, datetime

    sql = loaded.query(entity.query_file)
    require_safe(sql, dialect, strategy=entity.strategy)
    params = query_params(entity, None, full=True, today=datetime.now(UTC).date())
    seen: set[str] = set()
    for raw in source.stream(sql, params):
        mapped = map_rows(entity_name, entity.mapping, raw)
        for row in mapped.rows:
            rid = row["erp_kayit_id"]
            if rid in seen or row.get("islem") == "iptal":
                continue
            seen.add(rid)
            code = row.get("cari_kod") or row.get("vkn") or ""
            local = totals[(code, "yerel", row.get("para_birimi", "TRY"))]
            local.rows += 1
            local.debit += Decimal(str(row.get("borc") or "0"))
            local.credit += Decimal(str(row.get("alacak") or "0"))
            if row.get("doviz_cinsi"):
                fx = totals[(code, "doviz", row["doviz_cinsi"])]
                fx.rows += 1
                fx.debit += Decimal(str(row.get("doviz_borc") or "0"))
                fx.credit += Decimal(str(row.get("doviz_alacak") or "0"))
    return dict(totals), "transactions_query"


def target_totals(api: ApiClient) -> tuple[dict[Key, Totals], bool]:
    data = api.reconcile_totals()
    out: dict[Key, Totals] = {}
    for row in data.get("rows", []):
        key = (str(row["cari_kod"]), str(row["tur"]), str(row["para_birimi"]).upper())
        out[key] = Totals(int(row["satir"]), Decimal(str(row["borc"])), Decimal(str(row["alacak"])))
    return out, bool(data.get("truncated"))


def compare(
    source: dict[Key, Totals],
    target: dict[Key, Totals],
    *,
    tolerance: Decimal = DEFAULT_TOLERANCE,
    compare_rows: bool = True,
) -> ReconcileResult:
    result = ReconcileResult(tolerance=tolerance)
    zero = Totals()
    for key in sorted(set(source) | set(target)):
        s = source.get(key, zero)
        t = target.get(key, zero)
        if key not in target and s.debit == 0 and s.credit == 0:
            continue
        result.compared += 1
        if key not in target:
            result.only_source += 1
        if key not in source:
            result.only_target += 1
        diffs = {
            "borc": s.debit - t.debit,
            "alacak": s.credit - t.credit,
            "bakiye": s.net - t.net,
        }
        worst = max(abs(v) for v in diffs.values())
        result.max_abs_difference = max(result.max_abs_difference, worst)
        row_diff = compare_rows and s.rows != t.rows
        if worst > tolerance or row_diff:
            result.mismatches.append(
                {
                    "cari_kod": key[0],
                    "tur": key[1],
                    "para_birimi": key[2],
                    "erp": {"satir": s.rows, "borc": str(s.debit), "alacak": str(s.credit)},
                    "hizlimutabakat": {
                        "satir": t.rows,
                        "borc": str(t.debit),
                        "alacak": str(t.credit),
                    },
                    "fark": {k: str(v) for k, v in diffs.items()},
                }
            )
    result.mismatches.sort(key=lambda m: -abs(Decimal(m["fark"]["bakiye"])))
    return result
