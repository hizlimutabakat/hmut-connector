"""Kimlik deposu: bağlayıcı anahtarı ve ERP bağlantı bilgileri.

Öncelik işletim sisteminin güvenli deposudur (`keyring`: Windows Credential Manager, macOS
Keychain, Linux Secret Service). Başsız (headless) Linux sunucularda keyring genelde yoktur; o
zaman değerler Fernet ile şifrelenip yalnızca servis kullanıcısının okuyabildiği (0600) bir
dosyada tutulur. Not: bu yedek yöntem aynı makinede root yetkisi olana karşı koruma sağlamaz
(SECURITY_MODEL.md).

Hiçbir kimlik bilgisi connector.yaml'a, loglara veya `--json` çıktısına yazılmaz.
"""

from __future__ import annotations

import json
import os
from typing import Any, Protocol

from cryptography.fernet import Fernet, InvalidToken

from hmut.errors import security_error
from hmut.paths import Paths

SERVICE = "hizlimutabakat-hmut"


class SecretBackend(Protocol):
    name: str

    def get(self, key: str) -> str | None: ...
    def set(self, key: str, value: str) -> None: ...
    def delete(self, key: str) -> None: ...


def _write_private(path, data: bytes) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)
    if os.name != "nt":
        os.chmod(path, 0o600)


def load_or_create_key(paths: Paths) -> bytes:
    if paths.key_file.exists():
        return paths.key_file.read_bytes().strip()
    key = Fernet.generate_key()
    _write_private(paths.key_file, key)
    return key


class FileBackend:
    name = "encrypted-file"

    def __init__(self, paths: Paths):
        self.paths = paths
        self.fernet = Fernet(load_or_create_key(paths))

    def _load(self) -> dict[str, str]:
        if not self.paths.secrets_file.exists():
            return {}
        try:
            raw = self.fernet.decrypt(self.paths.secrets_file.read_bytes())
        except InvalidToken as exc:
            raise security_error(
                "HMUT-AUTH-002",
                "Yerel kimlik deposu çözülemedi (anahtar dosyası değişmiş olabilir).",
                "Bağlayıcıyı yeniden eşleştirin: hmut connect",
            ) from exc
        return json.loads(raw)

    def _save(self, data: dict[str, str]) -> None:
        _write_private(self.paths.secrets_file, self.fernet.encrypt(json.dumps(data).encode()))

    def get(self, key: str) -> str | None:
        return self._load().get(key)

    def set(self, key: str, value: str) -> None:
        data = self._load()
        data[key] = value
        self._save(data)

    def delete(self, key: str) -> None:
        data = self._load()
        if data.pop(key, None) is not None:
            self._save(data)


class KeyringBackend:
    name = "os-keyring"

    def __init__(self, keyring_module):
        self.kr = keyring_module

    def get(self, key: str) -> str | None:
        return self.kr.get_password(SERVICE, key)

    def set(self, key: str, value: str) -> None:
        self.kr.set_password(SERVICE, key, value)

    def delete(self, key: str) -> None:
        try:
            self.kr.delete_password(SERVICE, key)
        except Exception:  # noqa: BLE001 - yoksa sorun değil
            pass


def _keyring_backend() -> KeyringBackend | None:
    if os.environ.get("HMUT_SECRET_BACKEND", "").lower() == "file":
        return None
    from hmut.paths import is_system_install

    if is_system_install():  # servis masaüstü anahtarlığına erişemez
        return None
    try:
        import keyring  # type: ignore
        from keyring.backends import fail  # type: ignore
    except ImportError:
        return None
    try:
        backend = keyring.get_keyring()
        if (
            isinstance(backend, fail.Keyring)
            or "chainer" in type(backend).__name__.lower()
            and (not getattr(backend, "backends", None))
        ):
            return None
    except Exception:  # noqa: BLE001
        return None
    return KeyringBackend(keyring)


class SecretStore:
    CONNECTOR_KEY = "connector_api_key"

    def __init__(self, paths: Paths, backend: SecretBackend | None = None):
        self.backend: SecretBackend = backend or _keyring_backend() or FileBackend(paths)

    # bağlayıcı anahtarı
    def connector_key(self) -> str | None:
        return self.backend.get(self.CONNECTOR_KEY)

    def set_connector_key(self, value: str) -> None:
        self.backend.set(self.CONNECTOR_KEY, value)

    def delete_connector_key(self) -> None:
        self.backend.delete(self.CONNECTOR_KEY)

    # ERP bağlantıları (takma ad → bağlantı bilgisi JSON)
    def connection(self, alias: str) -> dict[str, Any] | None:
        raw = self.backend.get(f"connection:{alias}")
        return json.loads(raw) if raw else None

    def set_connection(self, alias: str, value: dict[str, Any]) -> None:
        self.backend.set(f"connection:{alias}", json.dumps(value))

    def delete_connection(self, alias: str) -> None:
        self.backend.delete(f"connection:{alias}")
