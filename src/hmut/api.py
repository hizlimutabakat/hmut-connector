"""HızlıMutabakat API istemcisi.

- Yalnızca giden HTTPS; sertifika doğrulaması kapatılamaz. Kurumsal kök sertifika için
  ``HMUT_CA_BUNDLE``; proxy için standart ``HTTPS_PROXY``/``NO_PROXY`` (trust_env).
- Geçici hatalarda (ağ, 5xx, 429) üstel geri çekilme + jitter; ``Retry-After``'a uyulur.
- Her yazma isteği idempotent anahtarla gönderilir; aynı isteğin tekrarı çift kayıt üretmez.
- Hata yanıtları sabit ``HmutError`` kodlarına çevrilir; ham yanıt gövdesi loglanmaz.
"""

from __future__ import annotations

import gzip
import json as jsonlib
import os
import random
import time
from collections.abc import Callable
from typing import Any

import httpx

from hmut import __version__
from hmut.errors import EXIT_NETWORK, EXIT_SECURITY, EXIT_SERVER, HmutError

DEFAULT_SERVER = "https://hizlimutabakat.com"
GZIP_MIN_BYTES = 8 * 1024
USER_AGENT = f"hmut-connector/{__version__}"

_SERVER_CODES = {
    "CONNECTOR_NOT_APPROVED": "HMUT-API-002",
    "CONNECTOR_CONFIG_CHANGED": "HMUT-API-004",
    "CONNECTOR_PAUSED": "HMUT-API-002",
    "CONNECTOR_REVOKED": "HMUT-AUTH-002",
    "CONNECTOR_UNKNOWN": "HMUT-AUTH-002",
    "INTEGRATION_MODE_MISMATCH": "HMUT-API-005",
}


def _detail(response: httpx.Response) -> tuple[str | None, str]:
    try:
        body = response.json()
    except ValueError:
        return None, f"HTTP {response.status_code}"
    detail = body.get("detail", body) if isinstance(body, dict) else body
    if isinstance(detail, dict):
        return detail.get("code"), str(detail.get("message") or detail.get("message_tr") or "")
    if isinstance(detail, list) and detail:
        first = detail[0]
        if isinstance(first, dict):
            loc = ".".join(str(p) for p in first.get("loc", []))
            return "validation_error", f"{loc}: {first.get('msg')}"
    return None, str(detail)[:300]


