"""Yerel klasörler: durum (SQLite), kimlik deposu ve loglar.

`HMUT_HOME` tanımlıysa her şey onun altında (testler ve taşınabilir kurulum). Aksi halde:
- Linux root/servis: /var/lib/hmut, /var/log/hmut
- Linux kullanıcı: ~/.local/share/hmut
- Windows: %PROGRAMDATA%\\HizliMutabakat\\hmut (servis) veya %LOCALAPPDATA%\\HizliMutabakat\\hmut
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Paths:
    home: Path

    @property
    def state_db(self) -> Path:
        return self.home / "state.sqlite"

    @property
    def secrets_file(self) -> Path:
        return self.home / "secrets.json"

    @property
    def key_file(self) -> Path:
        return self.home / "secret.key"

    @property
    def logs(self) -> Path:
        return self.home / "logs"

    @property
    def settings_file(self) -> Path:
        return self.home / "settings.json"

    def ensure(self) -> Paths:
        self.home.mkdir(parents=True, exist_ok=True)
        self.logs.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(self.home, 0o700)
        return self


SYSTEM_USER = "hmut"
SYSTEM_HOME = Path("/var/lib/hmut")
#: Sistem kurulumunda entegrasyon klasörü: servis kullanıcısı okur, `hmut` grubu (BT ekibi,
#: AI aracı) düzenler; kimlik ve durum ise yalnızca servis kullanıcısının SYSTEM_HOME'unda.
SYSTEM_WORKSPACE = Path("/srv/hmut/integration")
#: Aynı sunucuda ikinci firma: her örneğin kimliği, durumu, klasörü ve servisi ayrıdır.
INSTANCE_ENV = "HMUT_INSTANCE"
INSTANCE_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
INSTANCES_DIR = "instances"


def instance_name() -> str | None:
    """Etkin örnek: ``--instance`` (HMUT_INSTANCE) veya servis biriminin HMUT_HOME yolu."""
    name = os.environ.get(INSTANCE_ENV)
    if name:
        if not INSTANCE_NAME.match(name):
            raise ValueError("Örnek adı küçük harf, rakam ve - içerebilir (en çok 31 karakter).")
        return name
    home = os.environ.get("HMUT_HOME")
    if home and Path(home).parent.name == INSTANCES_DIR:
        return Path(home).name
    return None


def service_name() -> str:
    name = instance_name()
    return f"hmut-{name}" if name else "hmut"


def current_user() -> str | None:
    try:
        import pwd

        return pwd.getpwuid(os.geteuid()).pw_name
    except (ImportError, KeyError, AttributeError):
        return None


def is_system_install() -> bool:
    """install.sh ile kurulan Linux bağlayıcısı, servis kullanıcısı (ya da root) ile çalışıyor."""
    if sys.platform.startswith("win") or not SYSTEM_HOME.exists():
        return False
    home = os.environ.get("HMUT_HOME")
    if home and SYSTEM_HOME not in (Path(home), *Path(home).parents):
        return False
    return current_user() == SYSTEM_USER or (hasattr(os, "geteuid") and os.geteuid() == 0)


def default_workspace() -> Path:
    if is_system_install() and SYSTEM_WORKSPACE.parent.exists():
        name = instance_name()
        return SYSTEM_WORKSPACE.parent / name if name else SYSTEM_WORKSPACE
    return Path.cwd() / "hizlimutabakat-integration"


def default_home() -> Path:
    base = _base_home()
    name = os.environ.get(INSTANCE_ENV) and instance_name()
    if name and base.parent.name != INSTANCES_DIR:
        return base / INSTANCES_DIR / name
    return base


def _base_home() -> Path:
    env = os.environ.get("HMUT_HOME")
    if env:
        return Path(env).expanduser()
    if is_system_install():
        return SYSTEM_HOME
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        if os.environ.get("HMUT_SERVICE") == "1":
            base = os.environ.get("PROGRAMDATA", base)
        return Path(base) / "HizliMutabakat" / "hmut"
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return Path("/var/lib/hmut")
    return Path.home() / ".local" / "share" / "hmut"


def get_paths() -> Paths:
    return Paths(default_home()).ensure()
