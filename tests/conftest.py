"""Test altyapısı: sentetik ERP (SQLite) ve HızlıMutabakat sözleşmesini taklit eden sahte sunucu.

Tüm veri sentetiktir; gerçek müşteri verisi kullanılmaz.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from hmut.api import ApiClient
from hmut.config import load_config
from hmut.database import ConnectionInfo, Source
from hmut.state import State
from hmut.sync import SyncEngine
from hmut.workspace import init_workspace

COMPANY_ID = "11111111-1111-1111-1111-111111111111"


# --------------------------------------------------------------------------- sentetik ERP


class SyntheticErp:
    def __init__(self, path: Path):
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.executescript("""
            CREATE TABLE CARI_KART (ID INTEGER PRIMARY KEY, KOD TEXT, UNVAN TEXT, VERGI_NO TEXT,
                EMAIL TEXT, TELEFON TEXT, TIP TEXT);
            CREATE TABLE CARI_HAREKET (ID INTEGER PRIMARY KEY, CARI_ID INTEGER, BELGE_NO TEXT,
                BELGE_TURU TEXT, TARIH TEXT, VADE TEXT, ACIKLAMA TEXT, BORC NUMERIC,
                ALACAK NUMERIC, DOVIZ TEXT, DOVIZ_BORC NUMERIC, DOVIZ_ALACAK NUMERIC,
                KUR NUMERIC, IPTAL INTEGER DEFAULT 0, DEGISIKLIK_ZAMANI TEXT);
            CREATE INDEX IX_H_TS ON CARI_HAREKET(DEGISIKLIK_ZAMANI, ID);
            """)
        self.conn.executemany(
            "INSERT INTO CARI_KART VALUES (?,?,?,?,?,?,?)",
            [
                (1, "M001", "Sentetik Müşteri A", "1111111111", "a@example.test", "0", "1"),
                (2, "T001", "Sentetik Tedarikçi B", "2222222222", None, None, "2"),
            ],
        )
        self.conn.commit()

    def add(
        self,
        hid: int,
        cari: int,
        *,
        borc="0",
        alacak="0",
        tarih="2026-11-01",
        ts="2026-11-01 10:00:00",
        iptal=0,
        doviz=None,
        doviz_borc=None,
        belge=None,
    ):
        self.conn.execute(
            "INSERT INTO CARI_HAREKET (ID, CARI_ID, BELGE_NO, BELGE_TURU, TARIH, VADE, ACIKLAMA,"
            " BORC, ALACAK, DOVIZ, DOVIZ_BORC, DOVIZ_ALACAK, KUR, IPTAL, DEGISIKLIK_ZAMANI)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                hid,
                cari,
                belge or f"B{hid}",
                "FATURA",
                tarih,
                None,
                "sentetik",
                borc,
                alacak,
                doviz,
                doviz_borc,
                None,
                None,
                iptal,
                ts,
            ),
        )
        self.conn.commit()

    def update(self, hid: int, **values):
        cols = ", ".join(f"{k} = ?" for k in values)
        self.conn.execute(f"UPDATE CARI_HAREKET SET {cols} WHERE ID = ?", (*values.values(), hid))
        self.conn.commit()

    def delete(self, hid: int):
        self.conn.execute("DELETE FROM CARI_HAREKET WHERE ID = ?", (hid,))
        self.conn.commit()


# --------------------------------------------------------------------------- sahte sunucu


@dataclass
class FakeServer:
    """cari-transactions oturum sözleşmesinin ve bağlayıcı kontrol uçlarının sadeleştirilmiş taklidi."""

    api_key: str = "hmc_testkey"
    approved: bool = False
    status: str = "test"
    mode: str | None = "transactions"
    transactions: dict[str, dict] = field(default_factory=dict)  # erp_kayit_id → satır (aktif)
    inactive: set[str] = field(default_factory=set)
    cards: dict[str, dict] = field(default_factory=dict)
    sessions: dict[str, dict] = field(default_factory=dict)
    idem: dict[str, str] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    fail_next: list[str] = field(default_factory=list)  # "network" | "500" | "429"
    fail_on_path: dict[str, list[str]] = field(default_factory=dict)
    reject_ids: set[str] = field(default_factory=set)
    commands: list[dict] = field(default_factory=list)
    heartbeats: list[dict] = field(default_factory=list)
    approval_requests: list[dict] = field(default_factory=list)
    balance_checks: list[dict] = field(default_factory=list)  # yayınlanan fark listeleri
    processing_polls: int = 0  # kaç GET'te "processing" dönecek
    rotate_to: str | None = None
    gzip_requests: int = 0
    balances: dict[str, dict[str, Any]] = field(default_factory=dict)  # donem → cari → item
    balance_snapshots: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    open_items: dict[str, list[dict]] = field(default_factory=dict)  # yön → kalemler
    features: list[str] = field(
        default_factory=lambda: [
            "gzip",
            "contract_v1_1",
            "runtime_v2",
            "snapshots",
            "full_resync",
            "balance_differences",
        ]
    )
    skip_ids: set[str] = field(default_factory=set)  # kabul edilir, işlenirken atlanır
    max_session_errors: int = 200
    chunk_error_limit: int = 50
    snapshots: dict[str, dict] = field(default_factory=dict)
    server_has_data: dict[str, bool] = field(default_factory=dict)
    fingerprints: list[str | None] = field(default_factory=list)
    on_chunk: Any = None  # parça alındığında çağrılır (duraklatma/kesinti senaryosu)

    # --- yardımcılar
    def _json(self, status: int, body: Any, headers: dict | None = None) -> httpx.Response:
        return httpx.Response(status, json=body, headers=headers or {})

    def _err(self, status: int, code: str, message: str = "") -> httpx.Response:
        return self._json(status, {"detail": {"code": code, "message": message or code}})

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        for prefix, failures in self.fail_on_path.items():
            if path.startswith(prefix) and failures:
                kind = failures.pop(0)
                return self._failure(kind, request)
        if self.fail_next:
            return self._failure(self.fail_next.pop(0), request)
        raw = request.content
        if request.headers.get("Content-Encoding") == "gzip":
            import gzip as _gzip

            raw = _gzip.decompress(raw)
            self.gzip_requests += 1
        body = json.loads(raw) if raw else {}
        if path == "/api/v1/public/connector/pair":
            if body.get("code") != "HM-ABCDE-23456":
                return self._err(400, "invalid_pairing_code")
            return self._json(
                200,
                {
                    "connector_id": "c0",
                    "company_id": COMPANY_ID,
                    "company_name": "Sentetik AŞ",
                    "connector_name": "Test",
                    "api_key": self.api_key,
                    "scopes": ["connector:agent"],
                    "integration_mode": self.mode,
                    "status": "test",
                    "schedule": {"transactions": {"enabled": True, "interval_minutes": 15}},
                    "heartbeat_interval_seconds": 60,
                    "min_version": "0.1.0",
                },
            )
        if request.headers.get("X-API-Key") != self.api_key:
            return self._json(401, {"detail": "Invalid API key"})
        if "cari-transactions" in path or "snapshots" in path:
            self.fingerprints.append(request.headers.get("X-Connector-Fingerprint"))
        if path.startswith("/api/v1/public/snapshots"):
            return self._snapshot(request.method, path, body)
        if path == "/api/v1/public/connector/heartbeat":
            self.heartbeats.append(body)
            commands, self.commands = self.commands, []
            response = {
                "connector_id": "c0",
                "status": self.status,
                "integration_mode": self.mode,
                "schedule": {
                    "cari_cards": {"enabled": True, "interval_minutes": 60},
                    "transactions": {"enabled": True, "interval_minutes": 15},
                },
                "commands": commands,
                "heartbeat_interval_seconds": 60,
                "min_version": "0.1.0",
                "update_required": False,
                "config_approved": self.approved,
                "write_allowed": self.approved and self.status == "production",
                "server_time": "2026-11-28T00:00:00Z",
                "features": self.features,
                "server_has_data": self.server_has_data,
                "credential": None,
            }
            if self.rotate_to:
                response["credential"] = {"api_key": self.rotate_to, "scopes": []}
                self.api_key, self.rotate_to = self.rotate_to, None
            return self._json(200, response)
        if path == "/api/v1/public/connector/disconnect":
            self.status = "revoked"
            self.api_key = "revoked-" + self.api_key
            return httpx.Response(204)
        if path == "/api/v1/public/connector/approval-request":
            self.approval_requests.append(body)
            self.status = "awaiting_approval"
            return self._json(200, {"status": "awaiting_approval", "message": "panele gönderildi"})
        if path == "/api/v1/public/balance-checks":
            if not (self.approved and self.status == "production"):
                return self._err(409, "CONNECTOR_NOT_APPROVED")
            keys = {(r["cari_kod"], r["tur"], r["para_birimi"]) for r in body["farklar"]}
            if len(keys) != len(body["farklar"]):
                return self._err(422, "duplicate_account")
            if body["farkli_hesap"] != len(keys) and not body["kesildi"]:
                return self._err(422, "incomplete_list")
            self.balance_checks.append(body)
            self.fingerprints.append(request.headers.get("X-Connector-Fingerprint"))
            return self._json(200, {"kabul_edilen": len(keys)})
        if path == "/api/v1/public/connector/reconcile-totals":
            return self._json(
                200, {"company_id": COMPANY_ID, "rows": self.totals(), "truncated": False}
            )
        if path == "/api/v1/public/cari-balance-sync/finalize":
            key = (body["donem"], body["snapshot_id"])
            received = self.balance_snapshots.pop(key, {})
            self.balances[body["donem"]] = received  # gönderilmeyen cariler pasife
            return self._json(200, {"deactivated": 0})
        if path == "/api/v1/public/open-items":
            if not (self.approved and self.status == "production"):
                return self._err(409, "CONNECTOR_NOT_APPROVED")
            if "alacak" in body["kapsam"] and not any(i["yon"] == "alacak" for i in body["items"]):
                return self._json(422, {"detail": "alacak kalemi yok"})
            for yon in body["kapsam"]:
                self.open_items[yon] = [i for i in body["items"] if i["yon"] == yon]
            return self._json(200, {"accepted": len(body["items"])})
        if path == "/api/v1/public/cari-balance-sync":
            if not (self.approved and self.status == "production"):
                return self._err(409, "CONNECTOR_NOT_APPROVED")
            if body.get("donem"):
                snap = self.balance_snapshots.setdefault((body["donem"], body["snapshot_id"]), {})
                for item in body["items"]:
                    snap[item.get("cari_kod") or item.get("vkn")] = item
                return self._json(200, {"accepted": len(body["items"])})
            for item in body["items"]:
                self.cards[item.get("cari_kod") or item.get("vkn")] = item
            return self._json(200, {"accepted": len(body["items"])})
        if path == "/api/v1/public/cari-transactions/sessions" and request.method == "POST":
            key = request.headers.get("Idempotency-Key")
            if key in self.idem:
                return self._json(200, self._session_out(self.idem[key]))
            if not body.get("dry_run") and not (self.approved and self.status == "production"):
                return self._err(409, "CONNECTOR_NOT_APPROVED", "onaysız")
            if body.get("company_id") != COMPANY_ID:
                return self._json(403, {"detail": "API key is scoped to a different company"})
            sid = str(uuid.uuid4())
            self.sessions[sid] = {
                "id": sid,
                "mode": body["mode"],
                "dry_run": body["dry_run"],
                "status": "open",
                "chunks": {},
                "range": (body.get("aralik_baslangic"), body.get("aralik_bitis")),
                "opened": body,
                "polls": 0,
            }
            self.idem[key] = sid
            return self._json(201, self._session_out(sid))
        parts = path.split("/")
        if len(parts) >= 7 and parts[5] == "sessions":
            sid = parts[6]
            sess = self.sessions.get(sid)
            if sess is None:
                return self._err(404, "session_not_found")
            if request.method == "PUT" and "chunks" in parts:
                if self.on_chunk:
                    self.on_chunk(self)
                seq = int(parts[-1])
                digest = hashlib.sha256(request.content).hexdigest()
                if sess["status"] != "open":
                    return self._err(409, "session_not_open")
                previous = sess["chunks"].get(seq)
                if previous and previous[0] == digest:
                    return self._json(
                        202,
                        {
                            "session_id": sid,
                            "seq": seq,
                            "accepted_rows": len(previous[1]),
                            "rejected_rows": 0,
                            "errors": [],
                            "idempotent_replay": True,
                        },
                    )
                errors = [
                    {
                        "parca": seq,
                        "satir": i + 1,
                        "erp_kayit_id": r["erp_kayit_id"],
                        "alan": "cari_kod",
                        "hata": "reddedildi",
                    }
                    for i, r in enumerate(body["items"])
                    if r["erp_kayit_id"] in self.reject_ids
                ]
                accepted = [r for r in body["items"] if r["erp_kayit_id"] not in self.reject_ids]
                sess["chunks"][seq] = (digest, accepted, body["items"])
                return self._json(
                    202,
                    {
                        "session_id": sid,
                        "seq": seq,
                        "accepted_rows": len(accepted),
                        "rejected_rows": len(errors),
                        "errors": errors[: self.chunk_error_limit],
                        "rejected_ids": [e["erp_kayit_id"] for e in errors],
                    },
                )
            if request.method == "POST" and path.endswith("/finalize"):
                raw = [r for _, (_, _, items) in sorted(sess["chunks"].items()) for r in items]
                if (
                    body["toplam_parca"] != len(sess["chunks"])
                    or body["toplam_satir"] != len(raw)
                    or Decimal(body["toplam_borc"])
                    != sum((Decimal(str(r.get("borc", "0"))) for r in raw), Decimal(0))
                ):
                    return self._err(422, "integrity_mismatch")
                if sess["mode"] == "full" and body["toplam_parca"] == 0:
                    return self._err(422, "empty_full")
                sess["status"] = "processing"
                sess["finalized"] = body
                return self._json(202, self._session_out(sid))
            if request.method == "GET":
                if sess["status"] == "processing":
                    if sess["polls"] < self.processing_polls:
                        sess["polls"] += 1
                    else:
                        self._process(sess)
                return self._json(200, self._session_out(sid))
            if request.method == "DELETE":
                if sess["status"] == "open":
                    sess["status"] = "aborted"
                return self._json(200, self._session_out(sid))
        return self._err(404, "not_found")

    def _failure(self, kind: str, request: httpx.Request) -> httpx.Response:
        if kind == "network":
            raise httpx.ConnectError("simulated outage", request=request)
        if kind == "429":
            return self._json(429, {"detail": "rate"}, {"Retry-After": "1"})
        return self._json(500, {"detail": "boom"})

    def _process(self, sess: dict) -> None:
        rows = [r for _, (_, accepted, _) in sorted(sess["chunks"].items()) for r in accepted]
        if sess["dry_run"]:
            sess["status"] = "validated"
            return
        sent = set()
        raw = [r for _, (_, _, items) in sorted(sess["chunks"].items()) for r in items]
        sess["rejected"] = len(raw) - len(rows)
        skipped = [r for r in rows if r["erp_kayit_id"] in self.skip_ids]
        sess["skipped"] = len(skipped)
        sess["errors"] = (
            [
                {"erp_kayit_id": r["erp_kayit_id"], "alan": "cari_kod", "hata": "reddedildi"}
                for r in raw
                if r["erp_kayit_id"] in self.reject_ids
            ]
            + [
                {"erp_kayit_id": r["erp_kayit_id"], "alan": "vkn", "hata": "cari bulunamadı"}
                for r in skipped
            ]
        )[: self.max_session_errors]
        rows = [r for r in rows if r["erp_kayit_id"] not in self.skip_ids]
        incomplete = bool(
            sess["rejected"] or skipped or sess.get("finalized", {}).get("eksik_satir")
        )
        for r in rows:
            sent.add(r["erp_kayit_id"])
            if r.get("islem") == "iptal":
                self.transactions.pop(r["erp_kayit_id"], None)
                self.inactive.add(r["erp_kayit_id"])
            else:
                self.transactions[r["erp_kayit_id"]] = r
                self.inactive.discard(r["erp_kayit_id"])
        if sess["mode"] == "full" and not incomplete:
            start, end = sess["range"]
            for rid, r in list(self.transactions.items()):
                d = r.get("belge_tarihi") or r.get("kayit_tarihi")
                if rid not in sent and start <= d <= end:
                    self.transactions.pop(rid)
                    self.inactive.add(rid)
        sess["status"] = "partially_completed" if incomplete else "completed"

    # --- parçalı tam görüntü (yayınlanana kadar hiçbir şey değişmez)
    def _snapshot(self, method: str, path: str, body: dict) -> httpx.Response:
        if not (self.approved and self.status == "production"):
            return self._err(409, "CONNECTOR_NOT_APPROVED")
        parts = path.split("/")
        if method == "POST" and len(parts) == 5:
            uid = str(uuid.uuid4())
            self.snapshots[uid] = {"open": body, "parts": {}, "status": "open"}
            return self._json(201, {"id": uid, "status": "open", "max_part_rows": 2000})
        snap = self.snapshots[parts[5]]
        if method == "DELETE":
            snap["status"] = "aborted"
            return self._json(200, {"id": parts[5], "status": "aborted"})
        if method == "PUT":
            snap["parts"][int(parts[-1])] = body["items"]
            return self._json(202, {"id": parts[5], "accepted_rows": len(body["items"])})
        rows = [r for _, items in sorted(snap["parts"].items()) for r in items]
        opened = snap["open"]
        kind = opened["tur"]
        totals: dict[str, Decimal] = {}
        for r in rows:
            key = r["para_birimi"] if kind == "donem_bakiyesi" else f"{r['yon']}:{r['para_birimi']}"
            totals[key] = totals.get(key, Decimal(0)) + Decimal(r["tutar"])
        declared = {k: Decimal(v) for k, v in body["toplamlar"].items()}
        if body["toplam_satir"] != len(rows) or declared != totals:
            return self._err(422, "integrity_mismatch")
        if body["eksik_satir"]:
            return self._err(422, "unresolved_rows", "eksik satir var")
        if not rows and not body["bos_beyan"]:
            return self._err(422, "empty_snapshot")
        current = (
            self.balances.get(opened["donem"], {})
            if kind == "donem_bakiyesi"
            else [i for y in opened["kapsam"] for i in self.open_items.get(y, [])]
        )
        if len(current) >= 100 and len(rows) < len(current) / 2 and not body["dusus_onayi"]:
            return self._err(409, "unexpected_drop", "kayit sayisi dustu")
        if kind == "donem_bakiyesi":
            grouped: dict[str, dict] = {}
            for r in rows:
                grouped.setdefault(r["cari_kod"], {"bakiye": []})["bakiye"].append(r)
            self.balances[opened["donem"]] = grouped
        else:
            for yon in opened["kapsam"]:
                self.open_items[yon] = [r for r in rows if r["yon"] == yon]
        snap["status"] = "published"
        return self._json(200, {"id": parts[5], "status": "published"})

    def _session_out(self, sid: str) -> dict:
        s = self.sessions[sid]
        return {
            "session_id": sid,
            "company_id": COMPANY_ID,
            "mode": s["mode"],
            "status": s["status"],
            "dry_run": s["dry_run"],
            "contract_version": "1",
            "max_chunk_rows": 5000,
            "skipped": s.get("skipped", 0),
            "rejected_rows": s.get("rejected", 0),
            "errors": s.get("errors", []),
        }

    def totals(self) -> list[dict]:
        agg: dict[tuple, list] = {}
        for r in self.transactions.values():
            key = (r.get("cari_kod"), "yerel", r.get("para_birimi", "TRY"))
            a = agg.setdefault(key, [0, Decimal(0), Decimal(0)])
            a[0] += 1
            a[1] += Decimal(str(r.get("borc", "0")))
            a[2] += Decimal(str(r.get("alacak", "0")))
            if r.get("doviz_cinsi"):
                k2 = (r.get("cari_kod"), "doviz", r["doviz_cinsi"])
                b = agg.setdefault(k2, [0, Decimal(0), Decimal(0)])
                b[0] += 1
                b[1] += Decimal(str(r.get("doviz_borc", "0")))
                b[2] += Decimal(str(r.get("doviz_alacak", "0")))
        return [
            {
                "cari_kod": k[0],
                "tur": k[1],
                "para_birimi": k[2],
                "satir": v[0],
                "borc": str(v[1]),
                "alacak": str(v[2]),
            }
            for k, v in agg.items()
        ]


# --------------------------------------------------------------------------- fixture'lar


@pytest.fixture
def erp(tmp_path) -> SyntheticErp:
    return SyntheticErp(tmp_path / "erp.sqlite")


@pytest.fixture
def server() -> FakeServer:
    return FakeServer()


@pytest.fixture
def workspace(tmp_path, erp) -> Path:
    ws = tmp_path / "ws"
    init_workspace(ws, mode="transactions", dialect="sqlite")
    text = (ws / "connector.yaml").read_text(encoding="utf-8")
    text = text.replace("range_start: '2024-01-01'", "range_start: '2026-01-01'").replace(
        'range_start: "2024-01-01"', 'range_start: "2026-01-01"'
    )
    (ws / "connector.yaml").write_text(text, encoding="utf-8")
    return ws


@pytest.fixture
def state(tmp_path) -> State:
    return State(tmp_path / "state.sqlite")


@pytest.fixture
def api(server, monkeypatch) -> ApiClient:
    return ApiClient(
        "https://test.invalid",
        server.api_key,
        transport=httpx.MockTransport(server.handler),
        sleep=lambda s: None,
    )


@pytest.fixture
def make_engine(workspace, erp, state, api):
    def _make(**overrides) -> SyncEngine:
        loaded = load_config(workspace)
        source = Source(ConnectionInfo(dialect="sqlite", database=str(erp.path)))
        return SyncEngine(loaded, source, overrides.get("api", api), state, company_id=COMPANY_ID)

    return _make


def today() -> date:
    from datetime import UTC, datetime

    return datetime.now(UTC).date()
