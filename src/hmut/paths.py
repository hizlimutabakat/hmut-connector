"""Yerel klasörler: durum (SQLite), kimlik deposu ve loglar.

`HMUT_HOME` tanımlıysa her şey onun altında (testler ve taşınabilir kurulum). Aksi halde:
- Linux root/servis: /var/lib/hmut, /var/log/hmut
- Linux kullanıcı: ~/.local/share/hmut
- Windows: %PROGRAMDATA%\\HizliMutabakat\\hmut (servis) veya %LOCALAPPDATA%\\HizliMutabakat\\hmut
"""

from __future__ import annotations

import os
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
    if os.environ.get("HMUT_HOME") and Path(os.environ["HMUT_HOME"]) != SYSTEM_HOME:
        return False
    return current_user() == SYSTEM_USER or (hasattr(os, "geteuid") and os.geteuid() == 0)


def default_workspace() -> Path:
    if is_system_install() and SYSTEM_WORKSPACE.parent.exists():
        return SYSTEM_WORKSPACE
    return Path.cwd() / "hizlimutabakat-integration"


def default_home() -> Path:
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
