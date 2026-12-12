"""Heartbeat ve arka plan döngüsü (`hmut run`; servis bunu çalıştırır).

- Heartbeat varsayılan 60 sn (sunucu yanıtta değiştirebilir) ± %10 jitter.
- Sunucudan yalnızca sabit komut listesi kabul edilir (``ALLOWED_COMMANDS``); bilinmeyen komut
  çalıştırılmaz, "failed" olarak raporlanır. SQL, dosya veya shell komutu alınmaz (S6).
- Zamanlanmış senkron yalnızca sunucu ``write_allowed`` dediğinde çalışır (panel onayı + ayar
  parmak izi eşleşmesi). Onay bekleyen bağlayıcı yalnızca heartbeat atar.
- Entity'ler sırayla çalışır (ERP'ye paralel yük yok), çalışma zamanına jitter eklenir.
- Heartbeat kendi iş parçacığındadır: saatler süren aktarım sırasında da gider ve komutları alır.
  Duraklat/iptal, süren aktarımı bir sonraki parçada durdurur (``sync.write_guard``).
- Uzun işler (senkron, baştan gönderim, bakiye kontrolü) yerel kuyruğa yazılır; süreç yeniden
  başlasa da kaybolmaz.
"""

from __future__ import annotations

import logging
import platform
import random
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from hmut import CONTRACT_VERSIONS, __version__
from hmut.api import ApiClient
from hmut.config import LoadedConfig, load_config
from hmut.errors import HmutError
from hmut.state import State

log = logging.getLogger("hmut.agent")

ALLOWED_COMMANDS = {
    "sync_now",
    "pause",
    "resume",
    "reload_config",
    "run_reconcile",
    "upload_diagnostics",
    "full_resync",
}
#: Üretimde ERP bakiyesiyle bağımsız kontrolün aralığı
CONTROL_INTERVAL = timedelta(hours=24)
#: Fark listesi yayınlanamadıysa kontrol bu aralıkla yinelenir
CONTROL_RETRY = timedelta(hours=1)
ENTITY_NAMES = ("cari_cards", "transactions", "period_balances", "open_items")


def os_info() -> str:
    return f"{platform.system()} {platform.release()} {platform.machine()}"[:120]


def entity_runtime(
    state: State,
    loaded: LoadedConfig | None,
    schedule: dict[str, Any],
    *,
    extended: bool = False,
) -> dict[str, Any]:
    """Heartbeat'te gönderilen entity özetleri: yalnızca sayılar, zamanlar ve hata kodları."""
    out: dict[str, Any] = {}
    names = set(schedule) | (set(loaded.config.entities) if loaded else set())
    for name in sorted(names):
        if name not in ENTITY_NAMES:
            continue
        runs = state.last_runs(name, limit=10)
        real = [r for r in runs if not r.get("dry_run")]
        success = next((r for r in real if r["status"] == "done"), None)
        failure = next(
            (
                r
                for r in real
                if r["status"] in ("failed", "aborted") and r.get("error_code") != "HMUT-SYNC-003"
            ),
            None,
        )
        entry: dict[str, Any] = {}
        if success:
            st = success.get("stats") or {}
            entry.update(
                last_success_at=success.get("finished_at"),
                last_duration_ms=st.get("duration_ms"),
                rows_new=st.get("rows_new"),
                rows_changed=st.get("rows_changed"),
                rows_cancelled=st.get("rows_cancelled"),
                rows_total=st.get("rows_read"),
            )
        if failure and (not success or failure["started_at"] > success["started_at"]):
            entry.update(
                last_failure_at=failure.get("finished_at") or failure.get("started_at"),
                last_error_code=(failure.get("error_code") or "")[:40] or None,
                last_error_message=(failure.get("error_message") or "")[:300] or None,
            )
        if loaded and name in loaded.config.entities:
            entry["strategy"] = loaded.config.entities[name].strategy
        nxt = state.get(f"next_run:{name}")
        if nxt:
            entry["next_run_at"] = nxt
        if extended:
            live = state.get(f"runtime:{name}") or {}
            entry.update({k: live[k] for k in _RUNTIME_FIELDS if live.get(k) is not None})
        out[name] = entry
    return out


