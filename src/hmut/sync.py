"""Senkron motoru.

Akış (entity başına, kilit altında):
1. Önceki çalışmadan kalan sunucu oturumu varsa önce o sonuçlandırılır (``_resume``).
2. Mod seçilir: tam yenileme zamanı geldiyse ``full``, değilse ``delta``.
3. Sorgu(lar) parça parça okunur → eşleştirilir → yerelde sözleşmeyle doğrulanır → hash ile
   değişmeyen kayıtlar elenir (tam yenilemede elenmez) → parçalar sunucuya gönderilir.
4. Oturum kontrol toplamlarıyla kapatılır. **Cursor yalnızca sunucu oturumu ``completed`` olur ve
   tek bir eksik satır kalmazsa** ilerler; hash yalnızca kabul edilen kayda yazılır. Yerelde geçersiz,
   sunucuda reddedilen veya atlanan satır bu yüzden düzelene kadar her turda yeniden gönderilir.
5. Ağ kesilirse aynı oturumda üstel geri çekilmeyle denenir; süreç ölürse bir sonraki çalışmada
   oturum durumu sorulur, gerekirse iptal edilip aynı cursor'dan yeniden okunur. Parça gönderimi
   sunucuda (oturum, sıra, içerik hash'i) ile idempotenttir; tekrar çift kayıt üretmez.

Silinen kayıt: ``hash`` her turda, ``timestamp``/``id`` ``deletion_check`` ile bulunur ve ``iptal``
olarak gönderilir; tam yenilemede sunucu listede olmayanı pasife alır. Beklenmedik büyüklükte silme
(yanlış filtre, boş tablo) gönderilmez, eksik sayılıp bildirilir.

ERP satırları diske yazılmaz; bellekte en fazla bir parça (batch_size) tutulur.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import chain
from typing import Any

from hmut.api import ApiClient
from hmut.config import EntityConfig, LoadedConfig, period_scope
from hmut.contracts import CONTRACTS, DOCUMENT_TYPES
from hmut.database import Source
from hmut.errors import EXIT_LOCKED, EXIT_SERVER, EXIT_VALIDATION, HmutError
from hmut.mapping import MapResult, ci_get, map_row, map_rows, require_mapping, row_hash
from hmut.sqlguard import require_safe
from hmut.state import DELETED, State

MIN_TS = datetime(1900, 1, 1)
ZERO = Decimal(0)
DONE_STATUSES = {"completed", "partially_completed", "validated"}
FAILED_STATUSES = {"failed", "expired", "aborted"}
#: Sunucunun reddettiği satır oranı bunu aşarsa oturum kapatılmaz (hiçbir şey yazılmaz).
MAX_REJECT_RATIO = Decimal("0.05")
MIN_REJECT_ABSOLUTE = 50
#: Bir turda bundan fazla (ve bu oranın üstünde) kayıt silinmiş görünüyorsa silme gönderilmez.
MAX_DELETE_RATIO = Decimal("0.20")
MIN_DELETE_ABSOLUTE = 50
#: Eksik satır yüzünden tamamlanamayan tam yenileme bu aralıktan önce yeniden denenmez.
FULL_RETRY_HOURS = 24
#: Her turda tüm tabloyu okuyan yöntem bu satır sayısının üstünde ERP'yi yorar.
LARGE_SCAN_ROWS = 200_000
SNAPSHOT_PART_ROWS = 2000
#: Sunucunun görüntüyü yayınlamama nedenleri → kullanıcıya sonraki adım
_SNAPSHOT_HINTS = {
    "unexpected_drop": "Sorguyu kontrol edin; azalma gerçekse: hmut sync --entity {entity} --accept-drop",
    "unresolved_rows": "Geçersiz satırları görün: hmut logs --dead-letters",
    "unknown_caris": "cari_cards sorgusu bu carileri de döndürmeli; önce kartlar gönderilir.",
    "duplicate_rows": "Sorguda cari × para birimi (× hesap) bazında gruplayın; taksitlerde kalem_id verin.",
    "empty_snapshot": "Gerçekten kayıt yoksa connector.yaml'da empty_is_valid: true yazın.",
    "invalid_rows": "hmut logs --dead-letters",
    "stale_snapshot": "Daha yeni bir görüntü zaten yayında; işlem gerekmez.",
    "integrity_mismatch": "Sonraki çalışmada yeniden gönderilecek.",
}


@dataclass
class SyncStats:
    entity: str
    mode: str
    dry_run: bool
    rows_read: int = 0
    rows_sent: int = 0
    rows_unchanged: int = 0
    rows_invalid: int = 0
    rows_rejected: int = 0
    rows_cancelled: int = 0
    rows_new: int = 0
    rows_changed: int = 0
    #: ERP'de artık bulunmayan, iptal olarak bildirilen kayıtlar
    rows_deleted: int = 0
    #: Silinmiş görünen ama güvenlik sınırı nedeniyle bildirilmeyen kayıtlar
    deletions_held: int = 0
    #: Tam yenileme aralığından sonraki tarihli kayıtlar (delta turunda gönderilir)
    rows_deferred: int = 0
    #: Düzelene kadar yeniden gönderilecek tüm satırlar (geçersiz + reddedilen + atlanan + tutulan)
    unresolved_rows: int = 0
    untracked_rejects: bool = False
    deletion_checked: bool = False
    read_at: str | None = None
    covered_through: str | None = None
    query_ms: int = 0
    nonstandard_doc_types: set[str] = field(default_factory=set)
    chunks: int = 0
    debit_total: Decimal = Decimal("0")
    credit_total: Decimal = Decimal("0")
    currencies: set[str] = field(default_factory=set)
    date_min: str | None = None
    date_max: str | None = None
    float_columns: set[str] = field(default_factory=set)
    session_id: str | None = None
    server_status: str | None = None
    server: dict[str, Any] = field(default_factory=dict)
    duration_ms: int = 0
    warnings: list[str] = field(default_factory=list)
    fingerprint: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "entity": self.entity,
            "mode": self.mode,
            "dry_run": self.dry_run,
            "rows_read": self.rows_read,
            "rows_sent": self.rows_sent,
            "rows_unchanged": self.rows_unchanged,
            "rows_invalid": self.rows_invalid,
            "rows_rejected": self.rows_rejected,
            "rows_cancelled": self.rows_cancelled,
            "rows_new": self.rows_new,
            "rows_changed": self.rows_changed,
            "rows_deleted": self.rows_deleted,
            "deletions_held": self.deletions_held,
            "rows_deferred": self.rows_deferred,
            "unresolved_rows": self.unresolved_rows,
            "untracked_rejects": self.untracked_rejects,
            "read_at": self.read_at,
            "covered_through": self.covered_through,
            "query_ms": self.query_ms,
            "chunks": self.chunks,
            "debit_total": str(self.debit_total),
            "credit_total": str(self.credit_total),
            "currencies": sorted(self.currencies),
            "date_min": self.date_min,
            "date_max": self.date_max,
            "float_columns": sorted(self.float_columns),
            "session_id": self.session_id,
            "server_status": self.server_status,
            "server": self.server,
            "duration_ms": self.duration_ms,
            "warnings": self.warnings,
            "fingerprint": self.fingerprint,
        }


# --------------------------------------------------------------------------- cursor (saf)


def initial_cursor_id(entity: EntityConfig) -> Any:
    return -(2**62) if entity.cursor.id_type == "int" else ""


def query_params(
    entity: EntityConfig, cursor: dict[str, Any] | None, *, full: bool, today: date
) -> dict[str, Any]:
    """Sorguya bağlanacak parametreler. Değerler her zaman bind edilir, SQL'e gömülmez."""
    params: dict[str, Any] = {
        "window_start": None,
        "range_start": None,
        "range_end": today,
        "period_end": today,
    }
    if entity.rolling_window:
        params["window_start"] = today - timedelta(days=entity.rolling_window.days)
    if entity.full_refresh:
        params["range_start"] = entity.full_refresh.range_start
    cid = initial_cursor_id(entity)
    if full or not cursor:
        params.update(cursor_ts=MIN_TS, cursor_id=cid)
        return params
    if entity.strategy == "timestamp":
        ts = datetime.fromisoformat(cursor["ts"])
        lookback = entity.cursor.lookback_seconds
        if lookback:
            # Geriye örtüşme: aynı/yakın zamanda yazılan kayıtlar kaçmasın; tekrar hash ile elenir.
            params.update(cursor_ts=ts - timedelta(seconds=lookback), cursor_id=cid)
        else:
            params.update(cursor_ts=ts, cursor_id=cursor.get("id", cid))
    elif entity.strategy == "id":
        params.update(cursor_ts=MIN_TS, cursor_id=cursor.get("id", cid))
    else:
        params.update(cursor_ts=MIN_TS, cursor_id=cid)
    return params


