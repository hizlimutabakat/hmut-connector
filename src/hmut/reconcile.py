"""Bakiye kontrolü: ERP'nin kendi bakiyesi ile aktarılan verinin karşılaştırılması.

İki ayrı soru vardır ve karıştırılmaz:

- **Bağımsız kontrol** (``independent_control``): *Sorgum doğru mu?* Karşı taraf ERP'nin kendi
  bakiyesidir: ``balances_check_query`` (ERP'nin bakiye/mizan tablosu) veya ERP'den alınmış CSV
  bakiye raporu. Üretim onayı bunu ister; üretimde her gün yeniden yapılır.
- **Aktarım kontrolü** (``source_totals`` + ``target_totals``): *Gönderdiğim eksiksiz ulaştı mı?*
  Aktarım sorgusu iki tarafta da aynı olduğu için sorgunun doğruluğunu kanıtlamaz.

Anahtar (cari, tür, para birimi). Tür:
``yerel``  borc/alacak (yerel para) · ``doviz`` doviz_borc/doviz_alacak (belge dövizi)
``takip``  carinin izlendiği para birimi: satırda yerel paradan farklı döviz tutarı varsa o döviz,
           yoksa yerel para (HızlıMutabakat bakiyeleri böyle üretir)
``bakiye`` dönem bakiyesi · ``acik:alacak`` / ``acik:borc`` açık kalem toplamı

Varsayılan çıktı yalnızca özet içerir; cari kodları ``--details`` ile gösterilir. Tüm hesap Decimal.
"""

from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from hmut.api import ApiClient
from hmut.config import EntityConfig, LoadedConfig, period_scope
from hmut.database import Source
from hmut.errors import EXIT_VALIDATION, HmutError, validation_error
from hmut.mapping import map_rows
from hmut.sqlguard import require_safe, strip_comments
from hmut.sync import query_params

DEFAULT_TOLERANCE = Decimal("0.01")
ZERO = Decimal("0")
FAR_FUTURE = date(2999, 12, 31)
CONTROL_ENTITIES = ("transactions", "period_balances", "open_items")
#: Onay raporunda kullanılabilecek en eski ERP bakiye raporu karşılaştırması
REPORT_MAX_AGE_DAYS = 7
#: Sunucunun tek listede kabul ettiği en çok hesap
MAX_DIFFERENCES = 5000
#: Onay raporunda gösterilen en büyük farklar
APPROVAL_DIFFERENCES = 20
Key = tuple[str, str, str]


@dataclass
class Totals:
    rows: int = 0
    debit: Decimal = ZERO
    credit: Decimal = ZERO

    @property
    def net(self) -> Decimal:
        return self.debit - self.credit

    def add(self, debit: Decimal, credit: Decimal, rows: int = 1) -> None:
        self.rows += rows
        self.debit += debit
        self.credit += credit


@dataclass
class ReconcileResult:
    compared: int = 0
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    only_source: int = 0
    only_target: int = 0
    max_abs_difference: Decimal = ZERO
    tolerance: Decimal = DEFAULT_TOLERANCE
    source_kind: str = "transactions_query"
    target_truncated: bool = False

    @property
    def ok(self) -> bool:
        return not self.mismatches

    def merge(self, other: ReconcileResult) -> None:
        self.compared += other.compared
        self.mismatches += other.mismatches
        self.only_source += other.only_source
        self.only_target += other.only_target
        self.max_abs_difference = max(self.max_abs_difference, other.max_abs_difference)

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


# --------------------------------------------------------------------------- aktarılan taraf


def _money(value: Any) -> Decimal:
    return Decimal(str(value if value not in (None, "") else "0"))