_RUNTIME_FIELDS = (
    "state",
    "unresolved_rows",
    "progress_rows",
    "query_ms",
    "read_at",
    "covered_through",
)


class Agent:
    def __init__(
        self,
        state: State,
        api: ApiClient,
        *,
        load: Callable[[], LoadedConfig] = load_config,
        run_entity: Callable[[str, bool], Any] | None = None,
        reconcile: Callable[[], dict[str, Any] | None] | None = None,
        on_new_key: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.state = state
        self.api = api
        self.load = load
        self.run_entity = run_entity
        self.reconcile = reconcile
        self.on_new_key = on_new_key
        self.clock = clock
        self.sleep = sleep
        self.last: dict[str, Any] = state.get("last_heartbeat") or {}
        self._queue_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._fatal: HmutError | None = None

    # ------------------------------------------------------------------ heartbeat
    def _loaded(self) -> LoadedConfig | None:
        try:
            return self.load()
        except HmutError:
            return None

    def heartbeat(self) -> dict[str, Any]:
        loaded = self._loaded()
        identity = self.state.get("identity") or {}
        extended = "runtime_v2" in (self.last.get("features") or [])
        payload: dict[str, Any] = {
            "connector_version": __version__,
            "os_info": os_info(),
            "source_dialect": loaded.config.source.dialect if loaded else None,
            "erp_type": (loaded.config.erp_type if loaded else None) or identity.get("erp_type"),
            "config_fingerprint": loaded.fingerprint if loaded else None,
            "supported_contracts": list(CONTRACT_VERSIONS),
            "entities": entity_runtime(
                self.state, loaded, self.last.get("schedule") or {}, extended=extended
            ),
            "queue": {
                "pending_batches": len(self.state.unfinished_runs()),
                "dead_letters": self.state.dead_letter_count(),
                "disk_bytes": self.state.disk_bytes(),
                "backpressure": False,
            },
            "command_results": [
                {"id": r["id"], "status": r["status"], "message": r["message"] or None}
                for r in self.state.unreported_command_results()
            ],
            "paused_locally": bool(self.state.get("paused_locally", False)),
        }
        control = self.state.get("last_control") if extended else None
        if control and loaded and control.get("fingerprint") == loaded.fingerprint:
            payload["control"] = {
                k: control[k]
                for k in ("checked_at", "source", "compared_accounts", "mismatched_accounts")
            }
        response = self.api.heartbeat(payload)
        self.api.gzip = "gzip" in (response.get("features") or [])
        self.state.mark_reported([r["id"] for r in payload["command_results"]])
        credential = response.pop("credential", None)  # duruma, loga, çıktıya yazılmaz
        if credential and credential.get("api_key"):
            # Kimlik yenileme: yeni anahtar güvenli depoya yazılır, sonraki istekler onu kullanır.
            if self.on_new_key:
                self.on_new_key(credential["api_key"])
            self.api.api_key = credential["api_key"]
        self.last = dict(response)
        # Sunucunun onay kararı bu parmak izine göre verildi; yerel ayar sonradan değişirse
        # bir sonraki heartbeat'e kadar üretim senkronu çalışmaz.
        self.last["_sent_fingerprint"] = payload["config_fingerprint"]
        self.state.set("last_heartbeat", self.last)
        self.state.set("last_heartbeat_at", datetime.now(UTC).isoformat())
        identity.update(
            status=response.get("status"),
            integration_mode=response.get("integration_mode"),
        )
        self.state.set("identity", identity)
        self._check_server_data(response)
        for command in response.get("commands") or []:
            self.handle_command(command)
        return response

    def _check_server_data(self, response: dict[str, Any]) -> None:
        """Sunucudaki veri sıfırlanmışsa yerel izler yanıltır: hareketler baştan gönderilir."""
        known = response.get("server_has_data") or {}
        if known.get("transactions") is False and self.state.has_hashes("transactions"):
            if not self.state.unfinished_runs("transactions") and not self.state.full_requested(
                "transactions"
            ):
                log.warning("sunucuda hareket verisi yok; baştan gönderilecek")
                self.state.request_full(["transactions"])

    # ------------------------------------------------------------------ komutlar
    def handle_command(self, command: dict[str, Any]) -> None:
        cid = str(command.get("id"))
        name = command.get("command")
        if self.state.command_seen(cid):
            return  # aynı komut iki kez çalışmaz
        if name not in ALLOWED_COMMANDS:
            self.state.record_command(cid, "failed", "unsupported command")
            log.warning("bilinmeyen komut reddedildi: %s", str(name)[:40])
            return
        payload = command.get("payload") or {}
        try:
            if name == "sync_now":
                entity = payload.get("entity")
                if entity is not None and not isinstance(entity, str):
                    raise ValueError("geçersiz entity")
                self._enqueue("sync", entity)
                message = "sıraya alındı"
            elif name == "full_resync":
                self._request_full_resync(payload.get("entity"))
                message = "baştan gönderim sıraya alındı"
            elif name == "pause":
                self.state.set("paused_locally", True)
                message = "duraklatıldı"
            elif name == "resume":
                self.state.set("paused_locally", False)
                message = "devam ediyor"
            elif name == "reload_config":
                message = "ayar yeniden okundu" if self._loaded() else "connector.yaml okunamadı"
            elif name == "run_reconcile":
                if not self.reconcile:
                    raise ValueError("reconcile kullanılamıyor")
                self._enqueue("control", None)
                message = "bakiye kontrolü sıraya alındı"
            else:  # upload_diagnostics: Faz 3 - şimdilik yalnızca maskeli özet
                message = "tanı paketi bu sürümde yerelde: hmut doctor --json"
            self.state.record_command(cid, "done", message)
        except Exception as exc:  # noqa: BLE001 - komut hatası döngüyü durdurmaz
            self.state.record_command(cid, "failed", str(exc)[:200])

    def _request_full_resync(self, entity: Any) -> None:
        loaded = self._loaded()
        if loaded is None:
            raise ValueError("connector.yaml okunamadı")
        enabled = [n for n, e in loaded.config.entities.items() if e.enabled]
        if entity is not None and entity not in enabled:
            raise ValueError("geçersiz entity")
        names = [entity] if entity else enabled
        self.state.request_full(names)
        for name in names:
            self._enqueue("sync", name)

    def _enqueue(self, kind: str, entity: str | None) -> None:
        with self._queue_lock:
            queue = self.state.get("work_queue") or []
            if [kind, entity] not in queue:
                self.state.set("work_queue", [*queue, [kind, entity]])
        self._wake.set()

    def _take_queue(self) -> list[list[str | None]]:
        with self._queue_lock:
            queue = self.state.get("work_queue") or []
            if queue:
                self.state.set("work_queue", [])
        return queue

    # ------------------------------------------------------------------ zamanlama
    def due_entities(self, now: datetime) -> list[str]:
        if not self.last.get("write_allowed") or self.state.get("paused_locally", False):
            return []
        loaded = self._loaded()
        if loaded is None or loaded.fingerprint != self.last.get("_sent_fingerprint"):
            return []
        due = []
        for name, entry in (self.last.get("schedule") or {}).items():
            if not entry.get("enabled") or name not in loaded.config.entities:
                continue
            if not loaded.config.entities[name].enabled:
                continue
            nxt = self.state.get(f"next_run:{name}")
            if nxt is None or datetime.fromisoformat(nxt) <= now:
                due.append(name)
        # cari kartlar önce (hareketlerin carisi tanınsın)
        return sorted(due, key=lambda n: (n != "cari_cards", n))

    def schedule_next(self, name: str, now: datetime) -> None:
        entry = (self.last.get("schedule") or {}).get(name) or {}
        minutes = int(entry.get("interval_minutes") or 15)
        jitter = random.uniform(0, min(60.0, minutes * 60 * 0.1))
        self.state.set(
            f"next_run:{name}", (now + timedelta(minutes=minutes, seconds=jitter)).isoformat()
        )

    def tick(self) -> None:
        """Bir döngü adımı: heartbeat → manuel istekler → vadesi gelen entity'ler."""
        try:
            self.heartbeat()
        except HmutError as exc:
            log.warning("heartbeat başarısız: %s", exc.code)
            if exc.code == "HMUT-AUTH-002":
                raise
            return
        self.work()

    def work(self) -> None:
        """Kuyruktaki istekler ve vadesi gelen entity'ler; sonra gerekiyorsa bakiye kontrolü."""
        if self.run_entity is None:
            return
        now = datetime.now(UTC)
        names = list(dict.fromkeys(self.due_entities(now)))
        control_requested = False
        for kind, requested in self._take_queue():
            if kind == "control":
                control_requested = True
            elif requested is None:
                names = list(dict.fromkeys([*names, *(self.last.get("schedule") or {})]))
            elif requested not in names:
                names.append(requested)
        loaded = self._loaded()
        write_allowed = bool(
            self.last.get("write_allowed")
            and loaded is not None
            and loaded.fingerprint == self.last.get("_sent_fingerprint")
            and not self.state.get("paused_locally", False)
        )
        names.sort(key=lambda n: (n != "cari_cards", n))
        synced = False
        for name in names:
            try:
                # onay yoksa manuel istek bile dry-run olarak çalışır
                self.run_entity(name, not write_allowed)
                synced = synced or write_allowed
            except HmutError as exc:
                log.warning("senkron başarısız: entity=%s kod=%s", name, exc.code)
                if exc.code == "HMUT-AUTH-002":
                    raise
            finally:
                self.schedule_next(name, datetime.now(UTC))
        if control_requested or (synced and self._control_due()):
            self.run_control()

    def _control_due(self) -> bool:
        last = self.state.get("control_attempt_at")
        if not last:
            return True
        age = datetime.now(UTC) - datetime.fromisoformat(last)
        return age >= (CONTROL_RETRY if self._control_unpublished() else CONTROL_INTERVAL)

    def _control_unpublished(self) -> bool:
        """Son kontrolün fark listesi sunucuya ulaşmadı (gönderim hatası veya sürüm yeni yükseltildi)."""
        if "balance_differences" not in (self.last.get("features") or []):
            return False
        control = self.state.get("last_control") or {}
        return bool(control) and control["checked_at"] != self.state.get("last_published_control")

    def run_control(self) -> None:
        if self.reconcile is None:
            return
        self.state.set("control_attempt_at", datetime.now(UTC).isoformat())
        try:
            self.reconcile()
        except HmutError as exc:
            log.warning("bakiye kontrolü yapılamadı: %s", exc.code)

    # ------------------------------------------------------------------ sürekli çalışma
    def _interval(self) -> float:
        base = float(self.last.get("heartbeat_interval_seconds") or 60)
        return max(5.0, base * random.uniform(0.9, 1.1))

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(self._interval()):
            try:
                self.heartbeat()
            except HmutError as exc:
                log.warning("heartbeat başarısız: %s", exc.code)
                if exc.code == "HMUT-AUTH-002":
                    self._fatal = exc
                    # Süren aktarım da sonraki parçada durur
                    self.last = {**self.last, "write_allowed": False}
                    self.state.set("last_heartbeat", self.last)
                    self._stop.set()
            except Exception:  # noqa: BLE001 - kontrol kanalı tek hatayla ölmez
                log.exception("heartbeat beklenmeyen hata")
            self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def run_forever(self, *, max_ticks: int | None = None) -> None:
        self.state.prune()
        self.state.reset_runtime(ENTITY_NAMES)  # önceki süreçten kalan "gönderiliyor" durumu
        if max_ticks is not None:
            for _ in range(max_ticks):
                self.tick()
            return
        try:
            self.heartbeat()
        except HmutError as exc:
            log.warning("heartbeat başarısız: %s", exc.code)
            if exc.code == "HMUT-AUTH-002":
                raise
        beat = threading.Thread(target=self._heartbeat_loop, name="hmut-heartbeat", daemon=True)
        beat.start()
        try:
            while not self._stop.is_set():
                self._wake.clear()
                self.work()
                # Her heartbeat sonrasında (veya komut gelince) vadesi gelen işe bakılır
                self._wake.wait(self._interval() * 2)
        finally:
            self.stop()
            beat.join(timeout=10)
        if self._fatal is not None:
            raise self._fatal