class ApiClient:
    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        *,
        timeout: float = 60.0,
        max_attempts: int = 6,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if not base_url.startswith("https://") and not os.environ.get("HMUT_ALLOW_HTTP_FOR_TESTS"):
            raise HmutError(
                "HMUT-NET-001",
                "Sunucu adresi https:// ile başlamalı.",
                EXIT_SECURITY,
            )
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        #: Sunucu heartbeat'te "gzip" özelliğini bildirince açılır (eski sunucularla uyum).
        self.gzip = False
        #: Gönderilen veriyi üreten yapılandırmanın parmak izi (her istekte taşınır)
        self.fingerprint: str | None = None
        self.max_attempts = max_attempts
        self.sleep = sleep
        verify: Any = os.environ.get("HMUT_CA_BUNDLE") or True
        self.http = httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout, connect=15.0),
            verify=verify,
            trust_env=True,
            transport=transport,
            headers={"User-Agent": USER_AGENT, "X-Agent-Version": f"hmut/{__version__}"},
        )

    def close(self) -> None:
        self.http.close()

    # ------------------------------------------------------------------ çekirdek
    def request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        headers: dict[str, str] | None = None,
        auth: bool = True,
        retry: bool = True,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        hdrs = dict(headers or {})
        if auth:
            if not self.api_key:
                raise HmutError(
                    "HMUT-AUTH-001",
                    "Bağlayıcı eşleştirilmemiş.",
                    EXIT_SECURITY,
                    "Panelden eşleştirme kodu alın: hmut connect",
                )
            hdrs["X-API-Key"] = self.api_key
            if self.fingerprint:
                hdrs["X-Connector-Fingerprint"] = self.fingerprint
        content: bytes | None = None
        if json is not None:
            content = jsonlib.dumps(json, ensure_ascii=False, default=str).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
            if self.gzip and len(content) > GZIP_MIN_BYTES:
                content = gzip.compress(content, compresslevel=6)
                hdrs["Content-Encoding"] = "gzip"
        attempts = self.max_attempts if retry else 1
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                response = self.http.request(
                    method,
                    path,
                    content=content,
                    headers=hdrs,
                    params=params,
                    timeout=timeout or httpx.USE_CLIENT_DEFAULT,
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_exc = exc
                if attempt == attempts:
                    break
                self.sleep(self._backoff(attempt))
                continue
            if response.status_code == 429 or response.status_code >= 500:
                if attempt == attempts:
                    return self._raise(response)
                self.sleep(self._retry_after(response) or self._backoff(attempt))
                continue
            if response.status_code >= 400:
                return self._raise(response)
            return response
        raise HmutError(
            "HMUT-NET-001",
            "HızlıMutabakat sunucusuna ulaşılamadı.",
            EXIT_NETWORK,
            "İnternet/proxy bağlantısını kontrol edin: hmut doctor",
            {"reason": type(last_exc).__name__ if last_exc else None},
        )

    @staticmethod
    def _backoff(attempt: int) -> float:
        base = min(60.0, 2.0 ** (attempt - 1))
        return base + random.uniform(0, base / 2)

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        raw = response.headers.get("Retry-After")
        try:
            return min(300.0, float(raw)) if raw else None
        except ValueError:
            return None

    def _raise(self, response: httpx.Response):
        code, message = _detail(response)
        status = response.status_code
        if status == 401 or (status == 403 and "inactive" in message.lower()):
            raise HmutError(
                "HMUT-AUTH-002",
                "Bağlayıcı kimliği geçersiz veya iptal edilmiş.",
                EXIT_SECURITY,
                "Panelden yeni eşleştirme kodu alıp `hmut connect` çalıştırın.",
            )
        if status == 429:
            raise HmutError(
                "HMUT-API-003",
                "Sunucu hız sınırı; daha sonra tekrar denenecek.",
                EXIT_NETWORK,
                details={"retry_after": self._retry_after(response)},
            )
        mapped = _SERVER_CODES.get(code or "", "HMUT-API-001")
        raise HmutError(
            mapped,
            message or f"Sunucu isteği reddetti (HTTP {status}).",
            EXIT_SERVER,
            details={"http_status": status, "server_code": code},
        )

    # ------------------------------------------------------------------ kontrol düzlemi
    def pair(self, code: str, *, os_info: str, dialect: str | None) -> dict[str, Any]:
        return self.request(
            "POST",
            "/api/v1/public/connector/pair",
            json={
                "code": code,
                "connector_version": __version__,
                "os_info": os_info[:120],
                "source_dialect": dialect,
            },
            auth=False,
            retry=False,
        ).json()

    def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "/api/v1/public/connector/heartbeat", json=payload).json()

    def approval_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request(
            "POST", "/api/v1/public/connector/approval-request", json=payload
        ).json()

    def reconcile_totals(self) -> dict[str, Any]:
        return self.request("GET", "/api/v1/public/connector/reconcile-totals").json()

    def put_balance_check(self, payload: dict[str, Any]) -> dict[str, Any]:
        # Liste tek istekte öncekinin yerine geçer; tekrarı güvenlidir.
        return self.request("PUT", "/api/v1/public/balance-checks", json=payload).json()

    def disconnect(self) -> None:
        self.request("POST", "/api/v1/public/connector/disconnect", retry=False)

    # ------------------------------------------------------------------ veri (mevcut sözleşmeler)
    def open_transaction_session(self, payload: dict[str, Any], idempotency_key: str) -> dict:
        return self.request(
            "POST",
            "/api/v1/public/cari-transactions/sessions",
            json=payload,
            headers={"Idempotency-Key": idempotency_key},
        ).json()

    def put_transaction_chunk(self, session_id: str, seq: int, items: list[dict]) -> dict:
        # PUT .../chunks/{seq} sunucuda (session, seq) ile idempotenttir.
        return self.request(
            "PUT",
            f"/api/v1/public/cari-transactions/sessions/{session_id}/chunks/{seq}",
            json={"items": items},
        ).json()

    def finalize_transaction_session(self, session_id: str, payload: dict[str, Any]) -> dict:
        return self.request(
            "POST",
            f"/api/v1/public/cari-transactions/sessions/{session_id}/finalize",
            json=payload,
        ).json()

    def get_transaction_session(self, session_id: str) -> dict:
        return self.request("GET", f"/api/v1/public/cari-transactions/sessions/{session_id}").json()

    def abort_transaction_session(self, session_id: str) -> None:
        try:
            self.request(
                "DELETE", f"/api/v1/public/cari-transactions/sessions/{session_id}", retry=False
            )
        except HmutError:
            pass  # zaten kapanmış/süresi dolmuş olabilir

    def push_cari_cards(self, payload: dict[str, Any], idempotency_key: str) -> dict:
        return self.request(
            "POST",
            "/api/v1/public/cari-balance-sync",
            json=payload,
            headers={"Idempotency-Key": idempotency_key},
        ).json()

    def push_period_balances(self, payload: dict[str, Any], idempotency_key: str) -> dict:
        return self.push_cari_cards(payload, idempotency_key)

    def finalize_period_balances(self, payload: dict[str, Any]) -> dict:
        return self.request(
            "POST", "/api/v1/public/cari-balance-sync/finalize", json=payload
        ).json()

    # ------------------------------------------------------------------ parçalı tam görüntü
    def open_snapshot(self, payload: dict[str, Any]) -> dict:
        return self.request("POST", "/api/v1/public/snapshots", json=payload).json()

    def put_snapshot_part(self, snapshot_id: str, seq: int, items: list[dict]) -> dict:
        return self.request(
            "PUT", f"/api/v1/public/snapshots/{snapshot_id}/parts/{seq}", json={"items": items}
        ).json()

    def finalize_snapshot(self, snapshot_id: str, payload: dict[str, Any]) -> dict:
        return self.request(
            "POST",
            f"/api/v1/public/snapshots/{snapshot_id}/finalize",
            json=payload,
            timeout=300.0,  # büyük görüntünün yayınlanması sürebilir; tekrarı güvenlidir
        ).json()

    def abort_snapshot(self, snapshot_id: str) -> None:
        try:
            self.request("DELETE", f"/api/v1/public/snapshots/{snapshot_id}", retry=False)
        except HmutError:
            pass  # açık görüntü süresi dolunca kendiliğinden silinir

    def push_open_items(self, payload: dict[str, Any], idempotency_key: str) -> dict:
        return self.request(
            "POST",
            "/api/v1/public/open-items",
            json=payload,
            headers={"Idempotency-Key": idempotency_key},
        ).json()