def _mapped(
    loaded: LoadedConfig,
    source: Source,
    name: str,
    entity: EntityConfig,
    *,
    today: date,
    period_end: date | None = None,
):
    """Aktarımda gönderilecek satırlar (aynı sorgu, aynı eşleştirme, aynı tarih aralığı)."""
    rel = entity.query_file
    if entity.full_refresh and entity.full_refresh.query_file:
        rel = entity.full_refresh.query_file
    params = query_params(entity, None, full=True, today=today)
    if period_end:
        params["period_end"] = period_end
    strategy = entity.strategy if rel == entity.query_file else None
    scope = period_scope(name, entity)
    for sql in loaded.renderings(rel, as_of=period_end or today, scope=scope):
        require_safe(sql, loaded.config.source.dialect, strategy=strategy)
        for raw in source.stream(sql, params):
            yield from map_rows(name, entity.mapping, raw).rows


def sent_totals(
    loaded: LoadedConfig,
    source: Source,
    entity_name: str = "transactions",
    *,
    as_of: date | None = None,
) -> tuple[dict[Key, Totals], int, set[str]]:
    """(toplamlar, satır sayısı, yerel para birimleri)."""
    entity = loaded.config.entities[entity_name]
    today = as_of or datetime.now(UTC).date()
    totals: dict[Key, Totals] = defaultdict(Totals)
    local_currencies: set[str] = set()
    count = 0
    if entity_name == "transactions":
        start = entity.full_refresh.range_start if entity.full_refresh else None
        seen: set[str] = set()
        for row in _mapped(loaded, source, entity_name, entity, today=today):
            if row["erp_kayit_id"] in seen or row.get("islem") == "iptal":
                continue
            seen.add(row["erp_kayit_id"])
            day = date.fromisoformat(row.get("kayit_tarihi") or row["belge_tarihi"])
            if (as_of and day > as_of) or (start and day < start):
                continue
            count += 1
            code = row.get("cari_kod") or row.get("vkn") or ""
            local = row["para_birimi"]
            local_currencies.add(local)
            amounts = _money(row.get("borc")), _money(row.get("alacak"))
            totals[(code, "yerel", local)].add(*amounts)
            currency = row.get("doviz_cinsi")
            fx = _money(row.get("doviz_borc")), _money(row.get("doviz_alacak"))
            if currency:
                totals[(code, "doviz", currency)].add(*fx)
            if currency and currency != local and any(fx):
                totals[(code, "takip", currency)].add(*fx)
            else:
                totals[(code, "takip", local)].add(*amounts)
        return dict(totals), count, local_currencies
    for row in _mapped(loaded, source, entity_name, entity, today=today, period_end=today):
        code = row.get("cari_kod") or row.get("vkn") or ""
        kind = "bakiye"
        if entity_name == "open_items":
            if row["yon"] not in entity.directions:
                continue
            kind = f"acik:{row['yon']}"
        count += 1
        totals[(code, kind, row["para_birimi"])].add(_money(row["tutar"]), ZERO)
    return dict(totals), count, local_currencies


def source_totals(
    loaded: LoadedConfig, source: Source, entity_name: str = "transactions"
) -> tuple[dict[Key, Totals], str]:
    """Aktarım kontrolünün ERP tarafı: gönderilen sorgunun toplamı (yerel ve döviz)."""
    totals, _, _ = sent_totals(loaded, source, entity_name)
    return {k: v for k, v in totals.items() if k[1] in ("yerel", "doviz")}, "transactions_query"


def target_totals(api: ApiClient) -> tuple[dict[Key, Totals], bool]:
    data = api.reconcile_totals()
    out: dict[Key, Totals] = {}
    for row in data.get("rows", []):
        key = (str(row["cari_kod"]), str(row["tur"]), str(row["para_birimi"]).upper())
        out[key] = Totals(int(row["satir"]), Decimal(str(row["borc"])), Decimal(str(row["alacak"])))
    return out, bool(data.get("truncated"))


# --------------------------------------------------------------------------- ERP tarafı


@dataclass
class ErpSide:
    """ERP'nin kendi bakiyesi. ``gross``/``rows``: borç-alacak toplamı ve satır sayısı da verildi."""

    totals: dict[Key, Totals]
    gross: bool
    rows: bool


