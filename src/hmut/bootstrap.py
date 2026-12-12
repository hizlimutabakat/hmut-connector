"""Tek dosyalık ikilinin açılış kontrolü (yalnızca standart kütüphane kullanır).

PyInstaller, aynı yoldaki ikiliyi alt süreç olarak başlatınca üst sürecin geçici klasörünü
devralır. `hmut update` sırasında bu klasör ESKİ sürüme aittir: yeni ikili eski kütüphanelerle
açılıp çöker ve güncelleme geri alınır. Her ikili klasörüne kendi sürüm işaretini koyar; işaret
tutmuyorsa süreç temiz ortamla bir kez yeniden başlatılır.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from hmut import __version__

RESET_ENV = "PYINSTALLER_RESET_ENVIRONMENT"
GUARD_ENV = "HMUT_BOOTSTRAP_RESTARTED"


def marker_name(version: str = __version__) -> str:
    return f"hmut-{version}.build"


def clean_env() -> dict[str, str]:
    """Başka sürümdeki ikiliyi kendi dosyalarıyla başlatan ortam."""
    return {**os.environ, RESET_ENV: "1"}


def ensure_own_files() -> None:
    folder = getattr(sys, "_MEIPASS", None)
    if not folder or (Path(folder) / marker_name()).exists():
        os.environ.pop(GUARD_ENV, None)
        return
    if os.environ.get(GUARD_ENV):
        return  # ikinci kez yeniden başlatma: döngüye girme, hata normal yoldan görünsün
    env = {**clean_env(), GUARD_ENV: "1"}
    args = [sys.executable, *sys.argv[1:]]
    if os.name == "nt":
        sys.exit(subprocess.run(args, env=env).returncode)
    os.execve(sys.executable, args, env)
