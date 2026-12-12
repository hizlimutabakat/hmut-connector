"""Yerel kalıcı durum (SQLite, WAL): kimlik bilgisi dışındaki eşleşme bilgisi, cursor, kayıt
hash'leri, çalışma geçmişi, ölü mektup, kilit ve komut sonuçları.

Veri azaltma (S7): ERP satırları diske YAZILMAZ. Kalıcı olan yalnızca cursor, kayıt kimliği +
hash (değer değil), sayaçlar ve satır kimliği + hata nedeni (değer değil). Kesintide aynı
cursor'dan yeniden okunur; cursor yalnızca sunucu oturumu başarıyla kapandıktan sonra ilerler.
Bağlayıcı anahtarı burada TUTULMAZ (yalnızca secrets.py deposunda).
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hmut.errors import EXIT_LOCKED, HmutError

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cursors (
    entity TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hashes (
    entity TEXT NOT NULL, record_id TEXT NOT NULL, hash TEXT NOT NULL,
    PRIMARY KEY (entity, record_id)
);
CREATE TABLE IF NOT EXISTS pending_hashes (
    run_id TEXT NOT NULL, entity TEXT NOT NULL, record_id TEXT NOT NULL, hash TEXT NOT NULL,
    PRIMARY KEY (run_id, record_id)
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, entity TEXT NOT NULL, mode TEXT NOT NULL, dry_run INTEGER NOT NULL,
    status TEXT NOT NULL, session_id TEXT, idempotency_key TEXT NOT NULL,
    started_at TEXT NOT NULL, finished_at TEXT, stats TEXT, error_code TEXT, error_message TEXT,
    cursor_candidate TEXT
);
CREATE INDEX IF NOT EXISTS ix_runs_entity ON runs(entity, started_at);
CREATE TABLE IF NOT EXISTS dead_letters (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, entity TEXT NOT NULL,
    record_id TEXT, field TEXT, error TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS locks (
    entity TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS command_results (
    id TEXT PRIMARY KEY, status TEXT NOT NULL, message TEXT, reported INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""

RETENTION_DAYS = 30
#: Silindiği sunucuya bildirilmiş kaydın hash yerine yazılan işareti (kayıt geri gelirse gönderilir)
DELETED = "deleted"
#: Kilidi tutan süreç bunu düzenli yeniler; süreç ölürse kilit bu süre sonunda düşer.
LOCK_TTL_SECONDS = 300
_SCRUB_KEY = "secrets_scrubbed_v1"


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _owner_dead(owner: str) -> bool:
    """Kilidin sahibi süreç artık yok mu? (Windows'ta süre dolması beklenir.)"""
    if os.name == "nt":
        return False
    try:
        pid = int(owner.split(":", 1)[0])
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (ValueError, OSError):
        return False
    return False


class State:
    def __init__(self, path: Path):
        self.path = path
        with self._conn() as conn:
            conn.executescript(SCHEMA)
        if os.name != "nt":
            os.chmod(path, 0o600)
        self._scrub_old_secrets()

    def _scrub_old_secrets(self) -> None:
        """0.1.x sürümleri anahtar yenilemede yeni anahtarı durum dosyasına da yazıyordu.

        Bir kez çalışır: kaydı temizler ve dosyayı baştan yazar (silinen sayfalarda iz kalmaz).
        """
        if self.get(_SCRUB_KEY):
            return
        last = self.get("last_heartbeat")
        if isinstance(last, dict) and last.pop("credential", None):
            self.set("last_heartbeat", last)
        try:
            with self._conn() as conn:
                conn.execute("VACUUM")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:  # başka süreç kullanıyor; sonraki açılışta denenir
            return
        self.set(_SCRUB_KEY, True)

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA secure_delete=ON")
        try:
            yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------ kv
    def get(self, key: str, default: Any = None) -> Any:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set(self, key: str, value: Any) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO kv(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value, default=str)),
            )

    def delete(self, key: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM kv WHERE key = ?", (key,))

    # ------------------------------------------------------------------ cursor
    def cursor(self, entity: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM cursors WHERE entity = ?", (entity,)).fetchone()
        return json.loads(row["value"]) if row else None

    def reset_entity(self, entity: str) -> None:
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM cursors WHERE entity = ?", (entity,))
            conn.execute("DELETE FROM hashes WHERE entity = ?", (entity,))
            conn.execute("COMMIT")

    def request_full(self, entities: list[str]) -> None:
        """Sıradaki gerçek aktarımda bu entity'ler baştan gönderilir (süreç ölse de unutulmaz)."""
        pending = set(self.get("force_full") or [])
        self.set("force_full", sorted(pending | set(entities)))

    def full_requested(self, entity: str) -> bool:
        return entity in (self.get("force_full") or [])

    def clear_full(self, entity: str) -> None:
        pending = [e for e in (self.get("force_full") or []) if e != entity]
        self.set("force_full", pending)

    # ------------------------------------------------------------------ hash
    def known_hashes(self, entity: str, record_ids: list[str]) -> dict[str, str]:
        out: dict[str, str] = {}
        with self._conn() as conn:
            for start in range(0, len(record_ids), 500):
                part = record_ids[start : start + 500]
                marks = ",".join("?" * len(part))
                for row in conn.execute(
                    f"SELECT record_id, hash FROM hashes WHERE entity = ? AND record_id IN ({marks})",
                    (entity, *part),
                ):
                    out[row["record_id"]] = row["hash"]
        return out

    def has_hashes(self, entity: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM hashes WHERE entity = ? AND hash != ? LIMIT 1", (entity, DELETED)
            ).fetchone()
        return row is not None

    def reset_runtime(self, entities: tuple[str, ...]) -> None:
        for entity in entities:
            current = self.get(f"runtime:{entity}")
            if current and current.get("state") not in ("idle", "error"):
                self.set(f"runtime:{entity}", {**current, "state": "idle"})

    def live_ids(self, entity: str) -> set[str]:
        """Sunucuya gönderilmiş ve silindiği bildirilmemiş kayıt kimlikleri."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT record_id FROM hashes WHERE entity = ? AND hash != ?", (entity, DELETED)
            )
            return {r["record_id"] for r in rows}

    def mark_deleted(self, entity: str, record_ids: set[str]) -> None:
        if not record_ids:
            return
        with self._conn() as conn:
            conn.execute("BEGIN")
            conn.executemany(
                "UPDATE hashes SET hash = ? WHERE entity = ? AND record_id = ?",
                [(DELETED, entity, rid) for rid in record_ids],
            )
            conn.execute("COMMIT")

    def unstage_hashes(self, run_id: str, record_ids: list[str] | None) -> None:
        """Kabul edilmeyen kayıtların izini siler (None: çalışmanın tamamı); yeniden gönderilirler."""
        with self._conn() as conn:
            if record_ids is None:
                conn.execute("DELETE FROM pending_hashes WHERE run_id = ?", (run_id,))
                return
            conn.execute("BEGIN")
            conn.executemany(
                "DELETE FROM pending_hashes WHERE run_id = ? AND record_id = ?",
                [(run_id, rid) for rid in record_ids],
            )
            conn.execute("COMMIT")

    def stage_hashes(self, run_id: str, entity: str, items: list[tuple[str, str]]) -> None:
        with self._conn() as conn:
            conn.execute("BEGIN")
            conn.executemany(
                "INSERT OR REPLACE INTO pending_hashes(run_id, entity, record_id, hash) "
                "VALUES(?, ?, ?, ?)",
                [(run_id, entity, rid, h) for rid, h in items],
            )
            conn.execute("COMMIT")

    # ------------------------------------------------------------------ çalışma
    def start_run(self, entity: str, mode: str, dry_run: bool) -> dict[str, Any]:
        run = {
            "id": str(uuid.uuid4()),
            "entity": entity,
            "mode": mode,
            "dry_run": dry_run,
            "idempotency_key": str(uuid.uuid4()),
        }
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO runs(id, entity, mode, dry_run, status, idempotency_key, started_at) "
                "VALUES(?, ?, ?, ?, 'running', ?, ?)",
                (run["id"], entity, mode, int(dry_run), run["idempotency_key"], now_iso()),
            )
        return run

    def update_run(self, run_id: str, **fields: Any) -> None:
        if not fields:
            return
        encoded = {
            k: (json.dumps(v, default=str) if k in ("stats", "cursor_candidate") else v)
            for k, v in fields.items()
        }
        cols = ", ".join(f"{k} = ?" for k in encoded)
        with self._conn() as conn:
            conn.execute(f"UPDATE runs SET {cols} WHERE id = ?", (*encoded.values(), run_id))

    def unfinished_runs(self, entity: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM runs WHERE status IN ('running', 'sending')"
        args: tuple = ()
        if entity:
            sql += " AND entity = ?"
            args = (entity,)
        with self._conn() as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    def complete_run(
        self,
        run_id: str,
        entity: str,
        *,
        cursor: dict[str, Any] | None,
        stats: dict[str, Any],
        mode: str | None = None,
    ) -> None:
        """Atomik: cursor ilerler, bekleyen hash'ler kalıcılaşır, çalışma 'done' olur."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if cursor is not None:
                conn.execute(
                    "INSERT INTO cursors(entity, value, updated_at) VALUES(?, ?, ?) "
                    "ON CONFLICT(entity) DO UPDATE SET value = excluded.value, "
                    "updated_at = excluded.updated_at",
                    (entity, json.dumps(cursor, default=str), now_iso()),
                )
            conn.execute(
                "INSERT OR REPLACE INTO hashes(entity, record_id, hash) "
                "SELECT entity, record_id, hash FROM pending_hashes WHERE run_id = ?",
                (run_id,),
            )
            conn.execute("DELETE FROM pending_hashes WHERE run_id = ?", (run_id,))
            conn.execute(
                "UPDATE runs SET status = 'done', finished_at = ?, stats = ?, "
                "mode = COALESCE(?, mode) WHERE id = ?",
                (now_iso(), json.dumps(stats, default=str), mode, run_id),
            )
            conn.execute("COMMIT")

    def fail_run(
        self,
        run_id: str,
        *,
        status: str,
        code: str | None,
        message: str | None,
        stats: dict[str, Any] | None = None,
    ) -> None:
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM pending_hashes WHERE run_id = ?", (run_id,))
            conn.execute(
                "UPDATE runs SET status = ?, finished_at = ?, error_code = ?, error_message = ?, "
                "stats = COALESCE(?, stats) WHERE id = ?",
                (
                    status,
                    now_iso(),
                    code,
                    (message or "")[:300],
                    json.dumps(stats, default=str) if stats else None,
                    run_id,
                ),
            )
            conn.execute("COMMIT")

    def last_runs(self, entity: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        sql = "SELECT * FROM runs"
        args: tuple = ()
        if entity:
            sql += " WHERE entity = ?"
            args = (entity,)
        sql += " ORDER BY started_at DESC LIMIT ?"
        with self._conn() as conn:
            rows = [dict(r) for r in conn.execute(sql, (*args, limit))]
        for row in rows:
            for key in ("stats", "cursor_candidate"):
                if row.get(key):
                    row[key] = json.loads(row[key])
        return rows

    def last_success(self, entity: str, *, mode: str | None = None) -> dict[str, Any] | None:
        sql = "SELECT * FROM runs WHERE entity = ? AND status = 'done' AND dry_run = 0"
        args: tuple = (entity,)
        if mode:
            sql += " AND mode = ?"
            args = (*args, mode)
        sql += " ORDER BY finished_at DESC LIMIT 1"
        with self._conn() as conn:
            row = conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------ ölü mektup
    def add_dead_letters(self, run_id: str, entity: str, errors: list[dict[str, Any]]) -> None:
        if not errors:
            return
        with self._conn() as conn:
            conn.execute("BEGIN")
            conn.executemany(
                "INSERT INTO dead_letters(run_id, entity, record_id, field, error, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                [
                    (
                        run_id,
                        entity,
                        None if e.get("kayit_id") is None else str(e.get("kayit_id"))[:255],
                        e.get("alan"),
                        str(e.get("hata"))[:300],
                        now_iso(),
                    )
                    for e in errors
                ],
            )
            conn.execute("COMMIT")

    def dead_letter_count(self) -> int:
        with self._conn() as conn:
            return int(conn.execute("SELECT count(*) FROM dead_letters").fetchone()[0])

    def dead_letters(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._conn() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM dead_letters ORDER BY id DESC LIMIT ?", (limit,)
                )
            ]

    # ------------------------------------------------------------------ kilit
    @contextmanager
    def lock(self, entity: str, *, ttl_seconds: int = LOCK_TTL_SECONDS):
        """Aynı entity için tek senkron (süreçler arası).

        Kilit aktarım sürdükçe yenilenir (saatlerce süren ilk aktarımda düşmez); sahibi ölmüş veya
        süresi dolmuş kilit devralınır.
        """
        owner = f"{os.getpid()}:{uuid.uuid4()}"
        now = time.time()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT owner, expires_at FROM locks WHERE entity = ?", (entity,))
            current = row.fetchone()
            if current and current["expires_at"] > now and not _owner_dead(current["owner"]):
                conn.execute("ROLLBACK")
                raise HmutError(
                    "HMUT-SYNC-001",
                    f"'{entity}' için başka bir senkron çalışıyor.",
                    EXIT_LOCKED,
                    "Bitmesini bekleyin; takılı kaldıysa servis yeniden başlatılabilir.",
                )
            conn.execute(
                "INSERT OR REPLACE INTO locks(entity, owner, expires_at) VALUES(?, ?, ?)",
                (entity, owner, now + ttl_seconds),
            )
            conn.execute("COMMIT")
        stop = threading.Event()

        def _renew() -> None:
            while not stop.wait(ttl_seconds / 4):
                try:
                    with self._conn() as conn:
                        conn.execute(
                            "UPDATE locks SET expires_at = ? WHERE entity = ? AND owner = ?",
                            (time.time() + ttl_seconds, entity, owner),
                        )
                except sqlite3.OperationalError:
                    continue  # sonraki turda yenilenir

        renewer = threading.Thread(target=_renew, name=f"hmut-lock-{entity}", daemon=True)
        renewer.start()
        try:
            yield owner
        finally:
            stop.set()
            renewer.join(timeout=5)
            with self._conn() as conn:
                conn.execute("DELETE FROM locks WHERE entity = ? AND owner = ?", (entity, owner))

    # ------------------------------------------------------------------ komut sonuçları
    def record_command(self, command_id: str, status: str, message: str | None) -> bool:
        """Komut daha önce işlendiyse False (aynı komut iki kez çalışmaz)."""
        with self._conn() as conn:
            exists = conn.execute(
                "SELECT 1 FROM command_results WHERE id = ?", (command_id,)
            ).fetchone()
            if exists:
                return False
            conn.execute(
                "INSERT INTO command_results(id, status, message, created_at) VALUES(?, ?, ?, ?)",
                (command_id, status, (message or "")[:300], now_iso()),
            )
            return True

    def command_seen(self, command_id: str) -> bool:
        with self._conn() as conn:
            return (
                conn.execute("SELECT 1 FROM command_results WHERE id = ?", (command_id,)).fetchone()
                is not None
            )

    def unreported_command_results(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT id, status, message FROM command_results WHERE reported = 0 LIMIT 50"
                )
            ]

    def mark_reported(self, ids: list[str]) -> None:
        with self._conn() as conn:
            conn.executemany(
                "UPDATE command_results SET reported = 1 WHERE id = ?", [(i,) for i in ids]
            )

    # ------------------------------------------------------------------ bakım
    def prune(self) -> None:
        cutoff = (datetime.now(UTC) - timedelta(days=RETENTION_DAYS)).isoformat()
        with self._conn() as conn:
            conn.execute("DELETE FROM runs WHERE started_at < ? AND status != 'running'", (cutoff,))
            conn.execute("DELETE FROM dead_letters WHERE created_at < ?", (cutoff,))
            conn.execute(
                "DELETE FROM command_results WHERE created_at < ? AND reported = 1", (cutoff,)
            )

    def disk_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                total += p.stat().st_size
        return total
