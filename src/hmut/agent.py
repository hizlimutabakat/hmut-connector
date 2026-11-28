"""Heartbeat ve arka plan döngüsü (`hmut run`; servis bunu çalıştırır).

- Heartbeat varsayılan 60 sn (sunucu yanıtta değiştirebilir) ± %10 jitter.
- Sunucudan yalnızca sabit komut listesi kabul edilir (``ALLOWED_COMMANDS``); bilinmeyen komut
  çalıştırılmaz, "failed" olarak raporlanır. SQL, dosya veya shell komutu alınmaz (S6).
- Zamanlanmış senkron yalnızca sunucu ``write_allowed`` dediğinde çalışır (panel onayı + ayar
  parmak izi eşleşmesi). Onay bekleyen bağlayıcı yalnızca heartbeat atar.
- Entity'ler sırayla çalışır (ERP'ye paralel yük yok), çalışma zamanına jitter eklenir.
"""

from __future__ import annotations

import logging
import platform
import random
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
}


def os_info() -> str:
    return f"{platform.system()} {platform.release()} {platform.machine()}"[:120]


def entity_runtime(
    state: State, loaded: LoadedConfig | None, schedule: dict[str, Any]
) -> dict[str, Any]:
    """Heartbeat'te gönderilen entity özetleri: yalnızca sayılar, zamanlar ve hata kodları."""
    out: dict[str, Any] = {}
    names = set(schedule) | (set(loaded.config.entities) if loaded else set())
    for name in sorted(names):
        if name not in ("cari_cards", "transactions", "period_balances", "open_items"):
            continue
        runs = state.last_runs(name, limit=10)
        real = [r for r in runs if not r.get("dry_run")]
        success = next((r for r in real if r["status"] == "done"), None)
        failure = next((r for r in real if r["status"] in ("failed", "aborted")), None)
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
        out[name] = entry
    return out


class Agent:
    def __init__(
        self,
        state: State,
        api: ApiClient,
        *,
        load: Callable[[], LoadedConfig] = load_config,
        run_entity: Callable[[str, bool], Any] | None = None,
        reconcile: Callable[[], dict[str, Any]] | None = None,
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
        self.sync_requests: list[str | None] = []

    # ------------------------------------------------------------------ heartbeat
    def _loaded(self) -> LoadedConfig | None:
        try:
            return self.load()
        except HmutError:
            return None

    def heartbeat(self) -> dict[str, Any]:
        loaded = self._loaded()
        identity = self.state.get("identity") or {}
        payload = {
            "connector_version": __version__,
            "os_info": os_info(),
            "source_dialect": loaded.config.source.dialect if loaded else None,
            "erp_type": (loaded.config.erp_type if loaded else None) or identity.get("erp_type"),
            "config_fingerprint": loaded.fingerprint if loaded else None,
            "supported_contracts": list(CONTRACT_VERSIONS),
            "entities": entity_runtime(self.state, loaded, self.last.get("schedule") or {}),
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
        response = self.api.heartbeat(payload)
        self.api.gzip = "gzip" in (response.get("features") or [])
        self.state.mark_reported([r["id"] for r in payload["command_results"]])
        credential = response.get("credential")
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
        for command in response.get("commands") or []:
            self.handle_command(command)
        return response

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
                self.sync_requests.append(entity)
                message = "sıraya alındı"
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
                summary = self.reconcile()
                message = (
                    f"{summary.get('mismatched_accounts', 0)} farklı hesap / "
                    f"{summary.get('compared_accounts', 0)}"
                )
            else:  # upload_diagnostics: Faz 3 - şimdilik yalnızca maskeli özet
                message = "tanı paketi bu sürümde yerelde: hmut doctor --json"
            self.state.record_command(cid, "done", message)
        except Exception as exc:  # noqa: BLE001 - komut hatası döngüyü durdurmaz
            self.state.record_command(cid, "failed", str(exc)[:200])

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
        if self.run_entity is None:
            return
        now = datetime.now(UTC)
        names = list(dict.fromkeys(self.due_entities(now)))
        while self.sync_requests:
            requested = self.sync_requests.pop(0)
            if requested is None:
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
        for name in names:
            try:
                # onay yoksa manuel istek bile dry-run olarak çalışır
                self.run_entity(name, not write_allowed)
            except HmutError as exc:
                log.warning("senkron başarısız: entity=%s kod=%s", name, exc.code)
            finally:
                self.schedule_next(name, datetime.now(UTC))

    def run_forever(self, *, max_ticks: int | None = None) -> None:
        ticks = 0
        self.state.prune()
        while max_ticks is None or ticks < max_ticks:
            started = self.clock()
            self.tick()
            ticks += 1
            interval = float(self.last.get("heartbeat_interval_seconds") or 60)
            wait = max(5.0, interval * random.uniform(0.9, 1.1) - (self.clock() - started))
            if max_ticks is None or ticks < max_ticks:
                self.sleep(wait)
