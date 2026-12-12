"""Güvenli sürüm güncelleme (`hmut update`).

Yayın düzeni (her sürüm klasöründe):
    latest.json          {"version": "0.2.0", "artifacts": {"linux-x86_64": "hmut-linux-x86_64", ...}}
    SHA256SUMS           "<sha256>  <dosya>" satırları
    SHA256SUMS.sig       SHA256SUMS'un Ed25519 imzası (ham 64 bayt, base64)

Doğrulama zinciri: imza (gömülü genel anahtar) → SHA256SUMS → indirilen ikilinin sha256'sı.
Herhangi bir adım tutmazsa hiçbir dosya değiştirilmez. Değiştirme atomiktir; yeni ikili
`--version` ile çalışmazsa eski sürüme geri dönülür. Yalnızca HTTPS.
"""

from __future__ import annotations

import base64
import hashlib
import os
import platform
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from hmut import __version__
from hmut.bootstrap import clean_env
from hmut.errors import EXIT_CONFIG, EXIT_SECURITY, HmutError

#: Yayın imza genel anahtar(lar)ı (ham 32 bayt, base64). Anahtar döndürmede yeni anahtar
#: eklenir, eskisi bir sürüm sonra çıkarılır. Boşsa güncelleme devre dışıdır.
#: Özel anahtar yalnızca yayın ortamında (CI secret'ı); repoda veya kurulumda bulunmaz.
RELEASE_PUBLIC_KEYS: tuple[str, ...] = ("zLNY98i5Ncm+917NfUfB1Yrx3HqVbcXh87yEdT0uo+4=",)
RELEASE_BASE = "https://hizlimutabakat.com/connector/releases"


def platform_tag() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "aarch64": "arm64", "arm64": "arm64"}.get(
        machine, machine
    )
    if system == "windows":
        bits = 64 if sys.maxsize > 2**32 else 32
        return "windows-x86" if bits == 32 else "windows-x64"
    return f"{system}-{arch}"


def verify_signature(data: bytes, signature_b64: str, keys: tuple[str, ...]) -> None:
    if not keys:
        raise HmutError(
            "HMUT-UPD-001",
            "Bu sürümde yayın imza anahtarı tanımlı değil; otomatik güncelleme devre dışı.",
            EXIT_CONFIG,
            "Kurulum komutunu yeniden çalıştırarak güncelleyin.",
        )
    try:
        signature = base64.b64decode(signature_b64.strip(), validate=True)
    except ValueError as exc:
        raise HmutError("HMUT-UPD-002", "Yayın imzası okunamadı.", EXIT_SECURITY) from exc
    for key in keys:
        try:
            Ed25519PublicKey.from_public_bytes(base64.b64decode(key)).verify(signature, data)
            return
        except (InvalidSignature, ValueError):
            continue
    raise HmutError(
        "HMUT-UPD-002",
        "Yayın imzası doğrulanamadı; güncelleme yapılmadı.",
        EXIT_SECURITY,
        "Ağınızda araya giren bir proxy olabilir. Destek ekibine bildirin.",
    )


def parse_sums(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and len(parts[0]) == 64:
            out[parts[1].lstrip("*")] = parts[0].lower()
    return out


def _version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(p) for p in v.split("-")[0].split(".") if p.isdigit())


@dataclass
class UpdatePlan:
    current: str
    latest: str
    artifact: str
    sha256: str
    needed: bool


class Updater:
    def __init__(
        self,
        base: str = RELEASE_BASE,
        *,
        keys: tuple[str, ...] = RELEASE_PUBLIC_KEYS,
        transport: httpx.BaseTransport | None = None,
    ):
        if not base.startswith("https://"):
            raise HmutError("HMUT-UPD-002", "Güncelleme adresi https olmalı.", EXIT_SECURITY)
        self.base = base.rstrip("/")
        self.keys = keys
        self.http = httpx.Client(
            timeout=60,
            verify=os.environ.get("HMUT_CA_BUNDLE") or True,
            trust_env=True,
            transport=transport,
            follow_redirects=False,
        )

    def _get(self, path: str) -> bytes:
        response = self.http.get(f"{self.base}/{path}")
        if response.status_code != 200:
            raise HmutError("HMUT-NET-001", f"Güncelleme dosyası alınamadı ({path}).", 6)
        return response.content

    def plan(self, tag: str | None = None) -> UpdatePlan:
        import json

        latest = json.loads(self._get("latest.json"))
        version = str(latest["version"])
        sums_raw = self._get(f"{version}/SHA256SUMS")
        verify_signature(sums_raw, self._get(f"{version}/SHA256SUMS.sig").decode(), self.keys)
        artifact = latest["artifacts"].get(tag or platform_tag())
        if not artifact:
            raise HmutError("HMUT-UPD-003", "Bu platform için yayın yok.", EXIT_CONFIG)
        sums = parse_sums(sums_raw.decode())
        if artifact not in sums:
            raise HmutError("HMUT-UPD-002", "İkili imzalı listede yok.", EXIT_SECURITY)
        return UpdatePlan(
            __version__,
            version,
            artifact,
            sums[artifact],
            _version_tuple(version) > _version_tuple(__version__),
        )

    def download(self, plan: UpdatePlan, target_dir: Path) -> Path:
        data = self._get(f"{plan.latest}/{plan.artifact}")
        digest = hashlib.sha256(data).hexdigest()
        if digest != plan.sha256:
            raise HmutError("HMUT-UPD-002", "İndirilen dosyanın özeti tutmuyor.", EXIT_SECURITY)
        path = target_dir / f".{plan.artifact}.new"
        path.write_bytes(data)
        if os.name != "nt":
            os.chmod(path, 0o755)
        return path


def install_binary(new: Path, current: Path) -> None:
    """Atomik değiştirme + doğrulama; başarısızsa eski sürüme dönüş."""
    backup = current.with_name(current.name + ".old")
    if backup.exists():
        backup.unlink()
    os.replace(current, backup)  # Windows'ta çalışan exe yeniden adlandırılabilir
    try:
        os.replace(new, current)
        result = subprocess.run(
            [str(current), "version"], capture_output=True, timeout=60, env=clean_env()
        )
        if result.returncode != 0:
            raise RuntimeError("yeni sürüm çalışmadı")
    except Exception as exc:
        if current.exists():
            current.unlink()
        os.replace(backup, current)
        raise HmutError(
            "HMUT-UPD-004", "Yeni sürüm doğrulanamadı; eski sürüme dönüldü.", EXIT_CONFIG
        ) from exc
