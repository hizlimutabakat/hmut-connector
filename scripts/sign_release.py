"""Yayın klasörü için SHA256SUMS ve Ed25519 imzası üretir (CI'da çalışır).

    HMUT_RELEASE_SIGNING_KEY=<base64 ham 32 bayt özel anahtar> python scripts/sign_release.py dist/

Özel anahtar yalnızca CI secret'ında durur; repoya, loga veya artefakta yazılmaz.
Genel anahtar: `--print-public` ile PEM ve ham base64 olarak yazdırılır (install.sh ve
src/hmut/update.py'deki gömülü anahtar).
"""

from __future__ import annotations

import base64
import hashlib
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat


def _key() -> Ed25519PrivateKey:
    raw = os.environ.get("HMUT_RELEASE_SIGNING_KEY")
    if not raw:
        sys.exit("HMUT_RELEASE_SIGNING_KEY tanımlı değil")
    return Ed25519PrivateKey.from_private_bytes(base64.b64decode(raw))


def main() -> None:
    if "--print-public" in sys.argv:
        pub = _key().public_key()
        print(pub.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode())
        print(base64.b64encode(pub.public_bytes(Encoding.Raw, PublicFormat.Raw)).decode())
        return
    folder = Path(sys.argv[1])
    version = os.environ.get("HMUT_RELEASE_VERSION", "").lstrip("v")
    if version:
        import json

        artifacts = {
            "linux-x86_64": "hmut-linux-x86_64",
            "linux-arm64": "hmut-linux-arm64",
            "windows-x64": "hmut-windows-x64.exe",
            "windows-x86": "hmut-windows-x86.exe",
        }
        present = {k: v for k, v in artifacts.items() if (folder / v).exists()}
        (folder.parent / "latest.json").write_text(
            json.dumps({"version": version, "artifacts": present}, indent=2)
        )
    files = sorted(p for p in folder.iterdir() if p.is_file() and not p.name.startswith("SHA256"))
    lines = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}" for p in files]
    sums = ("\n".join(lines) + "\n").encode()
    (folder / "SHA256SUMS").write_bytes(sums)
    (folder / "SHA256SUMS.sig").write_text(base64.b64encode(_key().sign(sums)).decode())
    print(f"{len(files)} dosya imzalandı")


if __name__ == "__main__":
    main()
