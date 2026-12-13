"""`hmut menu`: komutları ezberlemeden kullanmak için numaralı menü.

Menünün kendi iş mantığı yoktur: her seçim var olan bir ``hmut`` komutunu aynı kontrollerle
çalıştırır ve komutun yazılışını gösterir. Üstteki özet yalnızca yerel durumdan okunur (ağa veya
ERP'ye bağlanmaz). AI aracı ve betikler menüyü değil, komutları ``--json`` ile kullanır.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer

from hmut import __version__
from hmut.errors import HmutError
from hmut.paths import INSTANCE_ENV, instance_name, service_name

if TYPE_CHECKING:
    from hmut.cli import Ctx

Args = list[str]


@dataclass(frozen=True)
class Item:
    key: str
    label: str
    args: tuple[str, ...]
    needs_root: bool = False  # Linux'ta root ister; menü servis kullanıcısıyla çalışır
    ask: Callable[[Ctx], Args | None] | None = None  # ek seçenekleri sorar; None = vazgeçildi


@dataclass(frozen=True)
class Overview:
    """Menü başlığı ve sıradaki adım için yerel durum özeti."""

    paired: bool = False
    company: str | None = None
    connector: str | None = None
    status: str | None = None
    paused: bool = False
    write_allowed: bool = False  # onay, şu anki ayarlar için geçerli
    config_error: str | None = None  # hata kodu
    connection: bool = False
    dry_run: bool = False
    control: bool = False
    service: str | None = None  # active | stopped | missing | None (bilinmiyor)
    last_contact: str | None = None
    dead_letters: int = 0


# --------------------------------------------------------------------------- ek sorular


def _ask_connect(c: Ctx) -> Args | None:
    if c.identity.get("connector_id") and not typer.confirm(
        f"Bağlayıcı zaten eşleşmiş ({c.identity.get('company_name')}). Yeni kodla değiştirilsin mi?"
    ):
        return None
    return []


def _ask_init(c: Ctx) -> Args | None:
    from hmut.workspace import list_templates

    templates = list_templates()
    typer.echo("ERP şablonu:")
    for number, template in enumerate(templates, 1):
        typer.echo(f"  {number}) {template['title']}")
    typer.echo("  0) Vazgeç")
    choice = _choose(len(templates))
    return ["--template", templates[choice - 1]["name"]] if choice else None


def _ask_reconcile(c: Ctx) -> Args | None:
    from hmut.reconcile import control_entities

    try:
        if control_entities(c.loaded()):
            return []
    except (HmutError, PermissionError):
        return []  # komut aynı hatayı açıklamasıyla gösterir
    typer.echo("Ayarlarda ERP bakiye sorgusu yok; ERP'den alınmış bakiye raporu (CSV) gerekir.")
    report = typer.prompt(
        "CSV dosyasının yolu (vazgeçmek için Enter)", default="", show_default=False
    )
    if not report.strip():
        return None
    while True:
        day = typer.prompt("Raporun tarihi (YYYY-AA-GG)", default=date.today().isoformat())
        try:
            date.fromisoformat(day.strip())
        except ValueError:
            typer.echo("Tarihi YYYY-AA-GG biçiminde yazın.")
            continue
        return ["--erp-report", report.strip(), "--as-of", day.strip()]


def _choose(last: int) -> int:
    while True:
        raw = typer.prompt("Seçiminiz").strip().lower()
        if raw in ("q", "ç"):
            return 0
        if raw.isascii() and raw.isdigit() and int(raw) <= last:
            return int(raw)
        typer.echo(f"0 ile {last} arasında bir numara yazın.")


# --------------------------------------------------------------------------- menü

GROUPS: tuple[tuple[str, tuple[Item, ...]], ...] = (
    (
        "Kurulum (sırayla)",
        (
            Item("connect", "Panelle eşleştir", ("connect",), ask=_ask_connect),
            Item("init", "Entegrasyon klasörünü oluştur", ("init",), ask=_ask_init),
            Item("db-configure", "ERP bağlantısını tanımla", ("db", "configure")),
            Item("db-test", "ERP bağlantısını test et", ("db", "test")),
            Item("validate", "Ayarları ve sorguları doğrula", ("validate",)),
            Item("dry-run", "Deneme aktarımı (hiçbir şey yazılmaz)", ("sync", "--dry-run")),
            Item("reconcile", "ERP bakiyesiyle karşılaştır", ("reconcile",), ask=_ask_reconcile),
            Item("approval", "Panel onayına gönder", ("approval", "request")),
        ),
    ),
    (
        "Günlük kullanım",
        (
            Item("status", "Durum", ("status",)),
            Item("sync", "Şimdi aktar", ("sync",)),
            Item("doctor", "Sistem kontrolü ve panelden durum yenileme", ("doctor",)),
            Item("logs", "Son günlük kayıtları", ("logs",)),
            Item("dead-letters", "Reddedilen satırlar", ("logs", "--dead-letters")),
        ),
    ),
    (
        "Servis ve sürüm",
        (
            Item("service-install", "Arka plan servisini kur", ("service", "install"), True),
            Item("service-start", "Servisi başlat", ("service", "start"), True),
            Item("service-stop", "Servisi durdur", ("service", "stop"), True),
            Item("update-check", "Yeni sürüm var mı?", ("update", "--check")),
            Item("update", "Sürümü güncelle", ("update",), True),
            Item("disconnect", "Panel bağlantısını kaldır", ("disconnect",)),
        ),
    ),
)
ITEMS: tuple[Item, ...] = tuple(item for _, items in GROUPS for item in items)


def next_step(o: Overview) -> tuple[str | None, str]:
    """Önerilen menü maddesi ve açıklaması."""
    if not o.paired:
        return "connect", "Panelden aldığınız kodla eşleştirin."
    if o.status == "revoked":
        return "connect", "Bağlantı panelden iptal edilmiş; yeni kodla eşleştirin."
    if o.config_error == "HMUT-CFG-001":
        return "init", "Entegrasyon klasörünü oluşturun."
    if o.config_error:
        return "validate", f"Ayar dosyasında sorun var ({o.config_error}); ayrıntıyı görün."
    if not o.connection:
        return "db-configure", "ERP bağlantısını tanımlayın."
    if o.paused:
        return None, "Aktarım duraklatılmış; panelden devam ettirin."
    if o.write_allowed:
        if o.service == "missing":
            return "service-install", "Onay tamam; otomatik aktarım için servisi kurun."
        if o.service == "stopped":
            return "service-start", "Servis çalışmıyor; başlatın."
        return None, "Kurulum tamam; yapmanız gereken bir şey yok."
    if o.status == "awaiting_approval":
        return "doctor", "Panelden onaylayın, sonra buradan durumu yenileyin."
    if not o.dry_run:
        return "dry-run", "Ayarları doğrulayıp deneme aktarımı yapın."
    if not o.control:
        return "reconcile", "Verileri ERP'nin kendi bakiyesiyle karşılaştırın."
    return "approval", "Raporu panel onayına gönderin."


def overview(c: Ctx) -> Overview:
    from hmut.cli import dry_run_for

    identity = c.identity
    last = c.state.get("last_heartbeat") or {}
    loaded, error, connection = None, None, False
    try:
        loaded = c.loaded()
        connection = bool(c.secrets.connection(loaded.config.source.connection))
    except HmutError as exc:
        error = exc.code
    except PermissionError:
        error = "HMUT-CFG-001"  # bulunulan klasör okunamıyor ve kayıtlı çalışma klasörü yok
    fingerprint = loaded.fingerprint if loaded else None
    # Onay gönderilen ayarlar içindir; ayar sonradan değiştiyse adımlar yeniden gerekir
    approved_config = bool(fingerprint) and last.get("_sent_fingerprint") == fingerprint
    enabled = [n for n, e in loaded.config.entities.items() if e.enabled] if loaded else []
    status = identity.get("status")
    return Overview(
        paired=bool(identity.get("connector_id")),
        company=identity.get("company_name"),
        connector=identity.get("connector_name"),
        status=(
            "config_changed" if status == "awaiting_approval" and not approved_config else status
        ),
        paused=status == "paused" or bool(c.state.get("paused_locally", False)),
        write_allowed=bool(last.get("write_allowed")) and approved_config,
        config_error=error,
        connection=connection,
        dry_run=bool(enabled) and all(dry_run_for(c.state, n, fingerprint) for n in enabled),
        control=bool(fingerprint)
        and (c.state.get("last_control") or {}).get("fingerprint") == fingerprint,
        service=service_state(),
        last_contact=c.state.get("last_heartbeat_at"),
        dead_letters=c.state.dead_letter_count(),
    )


def service_state() -> str | None:
    if not sys.platform.startswith("linux") or not shutil.which("systemctl"):
        return None
    unit = f"{service_name()}.service"
    if not Path("/etc/systemd/system", unit).exists():
        return "missing"
    try:
        done = subprocess.run(
            ["systemctl", "is-active", "--quiet", unit], timeout=5, check=False, capture_output=True
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return "active" if done.returncode == 0 else "stopped"


STATUS_LABELS = {
    "test": "kurulum aşamasında",
    "awaiting_approval": "panel onayı bekliyor",
    "config_changed": "ayar değişti, yeniden onay gerekli",
    "production": "onaylı",
    "paused": "duraklatıldı",
    "revoked": "iptal edildi",
}
SERVICE_LABELS = {"active": "çalışıyor", "stopped": "durdu", "missing": "kurulu değil"}


def _local_time(value: str | None) -> str:
    if not value:
        return "henüz yok"
    return datetime.fromisoformat(value).astimezone().strftime("%d.%m.%Y %H:%M")


def render(o: Overview) -> None:
    name = instance_name()
    title = f"HızlıMutabakat ERP Bağlayıcısı {__version__}" + (f" · {name}" if name else "")
    typer.secho(f"\n{title}", bold=True)
    if o.paired:
        typer.echo(f"Şirket : {o.company or '-'} / {o.connector or '-'}")
        typer.echo(
            f"Durum  : {STATUS_LABELS.get(o.status or '', o.status or '-')}"
            + (f" · servis {SERVICE_LABELS[o.service]}" if o.service else "")
            + f" · panelle son temas {_local_time(o.last_contact)}"
        )
        if o.dead_letters:
            typer.secho(f"Uyarı  : {o.dead_letters} satır reddedildi", fg=typer.colors.YELLOW)
    else:
        typer.echo("Durum  : panelle eşleşmemiş")
    suggested, reason = next_step(o)
    numbers = {item.key: number for number, item in enumerate(ITEMS, 1)}
    where = f" ({numbers[suggested]})" if suggested else ""
    typer.secho(f"Sıradaki adım{where}: {reason}", fg=typer.colors.GREEN)
    for group, items in GROUPS:
        typer.secho(f"\n{group}", bold=True)
        for item in items:
            mark = ">" if item.key == suggested else " "
            typer.echo(f" {mark}{numbers[item.key]:>2}) {item.label}")
    typer.echo("\n   0) Çıkış")


def _needs_other_terminal(item: Item) -> bool:
    return item.needs_root and os.name != "nt" and os.geteuid() != 0


def _command_line(args: Args) -> str:
    name = os.environ.get(INSTANCE_ENV) and instance_name()
    quoted = [f'"{a}"' if " " in a else a for a in args]
    return " ".join(["hmut", *quoted, *(["--instance", name] if name else [])])


def run_menu(c: Ctx, execute: Callable[[Args], Any]) -> None:
    """Çıkış seçilene kadar döner. ``execute`` verilen argümanlarla ``hmut`` komutunu çalıştırır."""
    while True:
        render(overview(c))
        try:
            choice = _choose(len(ITEMS))
        except (typer.Abort, KeyboardInterrupt):  # Ctrl+C / Ctrl+D
            typer.echo("")
            return
        if choice == 0:
            return
        item = ITEMS[choice - 1]
        try:
            extra = item.ask(c) if item.ask else []
            if extra is None:
                continue
            line = _command_line([*item.args, *extra])
            if _needs_other_terminal(item):
                typer.echo("\nBu işlem yönetici yetkisi ister. Menüden çıkıp şunu çalıştırın:")
                typer.secho(f"  sudo {line}", bold=True)
            else:
                typer.secho(f"\n$ {line}", dim=True)
                execute([*item.args, *extra])
                if item.key == "update":
                    return  # program dosyası değişmiş olabilir; menü yeni sürümle açılmalı
        except (typer.Abort, KeyboardInterrupt):
            typer.echo("\nVazgeçildi.")
        try:
            typer.prompt("\nMenüye dönmek için Enter", default="", show_default=False)
        except (typer.Abort, KeyboardInterrupt):
            typer.echo("")
            return