def _comparable_ts(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed


def advance_cursor(
    entity: EntityConfig, current: dict[str, Any] | None, rows: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Okunan kaynak satırlarından yeni cursor adayı (bileşik: zaman + id)."""
    if entity.strategy not in ("timestamp", "id"):
        return current
    best_ts = _comparable_ts(current.get("ts")) if current and current.get("ts") else None
    best_id = current.get("id") if current else None
    ts_col, id_col = entity.cursor.timestamp_column, entity.cursor.id_column
    for row in rows:
        rid = ci_get(row, id_col) if id_col else None
        if entity.strategy == "id":
            if rid is not None and (best_id is None or rid > best_id):
                best_id = rid
            continue
        ts = _comparable_ts(ci_get(row, ts_col))
        if ts is None:
            continue
        if best_ts is None or (ts, _key(rid)) > (best_ts, _key(best_id)):
            best_ts, best_id = ts, rid
    if entity.strategy == "id":
        return {"id": best_id} if best_id is not None else current
    if best_ts is None:
        return current
    return {"ts": best_ts.isoformat(), "id": best_id}


def _key(value: Any) -> tuple[int, Any]:
    if value is None:
        return (0, 0)
    if isinstance(value, (int, float, Decimal)):
        return (1, value)
    return (2, str(value))


def full_refresh_due(entity: EntityConfig, last_full: dict[str, Any] | None, now: datetime) -> bool:
    if entity.strategy == "full":
        return True
    if not entity.full_refresh:
        return False
    if not last_full or not last_full.get("finished_at"):
        return True
    finished = datetime.fromisoformat(last_full["finished_at"])
    return now - finished >= timedelta(days=entity.full_refresh.every_days)


# --------------------------------------------------------------------------- motor


def write_guard(state: State, fingerprint: str) -> Callable[[], None]:
    """Uzun aktarımın her parçasından önce: duraklatma, onay ve ayar hâlâ geçerli mi?

    Heartbeat ayrı iş parçacığında (veya serviste) çalışır ve sonucu yerel duruma yazar; burada
    yalnızca o okunur.
    """

    def _check() -> None:
        last = state.get("last_heartbeat") or {}
        if state.get("paused_locally", False):
            reason = "Bağlayıcı duraklatıldı."
        elif not last.get("write_allowed"):
            reason = last.get("write_block_message") or "Panel onayı artık geçerli değil."
        elif last.get("_sent_fingerprint") not in (None, fingerprint):
            reason = "Yapılandırma aktarım sırasında değişti."
        else:
            return
        raise HmutError(
            "HMUT-SYNC-003",
            f"{reason} Aktarım durduruldu; yarım veri yazılmadı.",
            EXIT_SERVER,
            "Panelden devam ettirildiğinde kaldığı yerden sürer.",
        )

    return _check


class SyncEngine:
    def __init__(
        self,
        loaded: LoadedConfig,
        source: Source,
        api: ApiClient | None,
        state: State,
        *,
        company_id: str | None,
        guard: Callable[[], None] | None = None,
        accept_drop: bool = False,
    ):
        self.loaded = loaded
        self.cfg = loaded.config
        self.source = source
        self.api = api
        self.state = state
        self.company_id = company_id
        self.guard = guard
        #: Kullanıcı büyük silmeyi/azalmayı bilerek onayladı (`--accept-drop`)
        self.accept_drop = accept_drop
        self._guarded = False
        if api is not None:
            api.fingerprint = loaded.fingerprint

    # ------------------------------------------------------------------ ortak
    @property
    def _features(self) -> set[str]:
        return set((self.state.get("last_heartbeat") or {}).get("features") or [])

    def _check_guard(self) -> None:
        if self._guarded and self.guard is not None:
            self.guard()

    def _report(self, entity_name: str, phase: str, **fields: Any) -> None:
        """Panelde görünen çalışma durumu (yalnızca sayı ve zaman)."""
        key = f"runtime:{entity_name}"
        current = self.state.get(key) or {}
        self.state.set(key, {**current, **fields, "state": phase})

    # ------------------------------------------------------------------ giriş
    def run(
        self, entity_name: str, *, dry_run: bool, force_full: bool = False, local_only: bool = False
    ) -> SyncStats:
        if entity_name not in self.cfg.entities:
            raise HmutError("HMUT-CFG-002", f"connector.yaml'da '{entity_name}' yok.", 2)
        entity = self.cfg.entities[entity_name]
        contract = CONTRACTS[entity_name]
        if not contract.supported:
            raise HmutError(
                "HMUT-CFG-005",
                f"'{entity_name}' bu bağlayıcı sürümünde henüz desteklenmiyor.",
                2,
            )
        require_mapping(entity_name, entity.mapping)
        real = not (dry_run or local_only)
        self._guarded = real
        with self.state.lock(entity_name):
            if not local_only:
                self._resume(entity_name)
            requested = real and self.state.full_requested(entity_name)
            if requested or (real and force_full and entity_name != "transactions"):
                # "Baştan gönder": yerel izler silinir, hepsi yeniden gider
                self.state.reset_entity(entity_name)
            try:
                if entity_name == "cari_cards":
                    stats = self._run_cards(entity, dry_run=dry_run, local_only=local_only)
                elif entity_name == "period_balances":
                    stats = self._run_period_balances(
                        entity, dry_run=dry_run, local_only=local_only
                    )
                elif entity_name == "open_items":
                    stats = self._run_open_items(entity, dry_run=dry_run, local_only=local_only)
                else:
                    stats = self._run_transactions(
                        entity_name,
                        entity,
                        full=force_full or requested or self._full_due(entity_name, entity),
                        dry_run=dry_run,
                        local_only=local_only,
                    )
            except BaseException:
                self._report(entity_name, "error" if real else "idle")
                raise
            waiting = real and stats.server_status not in (None, *DONE_STATUSES)
            fields: dict[str, Any] = {}
            if real and not waiting:
                fields = {
                    "unresolved_rows": stats.unresolved_rows,
                    "query_ms": stats.query_ms,
                    "read_at": stats.read_at,
                }
                if stats.covered_through and not stats.unresolved_rows:
                    fields["covered_through"] = stats.covered_through
            self._report(entity_name, "waiting" if waiting else "idle", **fields)
            if requested and not waiting:
                self.state.clear_full(entity_name)
            return stats

    def _full_due(self, entity_name: str, entity: EntityConfig) -> bool:
        now = datetime.now(UTC)
        if not full_refresh_due(entity, self.state.last_success(entity_name, mode="full"), now):
            return False
        if entity.strategy == "full":
            return True
        partial = self.state.last_success(entity_name, mode="full_partial")
        if partial and partial.get("finished_at"):
            # Eksik satırlı tam yenileme her turda baştan denenmez; eksikler delta ile gönderilir.
            age = now - datetime.fromisoformat(partial["finished_at"])
            return age >= timedelta(hours=FULL_RETRY_HOURS)
        return True

    # ------------------------------------------------------------------ yarım kalan oturum
    def _resume(self, entity_name: str) -> None:
        """Yarım kalan çalışmayı sunucudaki oturum durumuna göre sonuçlandırır."""
        import json

        for run in self.state.unfinished_runs(entity_name):
            session_id = run.get("session_id")
            if not session_id or self.api is None:
                self.state.fail_run(
                    run["id"],
                    status="aborted",
                    code="HMUT-SYNC-002",
                    message="Önceki çalışma yarıda kaldı; yeniden okunacak.",
                )
                continue
            try:
                info = self.api.get_transaction_session(session_id)
            except HmutError as exc:
                if exc.code in ("HMUT-NET-001", "HMUT-API-003", "HMUT-AUTH-002"):
                    raise  # sonucu bilinmeyen oturum varken yeni okuma başlatılmaz
                info = {"status": "missing"}
            status = info.get("status")
            if status in ("queued", "processing"):
                raise HmutError(
                    "HMUT-SYNC-001",
                    "Önceki aktarım sunucuda hâlâ işleniyor.",
                    EXIT_LOCKED,
                    "Birkaç dakika sonra tekrar deneyin.",
                )
            if (
                status in ("completed", "partially_completed")
                and run.get("status") == "sending"
                and not run["dry_run"]
            ):
                cursor = (
                    json.loads(run["cursor_candidate"]) if run.get("cursor_candidate") else None
                )
                stats = json.loads(run["stats"]) if run.get("stats") else {}
                self._settle(run, entity_name, info, stats, cursor)
                continue
            if status == "open":
                self.api.abort_transaction_session(session_id)
            self.state.fail_run(
                run["id"],
                status="aborted",
                code="HMUT-SYNC-002",
                message=f"Önceki oturum sonuçlanmadı ({status}); yeniden okunacak.",
            )

    def _settle(
        self,
        run: dict[str, Any],
        entity_name: str,
        info: dict[str, Any],
        stats: dict[str, Any],
        candidate: dict[str, Any] | None,
    ) -> int:
        """İşlenmiş oturumu yerel duruma yansıtır; düzeltilmesi gereken satır sayısını döner.

        Kabul edilmeyen kaydın izi yazılmaz. Sunucu hangi kaydı atladığını tam bildirmediyse hiçbir
        iz yazılmaz (fazladan gönderim zararsızdır, kayıp satır değildir). Eksik varken cursor
        ilerlemez.
        """
        skipped = int(info.get("skipped") or 0)
        rejected = max(int(info.get("rejected_rows") or 0), int(stats.get("rows_rejected") or 0))
        errors = info.get("errors") or []
        if stats.get("untracked_rejects") or (skipped and len(errors) < rejected + skipped):
            self.state.unstage_hashes(run["id"], None)
        elif errors:
            self.state.unstage_hashes(
                run["id"], [str(e["erp_kayit_id"]) for e in errors if e.get("erp_kayit_id")]
            )
        if skipped:
            self.state.add_dead_letters(
                run["id"],
                entity_name,
                [
                    {
                        "kayit_id": e.get("erp_kayit_id"),
                        "alan": e.get("alan"),
                        "hata": e.get("hata"),
                    }
                    for e in errors[-skipped:]
                ],
            )
        unresolved = (
            int(stats.get("rows_invalid") or 0)
            + int(stats.get("deletions_held") or 0)
            + rejected
            + skipped
        )
        stats.update(server_status=info.get("status"), unresolved_rows=unresolved)
        incomplete = bool(unresolved) or info.get("status") != "completed"
        self.state.complete_run(
            run["id"],
            entity_name,
            cursor=None if unresolved or stats.get("rows_deferred") else candidate,
            stats=stats,
            mode="full_partial" if run["mode"] == "full" and incomplete else None,
        )
        return unresolved

    # ------------------------------------------------------------------ okuma + eşleştirme
    def _read(
        self,
        entity_name: str,
        entity: EntityConfig,
        stats: SyncStats,
        *,
        full: bool,
        extra_params: dict[str, Any] | None = None,
        as_of: date | None = None,
    ) -> Iterator[tuple[int, list[dict[str, Any]], MapResult]]:
        """(sorgu sırası, kaynak satırlar, eşlenmiş sonuç) parça parça; dönem tabloları sırayla."""
        dialect = self.cfg.source.dialect
        today = datetime.now(UTC).date()
        cursor = None if full else self.state.cursor(entity_name)
        params = query_params(entity, cursor, full=full, today=today)
        params.update(extra_params or {})
        queries = []
        if full and entity.full_refresh and entity.full_refresh.query_file:
            queries.append(entity.full_refresh.query_file)
        else:
            queries.append(entity.query_file)
        if not full and entity.rolling_window:
            queries.append(entity.rolling_window.query_file)
        number = 0
        for rel in queries:
            strategy = entity.strategy if rel == entity.query_file else None
            for sql in self.loaded.renderings(
                rel, as_of=as_of or today, scope=period_scope(entity_name, entity)
            ):
                require_safe(sql, dialect, strategy=strategy)
                number += 1
                batches = self.source.stream(sql, params)
                while True:
                    started = time.monotonic()
                    raw_rows = next(batches, None)
                    stats.query_ms += int((time.monotonic() - started) * 1000)
                    if raw_rows is None:
                        break
                    yield number, raw_rows, map_rows(entity_name, entity.mapping, raw_rows)

    def _invalid(
        self, run: dict[str, Any], entity_name: str, stats: SyncStats, errors: list[dict]
    ) -> None:
        stats.rows_invalid += len(errors)
        self.state.add_dead_letters(run["id"], entity_name, errors)

    def _reference_time(self, stats: SyncStats, read_at: datetime) -> datetime:
        """Verinin ait olduğu an: okuma başlangıcı veya (dosya kaynağında) dışa aktarım anı."""
        as_of = self.source.data_as_of()
        reference = min(read_at, as_of) if as_of else read_at
        stats.read_at = reference.isoformat()
        # Kapanmamış gün tam değildir: kapsam bir önceki gündür.
        stats.covered_through = (reference.date() - timedelta(days=1)).isoformat()
        return reference

    @staticmethod
    def _range_side(entity: EntityConfig, row: dict[str, Any], today: date) -> str:
        fr = entity.full_refresh
        value = row.get(fr.date_field if fr else "belge_tarihi")
        value = value or row.get("kayit_tarihi") or row.get("belge_tarihi")
        if not value:
            return "in"
        day = date.fromisoformat(str(value)[:10])
        if fr and day < fr.range_start:
            return "before"
        return "after" if day > today else "in"

    # ------------------------------------------------------------------ hareketler
    def _run_transactions(
        self, entity_name: str, entity: EntityConfig, *, full: bool, dry_run: bool, local_only: bool
    ) -> SyncStats:
        started = time.monotonic()
        mode = "full" if full else "delta"
        stats = SyncStats(entity_name, mode, dry_run, fingerprint=self.loaded.fingerprint)
        run = self.state.start_run(entity_name, mode, dry_run)
        read_at = datetime.now(UTC)
        today = read_at.date()
        candidate = None if full else self.state.cursor(entity_name)
        session_id: str | None = None
        seen: dict[str, tuple[int, str]] = {}
        staged: list[tuple[str, str]] = []
        batch: list[dict[str, Any]] = []
        self._report(entity_name, "reading", progress_rows=0)

        def _flush() -> None:
            nonlocal batch, staged
            if batch:
                rejected = self._send(session_id, stats.chunks + 1, batch, stats, run, entity_name)
                stats.chunks += 1
                # Reddedilen kaydın izi tutulmaz: düzeltilene kadar her turda yeniden gider
                staged = [(rid, h) for rid, h in staged if rid not in rejected]
            self.state.stage_hashes(run["id"], entity_name, staged)
            batch, staged = [], []

        def _queue(row: dict[str, Any], digest: str) -> None:
            self._account(stats, row)
            staged.append((row["erp_kayit_id"], digest))
            batch.append(row)
            if len(batch) >= entity.batch_size:
                _flush()

        try:
            # İlk parça oturumdan önce okunur: ERP'ye ulaşılamıyorsa sunucuda oturum açılmaz ve
            # dosya kaynağında verinin ait olduğu an belli olur.
            stream = self._read(entity_name, entity, stats, full=full)
            first = next(stream, None)
            reference = self._reference_time(stats, read_at)
            if not local_only:
                self._check_guard()
                session_id = self._open_session(
                    entity, run, stats, full=full, today=today, reference=reference
                )
                stats.session_id = session_id
                self.state.update_run(run["id"], session_id=session_id, status="running")
            for number, raw_rows, mapped in chain([first] if first else [], stream):
                stats.rows_read += len(raw_rows)
                stats.float_columns |= mapped.float_columns
                self._invalid(run, entity_name, stats, mapped.errors)
                candidate = advance_cursor(entity, candidate, raw_rows)
                known = self.state.known_hashes(
                    entity_name, [r["erp_kayit_id"] for r in mapped.rows]
                )
                for row in mapped.rows:
                    rid = row["erp_kayit_id"]
                    digest = row_hash(row)
                    if rid in seen:
                        before = seen[rid]
                        if before[0] == number and before[1] != digest[:16]:
                            # Aynı sorguda aynı kimlikle farklı satır: biri kaybolurdu
                            self._invalid(run, entity_name, stats, [_duplicate_error(rid)])
                        continue  # pencere sorgusu ile ana sorgunun örtüşmesi
                    seen[rid] = (number, digest[:16])
                    if full:
                        side = self._range_side(entity, row, today)
                        stats.rows_deferred += side == "after"
                        if side != "in":
                            continue
                    previous = known.get(rid)
                    if not full and previous == digest:
                        stats.rows_unchanged += 1
                        continue
                    stats.rows_new += previous is None
                    stats.rows_changed += previous is not None and previous != digest
                    stats.rows_cancelled += row.get("islem") == "iptal"
                    _queue(row, digest)
                self._report(entity_name, "sending", progress_rows=stats.rows_read)
            if full:
                if stats.rows_sent + len(batch) == 0 and not local_only:
                    raise _empty_source()
            else:
                self._queue_deletions(entity_name, entity, run, stats, set(seen), _queue)
            _flush()
            self._collect_warnings(entity, stats)
            stats.duration_ms = int((time.monotonic() - started) * 1000)
            stats.unresolved_rows = stats.rows_invalid + stats.rows_rejected + stats.deletions_held
            if local_only:
                self.state.fail_run(
                    run["id"], status="local", code=None, message=None, stats=stats.as_dict()
                )
                return stats
            self._check_reject_ratio(stats)
            self._check_guard()
            self.state.update_run(
                run["id"], status="sending", cursor_candidate=candidate, stats=stats.as_dict()
            )
            self.api.finalize_transaction_session(
                session_id,
                {
                    "toplam_parca": stats.chunks,
                    "toplam_satir": stats.rows_sent,
                    "toplam_borc": str(stats.debit_total),
                    "toplam_alacak": str(stats.credit_total),
                    "eksik_satir": stats.rows_invalid + stats.deletions_held,
                },
            )
            self._report(entity_name, "waiting")
            info = self._wait_session(session_id)
            return self._finish_transactions(
                entity_name, run, stats, info, candidate, seen, started
            )
        except HmutError as exc:
            stats.duration_ms = int((time.monotonic() - started) * 1000)
            if exc.code == "HMUT-NET-001" and session_id:
                # Ağ yok: çalışma açık kalır; bağlantı gelince _resume oturumu sonuçlandırır
                # (kapanmışsa tamamlar, açıksa iptal edip aynı cursor'dan yeniden okur).
                self.state.update_run(run["id"], error_code=exc.code, stats=stats.as_dict())
                raise
            if session_id and self.api:
                self.api.abort_transaction_session(session_id)
            self.state.fail_run(
                run["id"],
                status="failed",
                code=exc.code,
                message=exc.message,
                stats=stats.as_dict(),
            )
            raise
        except Exception as exc:
            if session_id and self.api:
                self.api.abort_transaction_session(session_id)
            self.state.fail_run(
                run["id"],
                status="failed",
                code="HMUT-INTERNAL",
                message=type(exc).__name__,
                stats=stats.as_dict(),
            )
            raise

    def _finish_transactions(
        self,
        entity_name: str,
        run: dict[str, Any],
        stats: SyncStats,
        info: dict[str, Any],
        candidate: dict[str, Any] | None,
        seen: dict[str, tuple[int, str]],
        started: float,
    ) -> SyncStats:
        stats.server_status = info.get("status")
        stats.server = {
            k: info.get(k)
            for k in (
                "upserted",
                "cancelled",
                "skipped",
                "deactivated",
                "rejected_rows",
                "consistency_warning_count",
                "error_code",
            )
            if info.get(k) is not None
        }
        stats.warnings += [str(w)[:300] for w in info.get("uyarilar") or []]
        stats.duration_ms = int((time.monotonic() - started) * 1000)
        if stats.server_status in FAILED_STATUSES:
            raise HmutError(
                "HMUT-API-001",
                f"Sunucu aktarımı tamamlayamadı ({stats.server_status}).",
                EXIT_SERVER,
                details={"server_code": info.get("error_code")},
            )
        if stats.server_status not in DONE_STATUSES:
            # hâlâ işleniyor: çalışma 'sending' kalır; sonraki çalışmada _resume tamamlar
            return stats
        if stats.dry_run:
            self.state.fail_run(
                run["id"], status="dry_run", code=None, message=None, stats=stats.as_dict()
            )
            return stats
        partially = stats.server_status == "partially_completed"
        payload = stats.as_dict()
        stats.unresolved_rows = self._settle(run, entity_name, info, payload, candidate)
        if stats.unresolved_rows:
            stats.warnings.append(
                f"{stats.unresolved_rows} satır aktarılamadı; düzelene kadar yeniden gönderilecek. "
                "Ayrıntı: hmut logs --dead-letters"
            )
        elif partially:
            stats.warnings.append(
                "Sunucu tam yenilemede toplu pasife almayı güvenlik nedeniyle atladı."
            )
        if stats.deletion_checked:
            self.state.set(f"deletion_check:{entity_name}", stats.read_at)
        if stats.mode == "full" and (partially or stats.unresolved_rows):
            stats.mode = "full_partial"
        elif stats.mode == "full":
            # Sunucu listede olmayanı pasife aldı; yerel izler de aynı duruma gelir
            self.state.mark_deleted(entity_name, self.state.live_ids(entity_name) - set(seen))
        return stats

    # ------------------------------------------------------------------ silinen kayıtlar
    def _queue_deletions(
        self,
        entity_name: str,
        entity: EntityConfig,
        run: dict[str, Any],
        stats: SyncStats,
        seen: set[str],
        queue: Callable[[dict[str, Any], str], None],
    ) -> None:
        live = self.state.live_ids(entity_name)
        if not live:
            return
        if entity.strategy in ("hash", "full"):
            if stats.rows_read == 0:
                raise _empty_source()
            present = seen
        elif entity.deletion_check:
            last = self.state.get(f"deletion_check:{entity_name}")
            due = timedelta(hours=entity.deletion_check.every_hours)
            if last and datetime.now(UTC) - datetime.fromisoformat(last) < due:
                return
            present = seen | self._present_ids(entity_name, entity, run, stats)
        else:
            return
        if stats.rows_invalid:
            return  # okunamayan satır silinmiş sanılmasın
        missing = sorted(live - present)
        limit = max(Decimal(MIN_DELETE_ABSOLUTE), MAX_DELETE_RATIO * len(live))
        if len(missing) > limit and not self.accept_drop:
            stats.deletions_held = len(missing)
            stats.warnings.append(
                f"{len(missing)} kayıt ERP sorgusunda artık yok; beklenmedik büyüklükte olduğu için "
                "silinmedi. Sorguyu kontrol edin; silme gerçekse: "
                f"hmut sync --entity {entity_name} --accept-drop"
            )
            return
        for rid in missing:
            stats.rows_deleted += 1
            stats.rows_cancelled += 1
            queue({"erp_kayit_id": rid, "islem": "iptal"}, DELETED)
        stats.deletion_checked = bool(entity.deletion_check)

    def _present_ids(
        self, entity_name: str, entity: EntityConfig, run: dict[str, Any], stats: SyncStats
    ) -> set[str]:
        rel = entity.deletion_check.query_file
        today = datetime.now(UTC).date()
        params = query_params(entity, None, full=True, today=today)
        spec = {"erp_kayit_id": entity.mapping["erp_kayit_id"]}
        ids: set[str] = set()
        read = 0
        for sql in self.loaded.renderings(
            rel, as_of=today, scope=period_scope(entity_name, entity)
        ):
            require_safe(sql, self.cfg.source.dialect)
            for raw_rows in self.source.stream(sql, params):
                read += len(raw_rows)
                for raw in raw_rows:
                    rid = map_row(entity_name, spec, raw, set()).get("erp_kayit_id")
                    if rid:
                        ids.add(str(rid))
        if not read:
            raise _empty_source()
        return ids

    def _collect_warnings(self, entity: EntityConfig, stats: SyncStats) -> None:
        if stats.float_columns:
            stats.warnings.append(
                "Tutar kolonları float dönüyor ("
                + ", ".join(sorted(stats.float_columns))
                + "); 2 haneye yuvarlandı. SQL'de CAST(... AS DECIMAL(18,2)) önerilir."
            )
        if stats.nonstandard_doc_types:
            stats.warnings.append(
                "Standart olmayan belge türü: "
                + ", ".join(sorted(stats.nonstandard_doc_types)[:10])
                + ". Eşleştirmede map ile standart türlere çevirin."
            )
        if entity.strategy in ("hash", "full") and stats.rows_read > LARGE_SCAN_ROWS:
            stats.warnings.append(
                f"Her turda {stats.rows_read} satır okunuyor. Değişiklik zamanı kolonu varsa "
                "timestamp + deletion_check ERP'yi daha az yorar."
            )

    def _open_session(
        self,
        entity: EntityConfig,
        run: dict,
        stats: SyncStats,
        *,
        full: bool,
        today: date,
        reference: datetime,
    ) -> str:
        payload: dict[str, Any] = {
            "company_id": self.company_id,
            "mode": "full" if full else "delta",
            "dry_run": stats.dry_run,
            "source_system": (self.cfg.erp_type or f"hmut-{self.cfg.source.dialect}")[:50],
            "kapsam_bitis": stats.covered_through,
            "okuma_zamani": reference.isoformat(),
        }
        if entity.history:
            payload.update(
                gecmis_baslangic=entity.history.start.isoformat(),
                devir_dahil=entity.history.opening_included,
            )
        if full:
            start = entity.full_refresh.range_start if entity.full_refresh else date(2000, 1, 1)
            payload.update(aralik_baslangic=start.isoformat(), aralik_bitis=today.isoformat())
        info = self.api.open_transaction_session(payload, run["idempotency_key"])
        return str(info["session_id"])

    def _send(
        self,
        session_id: str | None,
        seq: int,
        batch: list[dict],
        stats: SyncStats,
        run: dict,
        entity_name: str,
    ) -> set[str]:
        stats.rows_sent += len(batch)
        if session_id is None:  # local_only
            return set()
        self._check_guard()
        response = self.api.put_transaction_chunk(session_id, seq, batch)
        errors = response.get("errors") or []
        rejected = int(response.get("rejected_rows") or 0)
        stats.rows_rejected += rejected
        self.state.add_dead_letters(
            run["id"],
            entity_name,
            [
                {"kayit_id": e.get("erp_kayit_id"), "alan": e.get("alan"), "hata": e.get("hata")}
                for e in errors
            ],
        )
        ids = {str(i) for i in response.get("rejected_ids") or []}
        ids |= {str(e["erp_kayit_id"]) for e in errors if e.get("erp_kayit_id") is not None}
        if rejected > len(ids):
            stats.untracked_rejects = True  # hangileri olduğu belirsiz: hiçbir iz yazılmaz
        for warning in response.get("uyarilar") or []:
            if warning not in stats.warnings and len(stats.warnings) < 20:
                stats.warnings.append(str(warning)[:300])
        return ids

    def _check_reject_ratio(self, stats: SyncStats) -> None:
        bad = stats.rows_rejected + stats.rows_invalid
        total = max(stats.rows_read, 1)
        if bad > MIN_REJECT_ABSOLUTE and Decimal(bad) / Decimal(total) > MAX_REJECT_RATIO:
            raise HmutError(
                "HMUT-VAL-001",
                f"Satırların %{(Decimal(bad) * 100 / total):.1f}'i geçersiz; aktarım güvenlik "
                "nedeniyle kapatılmadı (hiçbir şey yazılmadı).",
                EXIT_VALIDATION,
                "Hataları görün: hmut logs --dead-letters",
            )

    def _wait_session(self, session_id: str, timeout: float = 120.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        delay = 1.0
        info: dict[str, Any] = {}
        while time.monotonic() < deadline:
            info = self.api.get_transaction_session(session_id)
            if info.get("status") in DONE_STATUSES | FAILED_STATUSES:
                return info
            self.api.sleep(delay)
            delay = min(delay * 2, 10.0)
        return info

    @staticmethod
    def _account(stats: SyncStats, row: dict[str, Any]) -> None:
        stats.debit_total += Decimal(str(row.get("borc") or "0"))
        stats.credit_total += Decimal(str(row.get("alacak") or "0"))
        if row.get("para_birimi"):
            stats.currencies.add(row["para_birimi"])
        if row.get("doviz_cinsi"):
            stats.currencies.add(row["doviz_cinsi"])
        kind = row.get("belge_turu")
        if kind and kind.upper() not in DOCUMENT_TYPES and len(stats.nonstandard_doc_types) < 50:
            stats.nonstandard_doc_types.add(kind)
        d = row.get("belge_tarihi") or row.get("kayit_tarihi")
        if d:
            stats.date_min = min(filter(None, [stats.date_min, d]))
            stats.date_max = max(filter(None, [stats.date_max, d]))

    # ------------------------------------------------------------------ cari kartlar
    def _run_cards(self, entity: EntityConfig, *, dry_run: bool, local_only: bool) -> SyncStats:
        """Cari kartlar: değişen kartlar ``cari-balance-sync`` ile (bakiyesiz) 200'lük isteklerle.

        Sunucuda bu uçta dry_run yoktur; dry-run ve onaysız durumda yalnızca yerel doğrulama yapılır.
        """
        started = time.monotonic()
        stats = SyncStats("cari_cards", "delta", dry_run, fingerprint=self.loaded.fingerprint)
        run = self.state.start_run("cari_cards", "delta", dry_run)
        send = not (dry_run or local_only)
        staged: list[tuple[str, str]] = []
        self._report("cari_cards", "reading", progress_rows=0)
        try:
            batch: list[dict[str, Any]] = []
            seq = 0
            for _, raw_rows, mapped in self._read("cari_cards", entity, stats, full=False):
                stats.rows_read += len(raw_rows)
                stats.rows_invalid += len(mapped.errors)
                self.state.add_dead_letters(run["id"], "cari_cards", mapped.errors)
                ids = [r.get("cari_kod") or r.get("vkn") for r in mapped.rows]
                known = self.state.known_hashes("cari_cards", [i for i in ids if i])
                for row in mapped.rows:
                    rid = row.get("cari_kod") or row.get("vkn")
                    digest = row_hash(row)
                    if known.get(rid) == digest:
                        stats.rows_unchanged += 1
                        continue
                    stats.rows_new += 1 if rid not in known else 0
                    stats.rows_changed += 1 if rid in known else 0
                    staged.append((rid, digest))
                    batch.append(row)
                    if len(batch) >= CONTRACTS["cari_cards"].max_per_request:
                        seq += 1
                        self._send_cards(batch, run, seq, stats, send)
                        batch = []
            if batch:
                seq += 1
                self._send_cards(batch, run, seq, stats, send)
            stats.chunks = seq
            stats.unresolved_rows = stats.rows_invalid
            stats.duration_ms = int((time.monotonic() - started) * 1000)
            if send:
                self.state.stage_hashes(run["id"], "cari_cards", staged)
                self.state.complete_run(run["id"], "cari_cards", cursor=None, stats=stats.as_dict())
            else:
                self.state.fail_run(
                    run["id"],
                    status="dry_run" if dry_run else "local",
                    code=None,
                    message=None,
                    stats=stats.as_dict(),
                )
            return stats
        except HmutError as exc:
            self.state.fail_run(
                run["id"],
                status="failed",
                code=exc.code,
                message=exc.message,
                stats=stats.as_dict(),
            )
            raise

    def _send_cards(
        self, batch: list[dict], run: dict, seq: int, stats: SyncStats, send: bool
    ) -> None:
        stats.rows_sent += len(batch)
        if not send:
            return
        self._check_guard()
        self._report("cari_cards", "sending", progress_rows=stats.rows_sent)
        key = str(uuid.uuid5(uuid.UUID(run["idempotency_key"]), str(seq)))
        self.api.push_cari_cards(
            {
                "company_id": self.company_id,
                "source_system": (self.cfg.erp_type or "hmut")[:50],
                "items": batch,
            },
            key,
        )

    # ------------------------------------------------------------------ tam görüntü (ortak)
    def _publish_snapshot(
        self,
        entity_name: str,
        opening: dict[str, Any],
        rows: list[dict[str, Any]],
        totals: dict[str, Decimal],
        stats: SyncStats,
        *,
        invalid: int,
    ) -> None:
        """Parçalar yüklenir, görüntü kontrol toplamlarıyla tek adımda yayınlanır.

        Yarıda kalırsa veya sunucu yayınlamazsa önceki görüntü aynen geçerlidir.
        """
        self._check_guard()
        self._report(entity_name, "sending", progress_rows=0)
        info = self.api.open_snapshot(
            {
                "company_id": self.company_id,
                "source_system": (self.cfg.erp_type or "hmut")[:50],
                "okuma_zamani": stats.read_at,
                **opening,
            }
        )
        upload = str(info["id"])
        try:
            size = min(SNAPSHOT_PART_ROWS, int(info.get("max_part_rows") or SNAPSHOT_PART_ROWS))
            parts = 0
            for start in range(0, len(rows), size):
                self._check_guard()
                parts += 1
                response = self.api.put_snapshot_part(upload, parts, rows[start : start + size])
                for warning in response.get("uyarilar") or []:
                    if warning not in stats.warnings:
                        stats.warnings.append(str(warning)[:300])
                self._report(entity_name, "sending", progress_rows=start + size)
            self._check_guard()
            self.api.finalize_snapshot(
                upload,
                {
                    "toplam_parca": parts,
                    "toplam_satir": len(rows),
                    "toplamlar": {k: str(v) for k, v in sorted(totals.items())},
                    "bos_beyan": not rows,
                    "eksik_satir": invalid,
                    "dusus_onayi": self.accept_drop,
                },
            )
            stats.chunks += parts
        except HmutError as exc:
            if exc.code != "HMUT-NET-001":
                self.api.abort_snapshot(upload)
            code = exc.details.get("server_code")
            if code in _SNAPSHOT_HINTS:
                raise HmutError(
                    "HMUT-SYNC-004",
                    f"{exc.message} Önceki veri geçerli kalıyor.",
                    EXIT_SERVER,
                    _SNAPSHOT_HINTS[code].format(entity=entity_name),
                    exc.details,
                ) from exc
            raise

    def _snapshot_run(
        self,
        entity_name: str,
        entity: EntityConfig,
        body: Callable[[SyncStats, dict[str, Any], bool], list[tuple[str, str]]],
        *,
        dry_run: bool,
        local_only: bool,
    ) -> SyncStats:
        """Tam görüntü gönderen entity'lerin ortak çalışma kaydı."""
        started = time.monotonic()
        stats = SyncStats(entity_name, "full", dry_run, fingerprint=self.loaded.fingerprint)
        run = self.state.start_run(entity_name, "full", dry_run)
        send = not (dry_run or local_only)
        self._report(entity_name, "reading", progress_rows=0)
        try:
            stats.read_at = datetime.now(UTC).isoformat()
            staged = body(stats, run, send)
            stats.unresolved_rows = stats.rows_invalid
            stats.duration_ms = int((time.monotonic() - started) * 1000)
            if send:
                self.state.stage_hashes(run["id"], entity_name, staged)
                self.state.complete_run(run["id"], entity_name, cursor=None, stats=stats.as_dict())
            else:
                self.state.fail_run(
                    run["id"],
                    status="dry_run" if dry_run else "local",
                    code=None,
                    message=None,
                    stats=stats.as_dict(),
                )
            return stats
        except HmutError as exc:
            stats.unresolved_rows = stats.rows_invalid
            if send and stats.rows_invalid:
                self._report(entity_name, "error", unresolved_rows=stats.rows_invalid)
            self.state.fail_run(
                run["id"],
                status="failed",
                code=exc.code,
                message=exc.message,
                stats=stats.as_dict(),
            )
            raise

    def _snapshot_rows(
        self,
        entity_name: str,
        entity: EntityConfig,
        stats: SyncStats,
        run: dict[str, Any],
        *,
        period_end: date | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Görüntünün bütün satırları ve bu okumadaki geçersiz satır sayısı."""
        rows: list[dict[str, Any]] = []
        before = stats.rows_invalid
        extra = {"period_end": period_end} if period_end else None
        for _, raw_rows, mapped in self._read(
            entity_name, entity, stats, full=True, extra_params=extra, as_of=period_end
        ):
            stats.rows_read += len(raw_rows)
            self._invalid(run, entity_name, stats, mapped.errors)
            rows += mapped.rows
        self._reference_time(stats, datetime.fromisoformat(stats.read_at))
        return rows, stats.rows_invalid - before

    def _confirm_empty(
        self, entity_name: str, entity: EntityConfig, *, period_end: date | None = None
    ) -> bool:
        """Boş sonuç yalnızca yapılandırmada geçerli sayılıyorsa ve ikinci okuma da boşsa beyan edilir."""
        if not entity.empty_is_valid or "snapshots" not in self._features:
            return False
        probe = SyncStats(entity_name, "full", True)
        extra = {"period_end": period_end} if period_end else None
        return all(
            not raw_rows
            for _, raw_rows, _ in self._read(
                entity_name, entity, probe, full=True, extra_params=extra, as_of=period_end
            )
        )

    # ------------------------------------------------------------------ dönem bakiyeleri
    def _run_period_balances(
        self, entity: EntityConfig, *, dry_run: bool, local_only: bool
    ) -> SyncStats:
        """Bakiye + Açık Kalem modu: her dönem için tam bakiye görüntüsü.

        Bugünün ayı (bugüne kadar) ve ``periods_back`` önceki ay sonu için sorgu ``:period_end``
        ile çalışır. Değişmeyen dönem gönderilmez. Boş dönem, gerçekten boş olduğu beyan edilmedikçe
        kapatılmaz.
        """

        def _body(stats: SyncStats, run: dict[str, Any], send: bool) -> list[tuple[str, str]]:
            staged: list[tuple[str, str]] = []
            for period_end in period_ends(datetime.now(UTC).date(), entity.periods_back):
                donem = period_end.strftime("%Y-%m")
                rows, invalid = self._snapshot_rows(
                    "period_balances", entity, stats, run, period_end=period_end
                )
                value_date = min(period_end, date.fromisoformat(stats.read_at[:10]))
                if value_date.strftime("%Y-%m") != donem:
                    stats.warnings.append(
                        f"{donem}: dışa aktarım dosyası bu aydan eski; bu dönem gönderilmedi."
                    )
                    continue
                totals: dict[str, Decimal] = {}
                for row in rows:
                    amount = Decimal(str(row["tutar"]))
                    totals[row["para_birimi"]] = totals.get(row["para_birimi"], ZERO) + amount
                    stats.debit_total += max(amount, ZERO)
                    stats.credit_total += max(-amount, ZERO)
                    stats.currencies.add(row["para_birimi"])
                if (
                    not rows
                    and not invalid
                    and not self._confirm_empty("period_balances", entity, period_end=period_end)
                ):
                    stats.warnings.append(
                        f"{donem}: sorgu bakiye döndürmedi; bu dönem gönderilmedi (mevcut "
                        "bakiyeler korunur)."
                    )
                    continue
                rows.sort(
                    key=lambda r: (
                        r.get("cari_kod") or r.get("vkn") or "",
                        r["para_birimi"],
                        r.get("muhasebe_hesabi") or "",
                    )
                )
                digest = row_hash(
                    {"donem": donem, "gun": value_date.isoformat(), "rows": rows, "v": 2}
                )
                known = self.state.known_hashes("period_balances", [donem])
                if not invalid and known.get(donem) == digest:
                    stats.rows_unchanged += len(rows)
                    continue
                stats.rows_sent += len(rows)
                stats.date_max = max(filter(None, [stats.date_max, period_end.isoformat()]))
                stats.date_min = min(filter(None, [stats.date_min, period_end.isoformat()]))
                if not send:
                    continue
                snapshot = str(uuid.uuid5(uuid.UUID(run["idempotency_key"]), donem))
                if "snapshots" in self._features:
                    self._publish_snapshot(
                        "period_balances",
                        {
                            "tur": "donem_bakiyesi",
                            "snapshot_id": snapshot,
                            "donem": donem,
                            "deger_tarihi": value_date.isoformat(),
                        },
                        [{k: v for k, v in r.items() if k in _BALANCE_FIELDS} for r in rows],
                        totals,
                        stats,
                        invalid=invalid,
                    )
                else:
                    self._push_legacy_balances(donem, snapshot, rows, invalid, stats)
                staged.append((donem, digest))
            return staged

        return self._snapshot_run(
            "period_balances", entity, _body, dry_run=dry_run, local_only=local_only
        )

    def _push_legacy_balances(
        self,
        donem: str,
        snapshot: str,
        rows: list[dict[str, Any]],
        invalid: int,
        stats: SyncStats,
    ) -> None:
        """Parçalı görüntüyü desteklemeyen eski sunucu (cari başına gruplu istek + finalize)."""
        if invalid or not rows:
            raise _incomplete_snapshot(invalid)
        grouped: dict[str, dict[str, Any]] = {}
        for row in rows:
            item = grouped.setdefault(
                row.get("cari_kod") or row.get("vkn"),
                {
                    k: row[k]
                    for k in ("cari_kod", "vkn", "cari_unvan", "email", "cari_tipi")
                    if row.get(k)
                }
                | {"bakiye": []},
            )
            item["bakiye"].append(
                {k: row[k] for k in ("tutar", "para_birimi", "muhasebe_hesabi") if row.get(k)}
            )
        items = list(grouped.values())
        size = CONTRACTS["period_balances"].max_per_request
        for seq, start in enumerate(range(0, len(items), size), start=1):
            self._check_guard()
            self.api.push_period_balances(
                {
                    "company_id": self.company_id,
                    "donem": donem,
                    "snapshot_id": snapshot,
                    "source_system": (self.cfg.erp_type or "hmut")[:50],
                    "items": items[start : start + size],
                },
                str(uuid.uuid5(uuid.UUID(snapshot), str(seq))),
            )
            stats.chunks += 1
        self.api.finalize_period_balances(
            {"company_id": self.company_id, "donem": donem, "snapshot_id": snapshot}
        )

    # ------------------------------------------------------------------ açık kalemler
    def _run_open_items(
        self, entity: EntityConfig, *, dry_run: bool, local_only: bool
    ) -> SyncStats:
        """Açık alacak/borç kalemleri: kapsamdaki yönlerin TAM listesi.

        Hangi kalemin açık olduğuna sorgu karar verir; liste olduğu gibi gönderilir. Kapsamdaki bir
        yön boşsa ve ``empty_is_valid`` denmediyse gönderim yapılmaz (mevcut kalemler kapanmasın).
        """

        def _body(stats: SyncStats, run: dict[str, Any], send: bool) -> list[tuple[str, str]]:
            found, invalid = self._snapshot_rows("open_items", entity, stats, run)
            items = [r for r in found if r["yon"] in entity.directions]
            totals: dict[str, Decimal] = {}
            for row in items:
                amount = Decimal(str(row["tutar"]))
                key = f"{row['yon']}:{row['para_birimi']}"
                totals[key] = totals.get(key, ZERO) + amount
                if row["yon"] == "alacak":
                    stats.debit_total += amount
                else:
                    stats.credit_total += amount
                stats.currencies.add(row["para_birimi"])
                d = row.get("vade_tarihi") or row.get("belge_tarihi")
                if d:
                    stats.date_min = min(filter(None, [stats.date_min, d]))
                    stats.date_max = max(filter(None, [stats.date_max, d]))
            empty = [d for d in entity.directions if not any(i["yon"] == d for i in items)]
            if empty and not invalid:
                confirmed = (
                    self._confirm_empty("open_items", entity)
                    if not found
                    else entity.empty_is_valid and "snapshots" in self._features
                )
                if not confirmed:
                    raise HmutError(
                        "HMUT-SYNC-002",
                        f"Sorgu hiç açık {' ve '.join(empty)} kalemi döndürmedi; güvenlik nedeniyle "
                        "gönderilmedi (mevcut kalemler korunur).",
                        EXIT_VALIDATION,
                        "Gerçekten kalem olmayabiliyorsa empty_is_valid: true yazın; bu yön hiç "
                        "gönderilmeyecekse directions'tan çıkarın.",
                    )
            self._check_reject_ratio(stats)
            items.sort(
                key=lambda r: (
                    r["yon"],
                    r.get("cari_kod") or "",
                    r["belge_no"],
                    r.get("kalem_id") or "",
                    r.get("vade_tarihi") or "",
                )
            )
            today = stats.read_at[:10]
            digest = row_hash(
                {"kapsam": sorted(entity.directions), "gun": today, "items": items, "v": 2}
            )
            if (
                not invalid
                and self.state.known_hashes("open_items", ["list"]).get("list") == digest
            ):
                stats.rows_unchanged = len(items)
                return []
            stats.rows_sent = len(items)
            if not send:
                return []
            if "snapshots" in self._features:
                self._publish_snapshot(
                    "open_items",
                    {
                        "tur": "acik_kalem",
                        "snapshot_id": run["idempotency_key"],
                        "deger_tarihi": today,
                        "kapsam": sorted(entity.directions),
                    },
                    items,
                    totals,
                    stats,
                    invalid=invalid,
                )
            else:
                self._push_legacy_open_items(entity, items, invalid, today, run, stats)
            return [("list", digest)]

        return self._snapshot_run(
            "open_items", entity, _body, dry_run=dry_run, local_only=local_only
        )

    def _push_legacy_open_items(
        self,
        entity: EntityConfig,
        items: list[dict[str, Any]],
        invalid: int,
        today: str,
        run: dict[str, Any],
        stats: SyncStats,
    ) -> None:
        if invalid:
            raise _incomplete_snapshot(invalid)
        limit = CONTRACTS["open_items"].max_per_request
        if len(items) > limit:
            raise HmutError(
                "HMUT-SYNC-002",
                f"Açık kalem sayısı ({len(items)}) bu sunucunun tek istek sınırını ({limit}) aşıyor.",
                EXIT_VALIDATION,
            )
        self._check_guard()
        self.api.push_open_items(
            {
                "company_id": self.company_id,
                "effective_date": today,
                "kapsam": sorted(entity.directions),
                "items": items,
                "source_system": (self.cfg.erp_type or "hmut")[:50],
            },
            run["idempotency_key"],
        )
        stats.chunks = 1


_BALANCE_FIELDS = {"cari_kod", "vkn", "cari_unvan", "tutar", "para_birimi", "muhasebe_hesabi"}


def _duplicate_error(record_id: str) -> dict[str, Any]:
    return {
        "kayit_id": record_id,
        "alan": "erp_kayit_id",
        "hata": "Aynı kimlik farklı satırlarda; kimliğe firma/dönem/satır bilgisi ekleyin.",
    }


def _empty_source() -> HmutError:
    return HmutError(
        "HMUT-SYNC-002",
        "Sorgu hiç satır döndürmedi; güvenlik nedeniyle hiçbir kayıt pasife alınmadı.",
        EXIT_VALIDATION,
        "Sorgunun tarih aralığını ve bağlantıyı kontrol edin.",
    )


def _incomplete_snapshot(invalid: int) -> HmutError:
    return HmutError(
        "HMUT-SYNC-004",
        f"{invalid} geçersiz satır var; eksik liste gönderilmedi. Önceki veri geçerli kalıyor.",
        EXIT_VALIDATION,
        "Geçersiz satırları görün: hmut logs --dead-letters",
    )


def period_ends(today: date, periods_back: int) -> list[date]:
    """Bugünün ayı için bugün, önceki aylar için ay sonu (eskiden yeniye)."""
    out = [today]
    first = today.replace(day=1)
    for _ in range(periods_back):
        last = first - timedelta(days=1)
        out.append(last)
        first = last.replace(day=1)
    return sorted(out)
