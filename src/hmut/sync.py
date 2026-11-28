"""Senkron motoru.

Akış (entity başına, kilit altında):
1. Önceki çalışmadan kalan sunucu oturumu varsa önce o sonuçlandırılır (``_resume``).
2. Mod seçilir: tam yenileme zamanı geldiyse ``full``, değilse ``delta``.
3. Sorgu(lar) parça parça okunur → eşleştirilir → yerelde sözleşmeyle doğrulanır → hash ile
   değişmeyen kayıtlar elenir (tam yenilemede elenmez) → parçalar sunucuya gönderilir.
4. Oturum kontrol toplamlarıyla kapatılır. **Cursor ve hash'ler yalnızca sunucu oturumu
   ``completed``/``partially_completed`` olduğunda** ilerler (S8: yarım veri ile ilerleme yok).
5. Ağ kesilirse aynı oturumda üstel geri çekilmeyle denenir; süreç ölürse bir sonraki çalışmada
   oturum durumu sorulur, gerekirse iptal edilip aynı cursor'dan yeniden okunur. Parça gönderimi
   sunucuda (oturum, sıra, içerik hash'i) ile idempotenttir; tekrar çift kayıt üretmez.

ERP satırları diske yazılmaz; bellekte en fazla bir parça (batch_size) tutulur.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from hmut.api import ApiClient
from hmut.config import EntityConfig, LoadedConfig
from hmut.contracts import CONTRACTS
from hmut.database import Source
from hmut.errors import EXIT_SERVER, EXIT_VALIDATION, HmutError
from hmut.mapping import ci_get, map_rows, require_mapping, row_hash
from hmut.sqlguard import require_safe
from hmut.state import State

MIN_TS = datetime(1900, 1, 1)
DONE_STATUSES = {"completed", "partially_completed", "validated"}
FAILED_STATUSES = {"failed", "expired", "aborted"}
#: Sunucunun reddettiği satır oranı bunu aşarsa oturum kapatılmaz (hiçbir şey yazılmaz).
MAX_REJECT_RATIO = Decimal("0.05")
MIN_REJECT_ABSOLUTE = 50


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


class SyncEngine:
    def __init__(
        self,
        loaded: LoadedConfig,
        source: Source,
        api: ApiClient | None,
        state: State,
        *,
        company_id: str | None,
    ):
        self.loaded = loaded
        self.cfg = loaded.config
        self.source = source
        self.api = api
        self.state = state
        self.company_id = company_id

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
        with self.state.lock(entity_name):
            if not local_only:
                self._resume(entity_name)
            now = datetime.now(UTC)
            last_full = self.state.last_success(entity_name, mode="full")
            full = force_full or full_refresh_due(entity, last_full, now)
            if entity_name == "cari_cards":
                return self._run_cards(entity, dry_run=dry_run, local_only=local_only)
            if entity_name == "period_balances":
                return self._run_period_balances(entity, dry_run=dry_run, local_only=local_only)
            if entity_name == "open_items":
                return self._run_open_items(entity, dry_run=dry_run, local_only=local_only)
            return self._run_transactions(
                entity_name, entity, full=full, dry_run=dry_run, local_only=local_only
            )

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
                status = self.api.get_transaction_session(session_id).get("status")
            except HmutError:
                continue  # ağ yoksa sonraki denemede
            if status in ("queued", "processing"):
                raise HmutError(
                    "HMUT-SYNC-001",
                    "Önceki aktarım sunucuda hâlâ işleniyor.",
                    7,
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
                stats["server_status"] = status
                self.state.complete_run(run["id"], entity_name, cursor=cursor, stats=stats)
                continue
            if status == "open":
                self.api.abort_transaction_session(session_id)
            self.state.fail_run(
                run["id"],
                status="aborted",
                code="HMUT-SYNC-002",
                message=f"Önceki oturum sonuçlanmadı ({status}); yeniden okunacak.",
            )

    # ------------------------------------------------------------------ okuma + eşleştirme
    def _read(
        self,
        entity_name: str,
        entity: EntityConfig,
        *,
        full: bool,
        extra_params: dict[str, Any] | None = None,
    ):
        """(kaynak satırlar, eşlenmiş sonuç) çiftlerini parça parça verir."""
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
        for rel in queries:
            sql = self.loaded.query(rel)
            strategy = entity.strategy if rel == entity.query_file else None
            require_safe(sql, dialect, strategy=strategy)
            for raw_rows in self.source.stream(sql, params):
                yield raw_rows, map_rows(entity_name, entity.mapping, raw_rows)

    def _in_range(self, entity: EntityConfig, row: dict[str, Any], today: date) -> bool:
        fr = entity.full_refresh
        if not fr:
            return True
        value = row.get(fr.date_field) or row.get("kayit_tarihi") or row.get("belge_tarihi")
        if not value:
            return row.get("islem") == "iptal"
        d = date.fromisoformat(str(value)[:10])
        return fr.range_start <= d <= today

    # ------------------------------------------------------------------ hareketler
    def _run_transactions(
        self, entity_name: str, entity: EntityConfig, *, full: bool, dry_run: bool, local_only: bool
    ) -> SyncStats:
        started = time.monotonic()
        mode = "full" if full else "delta"
        stats = SyncStats(entity_name, mode, dry_run, fingerprint=self.loaded.fingerprint)
        run = self.state.start_run(entity_name, mode, dry_run)
        today = datetime.now(UTC).date()
        cursor = None if full else self.state.cursor(entity_name)
        candidate = cursor
        session_id: str | None = None
        seen_ids: set[str] = set()
        staged: list[tuple[str, str]] = []
        rejected_ids: set[str] = set()
        try:
            if not local_only:
                session_id = self._open_session(
                    entity, run, full=full, dry_run=dry_run, today=today
                )
                stats.session_id = session_id
                self.state.update_run(run["id"], session_id=session_id, status="running")
            batch: list[dict[str, Any]] = []
            seq = 0
            for raw_rows, mapped in self._read(entity_name, entity, full=full):
                stats.rows_read += len(raw_rows)
                stats.float_columns |= mapped.float_columns
                stats.rows_invalid += len(mapped.errors)
                self.state.add_dead_letters(run["id"], entity_name, mapped.errors)
                candidate = advance_cursor(entity, candidate, raw_rows)
                ids = [r["erp_kayit_id"] for r in mapped.rows]
                known = self.state.known_hashes(entity_name, ids)
                for row in mapped.rows:
                    rid = row["erp_kayit_id"]
                    if rid in seen_ids:  # pencere sorgusu ile ana sorgu çakışması
                        continue
                    seen_ids.add(rid)
                    if full and not self._in_range(entity, row, today):
                        continue
                    digest = row_hash(row)
                    previous = known.get(rid)
                    if not full and previous == digest:
                        stats.rows_unchanged += 1
                        continue
                    if previous is None:
                        stats.rows_new += 1
                    elif previous != digest:
                        stats.rows_changed += 1
                    if row.get("islem") == "iptal":
                        stats.rows_cancelled += 1
                    self._account(stats, row)
                    staged.append((rid, digest))
                    batch.append(row)
                    if len(batch) >= entity.batch_size:
                        seq += 1
                        rejected_ids |= self._send(session_id, seq, batch, stats, run, entity_name)
                        batch = []
                if len(staged) >= 5000:
                    self.state.stage_hashes(run["id"], entity_name, staged)
                    staged = []
            if batch:
                seq += 1
                rejected_ids |= self._send(session_id, seq, batch, stats, run, entity_name)
            stats.chunks = seq
            if stats.float_columns:
                stats.warnings.append(
                    "Tutar kolonları float dönüyor ("
                    + ", ".join(sorted(stats.float_columns))
                    + "); 2 haneye yuvarlandı. SQL'de CAST(... AS DECIMAL(18,2)) önerilir."
                )
            if local_only:
                stats.duration_ms = int((time.monotonic() - started) * 1000)
                self.state.fail_run(
                    run["id"], status="local", code=None, message=None, stats=stats.as_dict()
                )
                return stats
            self._check_reject_ratio(stats)
            if full and seq == 0:
                raise HmutError(
                    "HMUT-SYNC-002",
                    "Tam yenileme için sorgu hiç satır döndürmedi; güvenlik nedeniyle hiçbir kayıt "
                    "pasife alınmadı.",
                    EXIT_VALIDATION,
                    "Sorgunun tarih aralığını ve bağlantıyı kontrol edin.",
                )
            # hash'ler: sunucunun reddettiği kayıtlar hariç (düzeltilince yeniden gönderilsin)
            staged = [(rid, h) for rid, h in staged if rid not in rejected_ids]
            self.state.stage_hashes(run["id"], entity_name, staged)
            self.state.update_run(
                run["id"], status="sending", cursor_candidate=candidate, stats=stats.as_dict()
            )
            self.api.finalize_transaction_session(
                session_id,
                {
                    "toplam_parca": seq,
                    "toplam_satir": stats.rows_sent,
                    "toplam_borc": str(stats.debit_total),
                    "toplam_alacak": str(stats.credit_total),
                },
            )
            info = self._wait_session(session_id)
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
            stats.duration_ms = int((time.monotonic() - started) * 1000)
            if stats.server_status in DONE_STATUSES:
                if dry_run:
                    self.state.fail_run(
                        run["id"], status="dry_run", code=None, message=None, stats=stats.as_dict()
                    )
                else:
                    if stats.server_status == "partially_completed":
                        stats.warnings.append(
                            "Sunucu tam yenilemede toplu pasife almayı güvenlik nedeniyle atladı."
                        )
                        stats.mode = "full_partial"
                    self.state.complete_run(
                        run["id"], entity_name, cursor=candidate, stats=stats.as_dict()
                    )
                    if stats.mode == "full_partial":
                        self.state.update_run(run["id"], mode="full_partial")
            elif stats.server_status in FAILED_STATUSES:
                raise HmutError(
                    "HMUT-API-001",
                    f"Sunucu aktarımı tamamlayamadı ({stats.server_status}).",
                    EXIT_SERVER,
                    details={"server_code": info.get("error_code")},
                )
            # hâlâ işleniyorsa çalışma 'sending' kalır; sonraki çalışmada _resume tamamlar
            return stats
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

    def _open_session(
        self, entity: EntityConfig, run: dict, *, full: bool, dry_run: bool, today: date
    ) -> str:
        payload: dict[str, Any] = {
            "company_id": self.company_id,
            "mode": "full" if full else "delta",
            "dry_run": dry_run,
            "source_system": (self.cfg.erp_type or f"hmut-{self.cfg.source.dialect}")[:50],
        }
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
        response = self.api.put_transaction_chunk(session_id, seq, batch)
        errors = response.get("errors") or []
        stats.rows_rejected += int(response.get("rejected_rows") or 0)
        self.state.add_dead_letters(
            run["id"],
            entity_name,
            [
                {"kayit_id": e.get("erp_kayit_id"), "alan": e.get("alan"), "hata": e.get("hata")}
                for e in errors
            ],
        )
        return {str(e["erp_kayit_id"]) for e in errors if e.get("erp_kayit_id") is not None}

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
        try:
            batch: list[dict[str, Any]] = []
            seq = 0
            for raw_rows, mapped in self._read("cari_cards", entity, full=False):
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
        key = str(uuid.uuid5(uuid.UUID(run["idempotency_key"]), str(seq)))
        self.api.push_cari_cards(
            {
                "company_id": self.company_id,
                "source_system": (self.cfg.erp_type or "hmut")[:50],
                "items": batch,
            },
            key,
        )

    # ------------------------------------------------------------------ dönem bakiyeleri
    def _run_period_balances(
        self, entity: EntityConfig, *, dry_run: bool, local_only: bool
    ) -> SyncStats:
        """Bakiye + Açık Kalem modu: her dönem için tam bakiye görüntüsü.

        Bugünün ayı (bugüne kadar) ve ``periods_back`` önceki ay sonu için sorgu ``:period_end``
        ile çalışır. Değişmeyen dönem gönderilmez. Boş dönem ASLA kapatılmaz (finalize
        gönderilmeyen carileri pasife alır; boş görüntü tüm bakiyeleri silerdi).
        """
        started = time.monotonic()
        stats = SyncStats("period_balances", "full", dry_run, fingerprint=self.loaded.fingerprint)
        run = self.state.start_run("period_balances", "full", dry_run)
        send = not (dry_run or local_only)
        staged: list[tuple[str, str]] = []
        try:
            for period_end in period_ends(datetime.now(UTC).date(), entity.periods_back):
                donem = period_end.strftime("%Y-%m")
                grouped: dict[str, dict[str, Any]] = {}
                for raw_rows, mapped in self._read(
                    "period_balances", entity, full=True, extra_params={"period_end": period_end}
                ):
                    stats.rows_read += len(raw_rows)
                    stats.rows_invalid += len(mapped.errors)
                    self.state.add_dead_letters(run["id"], "period_balances", mapped.errors)
                    for row in mapped.rows:
                        key = row.get("cari_kod") or row.get("vkn")
                        item = grouped.setdefault(
                            key,
                            {
                                k: row[k]
                                for k in ("cari_kod", "vkn", "cari_unvan", "email", "cari_tipi")
                                if row.get(k)
                            }
                            | {"bakiye": []},
                        )
                        balance = {"tutar": row["tutar"], "para_birimi": row["para_birimi"]}
                        if row.get("muhasebe_hesabi"):
                            balance["muhasebe_hesabi"] = row["muhasebe_hesabi"]
                        item["bakiye"].append(balance)
                        amount = Decimal(str(row["tutar"]))
                        if amount >= 0:
                            stats.debit_total += amount
                        else:
                            stats.credit_total += -amount
                        stats.currencies.add(row["para_birimi"])
                items = [grouped[k] for k in sorted(grouped)]
                if not items:
                    stats.warnings.append(
                        f"{donem}: sorgu bakiye döndürmedi; bu dönem gönderilmedi (mevcut "
                        "bakiyeler korunur)."
                    )
                    continue
                digest = row_hash({"donem": donem, "items": items})
                if self.state.known_hashes("period_balances", [donem]).get(donem) == digest:
                    stats.rows_unchanged += len(items)
                    continue
                stats.rows_sent += len(items)
                stats.date_max = max(filter(None, [stats.date_max, period_end.isoformat()]))
                stats.date_min = min(filter(None, [stats.date_min, period_end.isoformat()]))
                if not send:
                    continue
                snapshot = str(uuid.uuid5(uuid.UUID(run["idempotency_key"]), donem))
                size = CONTRACTS["period_balances"].max_per_request
                for seq, start in enumerate(range(0, len(items), size), start=1):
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
                staged.append((donem, digest))
            stats.duration_ms = int((time.monotonic() - started) * 1000)
            if send:
                self.state.stage_hashes(run["id"], "period_balances", staged)
                self.state.complete_run(
                    run["id"], "period_balances", cursor=None, stats=stats.as_dict()
                )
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

    # ------------------------------------------------------------------ açık kalemler
    def _run_open_items(
        self, entity: EntityConfig, *, dry_run: bool, local_only: bool
    ) -> SyncStats:
        """Açık alacak/borç kalemleri: kapsamdaki yönlerin TAM listesi tek istekte gönderilir.

        Liste değişmediyse gönderilmez. Kapsamda alacak varken hiç alacak kalemi yoksa gönderim
        yapılmaz (sunucu da reddeder; boş liste mevcut alacakları silmemeli).
        """
        started = time.monotonic()
        stats = SyncStats("open_items", "full", dry_run, fingerprint=self.loaded.fingerprint)
        run = self.state.start_run("open_items", "full", dry_run)
        send = not (dry_run or local_only)
        try:
            items: list[dict[str, Any]] = []
            for raw_rows, mapped in self._read("open_items", entity, full=True):
                stats.rows_read += len(raw_rows)
                stats.rows_invalid += len(mapped.errors)
                self.state.add_dead_letters(run["id"], "open_items", mapped.errors)
                for row in mapped.rows:
                    if row["yon"] not in entity.directions:
                        continue
                    items.append(row)
                    amount = Decimal(str(row["tutar"]))
                    if row["yon"] == "alacak":
                        stats.debit_total += amount
                    else:
                        stats.credit_total += amount
                    stats.currencies.add(row["para_birimi"])
                    d = row.get("vade_tarihi") or row.get("belge_tarihi")
                    if d:
                        stats.date_min = min(filter(None, [stats.date_min, d]))
                        stats.date_max = max(filter(None, [stats.date_max, d]))
            limit = CONTRACTS["open_items"].max_per_request
            if len(items) > limit:
                raise HmutError(
                    "HMUT-SYNC-002",
                    f"Açık kalem sayısı ({len(items)}) tek istek sınırını ({limit}) aşıyor.",
                    EXIT_VALIDATION,
                    "Sorguyu yalnızca açık (kapanmamış) kalemleri döndürecek şekilde daraltın.",
                )
            if "alacak" in entity.directions and not any(i["yon"] == "alacak" for i in items):
                raise HmutError(
                    "HMUT-SYNC-002",
                    "Kapsamda alacak var ama sorgu hiç açık alacak kalemi döndürmedi; güvenlik "
                    "nedeniyle gönderilmedi (mevcut alacaklar korunur).",
                    EXIT_VALIDATION,
                    "Sorguyu kontrol edin veya directions'tan alacak'ı çıkarın.",
                )
            self._check_reject_ratio(stats)
            items.sort(key=lambda r: (r["yon"], r.get("cari_kod") or "", r["belge_no"]))
            digest = row_hash({"kapsam": sorted(entity.directions), "items": items})
            unchanged = self.state.known_hashes("open_items", ["list"]).get("list") == digest
            if unchanged:
                stats.rows_unchanged = len(items)
            else:
                stats.rows_sent = len(items)
                if send:
                    self.api.push_open_items(
                        {
                            "company_id": self.company_id,
                            "effective_date": datetime.now(UTC).date().isoformat(),
                            "kapsam": sorted(entity.directions),
                            "items": items,
                            "source_system": (self.cfg.erp_type or "hmut")[:50],
                        },
                        run["idempotency_key"],
                    )
                    stats.chunks = 1
            stats.duration_ms = int((time.monotonic() - started) * 1000)
            if send:
                if not unchanged:
                    self.state.stage_hashes(run["id"], "open_items", [("list", digest)])
                self.state.complete_run(run["id"], "open_items", cursor=None, stats=stats.as_dict())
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


def period_ends(today: date, periods_back: int) -> list[date]:
    """Bugünün ayı için bugün, önceki aylar için ay sonu (eskiden yeniye)."""
    out = [today]
    first = today.replace(day=1)
    for _ in range(periods_back):
        last = first - timedelta(days=1)
        out.append(last)
        first = last.replace(day=1)
    return sorted(out)
