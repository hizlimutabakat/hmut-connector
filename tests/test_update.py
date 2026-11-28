"""İmzalı güncelleme: geçerli imza, sahte imza, bozuk ikili, anahtarsız sürüm."""

from __future__ import annotations

import base64
import hashlib
import json

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from hmut.errors import HmutError
from hmut.update import Updater, parse_sums


def _keys():
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return private, base64.b64encode(public).decode()


def _release(private, binary: bytes, *, tamper_binary: bool = False):
    sums = f"{hashlib.sha256(binary).hexdigest()}  hmut-linux-x86_64\n".encode()
    sig = base64.b64encode(private.sign(sums)).decode()
    files = {
        "/r/latest.json": json.dumps(
            {"version": "9.9.9", "artifacts": {"linux-x86_64": "hmut-linux-x86_64"}}
        ).encode(),
        "/r/9.9.9/SHA256SUMS": sums,
        "/r/9.9.9/SHA256SUMS.sig": sig.encode(),
        "/r/9.9.9/hmut-linux-x86_64": binary + (b"X" if tamper_binary else b""),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = files.get(request.url.path)
        return httpx.Response(200, content=body) if body is not None else httpx.Response(404)

    return httpx.MockTransport(handler)


def test_valid_release_downloads_and_verifies(tmp_path):
    private, public = _keys()
    up = Updater("https://x.test/r", keys=(public,), transport=_release(private, b"BIN"))
    plan = up.plan("linux-x86_64")
    assert plan.needed and plan.latest == "9.9.9"
    path = up.download(plan, tmp_path)
    assert path.read_bytes() == b"BIN"


def test_forged_signature_rejected():
    private, _ = _keys()
    _, other_public = _keys()
    up = Updater("https://x.test/r", keys=(other_public,), transport=_release(private, b"BIN"))
    with pytest.raises(HmutError) as exc:
        up.plan("linux-x86_64")
    assert exc.value.code == "HMUT-UPD-002"


def test_tampered_binary_rejected(tmp_path):
    private, public = _keys()
    up = Updater(
        "https://x.test/r", keys=(public,), transport=_release(private, b"BIN", tamper_binary=True)
    )
    plan = up.plan("linux-x86_64")
    with pytest.raises(HmutError) as exc:
        up.download(plan, tmp_path)
    assert exc.value.code == "HMUT-UPD-002"
    assert not list(tmp_path.iterdir())


def test_no_keys_disables_update_and_http_refused():
    private, _ = _keys()
    up = Updater("https://x.test/r", keys=(), transport=_release(private, b"BIN"))
    with pytest.raises(HmutError) as exc:
        up.plan("linux-x86_64")
    assert exc.value.code == "HMUT-UPD-001"
    with pytest.raises(HmutError):
        Updater("http://x.test/r")


def test_parse_sums():
    assert parse_sums("a" * 64 + "  *file.exe\nbozuk satır\n") == {"file.exe": "a" * 64}