def _collect(name: str, rows: list[dict[str, Any]], local_currencies: set[str]) -> ErpSide:
    """Kontrol sorgusu/raporu satırları → anahtarlı toplamlar."""
    if not rows:
        return ErpSide({}, False, False)
    columns = set(rows[0])
    net_column = next((c for c in ("bakiye", "tutar") if c in columns), None)
    gross = {"borc", "alacak"} <= columns
    if not {"cari_kod", "para_birimi"} <= columns or not (gross or net_column):
        raise validation_error(
            "HMUT-REC-002",
            "Kontrol sorgusu/raporu cari_kod, para_birimi ve bakiye (veya borc + alacak) "
            "kolonlarını içermeli.",
        )
    parsed: list[tuple[str, str | None, str, dict[str, Any]]] = []
    for row in rows:
        currency = str(row.get("para_birimi") or "").strip().upper()
        if not currency:
            raise validation_error("HMUT-REC-002", "Kontrol verisinde para birimi boş satır var.")
        kind = str(row.get("tur") or "").strip().lower() or None
        if name == "open_items":
            kind = f"acik:{str(row.get('yon') or kind or 'alacak').strip().lower()}"
        elif name == "period_balances":
            kind = "bakiye"
        parsed.append((str(row.get("cari_kod") or "").strip(), kind, currency, row))
    # Tür verilmediyse: yabancı para satırı varsa rapor izleme para birimi bazındadır, yoksa yerel
    foreign = any(k is None and c not in local_currencies for _, k, c, _ in parsed)
    default = "takip" if foreign else "yerel"
    totals: dict[Key, Totals] = defaultdict(Totals)
    for code, kind, currency, row in parsed:
        debit = _money(row.get("borc")) if gross else _money(row.get(net_column))
        credit = _money(row.get("alacak")) if gross else ZERO
        totals[(code, kind or default, currency)].add(debit, credit, int(row.get("satir") or 0))
    return ErpSide(dict(totals), gross, "satir" in columns)


def check_query_rows(
    loaded: LoadedConfig, source: Source, name: str, *, as_of: date, period_end: date
) -> list[dict[str, Any]]:
    entity = loaded.config.entities[name]
    transfer = {
        _compact(loaded.query(rel))
        for rel in (
            entity.query_file,
            entity.full_refresh.query_file if entity.full_refresh else None,
            entity.rolling_window.query_file if entity.rolling_window else None,
        )
        if rel
    }
    if _compact(loaded.query(entity.balances_check_query)) in transfer:
        raise validation_error(
            "HMUT-REC-002",
            f"{name}: kontrol sorgusu aktarım sorgusunun aynısı; bağımsız kontrol sayılmaz.",
            "ERP'nin kendi bakiye/mizan tablosundan veya görünümünden okuyun.",
        )
    params = query_params(entity, None, full=True, today=as_of)
    params["period_end"] = period_end
    out: list[dict[str, Any]] = []
    for sql in loaded.renderings(entity.balances_check_query, as_of=as_of, scope="current"):
        require_safe(sql, loaded.config.source.dialect)
        for rows in source.stream(sql, params):
            out += [{str(k).lower(): v for k, v in row.items()} for row in rows]
    return out


def _compact(sql: str) -> str:
    return re.sub(r"\s+", " ", strip_comments(sql)).strip().rstrip(";").lower()


def parse_report_number(text: str, decimal: str | None) -> Decimal:
    """Rapordaki tutar. Ondalık ayırıcı belirsizse tahmin edilmez, kullanıcıya sorulur."""
    raw = re.sub(r"[\s ]", "", text or "")
    if not raw:
        return ZERO
    if raw.endswith("-"):
        raw = "-" + raw[:-1]
    if raw.startswith("(") and raw.endswith(")"):
        raw = "-" + raw[1:-1]
    if decimal is None:
        comma, dot = raw.rfind(","), raw.rfind(".")
        if comma >= 0 and dot >= 0:
            decimal = "comma" if comma > dot else "dot"
        elif comma >= 0 or dot >= 0:
            mark = "," if comma >= 0 else "."
            if raw.count(mark) > 1:
                decimal = "dot" if mark == "," else "comma"
            elif len(raw) - raw.rfind(mark) - 1 == 3:
                raise ValueError("ondalık ayırıcı belirsiz")
            else:
                decimal = "comma" if mark == "," else "dot"
    if decimal == "comma":
        raw = raw.replace(".", "").replace(",", ".")
    else:
        raw = raw.replace(",", "")
    if not re.fullmatch(r"[+-]?\d+(\.\d+)?", raw):
        raise ValueError("sayı değil")
    return Decimal(raw)


def read_erp_report(path: Path, *, decimal: str | None = None) -> list[dict[str, Any]]:
    """ERP'den alınan bakiye raporu (CSV): cari_kod; para_birimi; bakiye veya borc; alacak."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise validation_error("HMUT-REC-003", f"Rapor okunamadı: {path.name}") from exc
    if data[:4] == b"PK\x03\x04":
        raise validation_error(
            "HMUT-REC-003",
            "Bu bir Excel dosyası.",
            "Excel'de Farklı Kaydet > CSV (virgülle ayrılmış) ile kaydedip tekrar deneyin.",
        )
    for encoding in ("utf-8-sig", "cp1254"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise validation_error("HMUT-REC-003", "Raporun karakter kodlaması okunamadı.")
    header = text.split("\n", 1)[0]
    delimiter = max(";\t,", key=header.count)
    rows: list[dict[str, Any]] = []
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    for line, raw in enumerate(reader, start=2):
        if None in raw or None in raw.values():
            raise validation_error(
                "HMUT-REC-003", f"Raporun {line}. satırında kolon sayısı farklı."
            )
        row: dict[str, Any] = {k.strip().lower(): (v or "").strip() for k, v in raw.items()}
        if not any(row.values()):
            continue
        for name in ("bakiye", "tutar", "borc", "alacak"):
            if name in row:
                try:
                    row[name] = parse_report_number(row[name], decimal)
                except ValueError as exc:
                    raise validation_error(
                        "HMUT-REC-003",
                        f"Raporun {line}. satırında {name}: {exc}.",
                        "Ondalık ayırıcıyı belirtin: --decimal comma (1.234,56) veya --decimal dot.",
                    ) from exc
        rows.append(row)
    if not rows:
        raise validation_error("HMUT-REC-003", "Rapor boş.")
    return rows


# --------------------------------------------------------------------------- karşılaştırma


def compare(
    source: dict[Key, Totals],
    target: dict[Key, Totals],
    *,
    tolerance: Decimal = DEFAULT_TOLERANCE,
    compare_rows: bool = True,
    compare_gross: bool = True,
) -> ReconcileResult:
    result = ReconcileResult(tolerance=tolerance)
    zero = Totals()
    for key in sorted(set(source) | set(target)):
        s = source.get(key, zero)
        t = target.get(key, zero)
        if key not in target and s.debit == 0 and s.credit == 0:
            continue
        if key not in source and not compare_gross and t.net == 0:
            continue  # kapanmış cari: ERP bakiye raporunda listelenmeyebilir
        result.compared += 1
        if key not in target:
            result.only_source += 1
        if key not in source:
            result.only_target += 1
        diffs = {"bakiye": s.net - t.net}
        if compare_gross:
            diffs.update(borc=s.debit - t.debit, alacak=s.credit - t.credit)
        worst = max(abs(v) for v in diffs.values())
        result.max_abs_difference = max(result.max_abs_difference, worst)
        if worst > tolerance or (compare_rows and s.rows != t.rows):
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


_SCOPE_LABELS = {
    "yerel": "yerel para bakiyesi",
    "doviz": "döviz bakiyesi",
    "takip": "izlenen para birimi bakiyesi",
    "bakiye": "dönem bakiyesi",
    "acik:alacak": "açık alacak kalemleri",
    "acik:borc": "açık borç kalemleri",
}


@dataclass
class ControlReport:
    source: str  # check_query | erp_report
    as_of: date
    result: ReconcileResult
    row_count: int = 0
    against: str = "query"  # query: gönderilecek veri · server: HızlıMutabakat'taki veri
    kinds: set[str] = field(default_factory=set)
    totals: dict[str, dict[str, Decimal]] = field(default_factory=dict)

    @property
    def scope(self) -> str:
        labels = [_SCOPE_LABELS.get(k, k) for k in sorted(self.kinds)]
        return ("Tüm cariler: " + ", ".join(labels))[:300]

    def add_totals(self, erp: dict[Key, Totals], sent: dict[Key, Totals]) -> None:
        for side, data in (("erp", erp), ("sent", sent)):
            for (_, kind, currency), value in data.items():
                label = currency if kind in ("yerel", "takip", "bakiye") else f"{currency} ({kind})"
                entry = self.totals.setdefault(label[:60], {"erp": ZERO, "sent": ZERO})
                entry[side] += value.net

    def keep_confirmed(self, first: ControlReport) -> None:
        """İki turda da farklı çıkan hesaplar kalır: iki okuma arasında ERP'ye girilen kayıt
        geçici fark üretir ve o cariyi haksız yere bekletir."""
        seen = {_key(m) for m in first.result.mismatches}
        self.result.mismatches = [m for m in self.result.mismatches if _key(m) in seen]

    def balance_list(self, *, limit: int = MAX_DIFFERENCES) -> dict[str, Any]:
        """Yalnız bakiyesi tutmayan hesaplar, en büyük fark başta. Yalnızca gönderim anında bellekte
        oluşur; diske ve loga yazılmaz."""
        rows: list[dict[str, Any]] = []
        totals_only = unnamed = 0
        for m in self.result.mismatches:
            erp, sent = (_cents(_net(m[side])) for side in ("erp", "hizlimutabakat"))
            if abs(erp - sent) <= DEFAULT_TOLERANCE:
                totals_only += 1  # bakiye aynı; borç/alacak toplamı veya satır sayısı farklı
            elif not m["cari_kod"]:
                unnamed += 1  # cari kodu boş satır: hangi cariye ait olduğu bilinmez
            else:
                rows.append(
                    {
                        "cari_kod": m["cari_kod"],
                        "tur": m["tur"].replace(":", "_"),
                        "para_birimi": m["para_birimi"],
                        "erp_bakiye": str(erp),
                        "bakiye": str(sent),
                    }
                )
        rows.sort(key=lambda r: -abs(Decimal(r["erp_bakiye"]) - Decimal(r["bakiye"])))
        return {
            "deger_tarihi": self.as_of.isoformat(),
            "karsilastirilan_hesap": self.result.compared,
            "farkli_hesap": len(rows) + unnamed,
            "yalniz_toplam_farkli": totals_only,
            "kesildi": bool(unnamed) or len(rows) > limit,
            "farklar": rows[:limit],
        }

    def payload(self) -> dict[str, Any]:
        """Onay raporundaki özet: yalnızca toplamlar ve sayılar (cari kodu yok)."""
        return {
            "independent": True,
            "source": self.source,
            "as_of": self.as_of.isoformat(),
            "scope": self.scope,
            "row_count": self.row_count,
            "totals": {
                key: {
                    "erp": str(_cents(v["erp"])),
                    "sent": str(_cents(v["sent"])),
                    "difference": str(_cents(v["erp"]) - _cents(v["sent"])),
                }
                for key, v in sorted(self.totals.items())[:50]
            },
            "compared_accounts": self.result.compared,
            "mismatched_accounts": len(self.result.mismatches),
            "max_abs_difference": str(_cents(self.result.max_abs_difference)),
            "tolerance": str(self.result.tolerance),
        }

    def record(self, fingerprint: str) -> dict[str, Any]:
        return {
            "checked_at": datetime.now(UTC).isoformat(),
            "source": self.source,
            "against": self.against,
            "fingerprint": fingerprint,
            "compared_accounts": self.result.compared,
            "mismatched_accounts": len(self.result.mismatches),
            "payload": self.payload(),
        }


def _key(mismatch: dict[str, Any]) -> Key:
    return mismatch["cari_kod"], mismatch["tur"], mismatch["para_birimi"]


def _net(side: dict[str, Any]) -> Decimal:
    return Decimal(side["borc"]) - Decimal(side["alacak"])


def _cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"))


def control_entities(loaded: LoadedConfig) -> list[str]:
    """ERP'nin kendi bakiyesini veren kontrol sorgusu tanımlı, etkin entity'ler."""
    entities = loaded.config.entities
    return [
        name
        for name in CONTROL_ENTITIES
        if name in entities and entities[name].enabled and entities[name].balances_check_query
    ]


def independent_control(
    loaded: LoadedConfig,
    source: Source,
    *,
    as_of: date | None = None,
    erp_report: list[dict[str, Any]] | None = None,
    server: dict[Key, Totals] | None = None,
    tolerance: Decimal = DEFAULT_TOLERANCE,
) -> ControlReport:
    """ERP'nin kendi bakiyesi ↔ aktarılan veri.

    ``server`` verilirse hareketlerde karşı taraf HızlıMutabakat'taki güncel toplamlardır (hem
    sorgu hem aktarım denetlenmiş olur); verilmezse aynı tarihe kadar gönderilecek satırlardır.
    """
    day = as_of or datetime.now(UTC).date()
    entities = loaded.config.entities
    if erp_report is not None:
        names = ["transactions" if _enabled(loaded, "transactions") else "period_balances"]
        if not _enabled(loaded, names[0]):
            raise validation_error(
                "HMUT-REC-002", "Karşılaştırılacak hareket veya bakiye tanımı yok."
            )
    else:
        names = control_entities(loaded)
        if not names:
            raise HmutError(
                "HMUT-REC-002",
                "ERP'nin kendi bakiyesiyle karşılaştırma tanımlı değil.",
                EXIT_VALIDATION,
                "connector.yaml'da balances_check_query tanımlayın veya ERP'den alınan bakiye "
                "raporunu kullanın: hmut reconcile --erp-report rapor.csv",
            )
    report = ControlReport(
        "erp_report" if erp_report is not None else "check_query",
        day,
        ReconcileResult(tolerance=tolerance),
    )
    report.result.source_kind = report.source
    for name in names:
        use_server = server is not None and name == "transactions"
        if erp_report is not None:
            rows = erp_report
        else:
            rows = check_query_rows(
                loaded,
                source,
                name,
                as_of=day,
                period_end=FAR_FUTURE if use_server else day,
            )
        if use_server:
            local = {k[2] for k in server if k[1] == "yerel"}
            erp = _collect(name, rows, local)
            use_server = all(k[1] in ("yerel", "doviz") for k in erp.totals)
        if use_server:
            sent, count = server, sum(v.rows for k, v in server.items() if k[1] == "yerel")
            report.against = "server"
        else:
            sent, count, local = sent_totals(loaded, source, name, as_of=day)
            if server is not None and erp_report is None and name == "transactions":
                rows = check_query_rows(loaded, source, name, as_of=day, period_end=day)
            erp = _collect(name, rows, local)
        if name == "open_items":
            kinds = {f"acik:{d}" for d in entities[name].directions}
        else:
            kinds = {k[1] for k in erp.totals}
        sent = {k: v for k, v in sent.items() if k[1] in kinds}
        report.kinds |= kinds
        report.row_count += count
        report.add_totals(erp.totals, sent)
        report.result.merge(
            compare(
                erp.totals,
                sent,
                tolerance=tolerance,
                compare_rows=erp.rows,
                compare_gross=erp.gross,
            )
        )
    return report


def card_names(loaded: LoadedConfig, source: Source, codes: set[str]) -> dict[str, str]:
    """İstenen carilerin ünvanı; cari kart sorgusu tanımlı değilse boş."""
    if not codes or not _enabled(loaded, "cari_cards"):
        return {}
    entity = loaded.config.entities["cari_cards"]
    today = datetime.now(UTC).date()
    return {
        str(row["cari_kod"]): str(row["cari_unvan"])
        for row in _mapped(loaded, source, "cari_cards", entity, today=today)
        if row.get("cari_kod") in codes and row.get("cari_unvan")
    }


def _enabled(loaded: LoadedConfig, name: str) -> bool:
    entity = loaded.config.entities.get(name)
    return entity is not None and entity.enabled
