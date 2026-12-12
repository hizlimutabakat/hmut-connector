"""`hmut init`: AI-ready entegrasyon klasörü üretimi.

Dosyalar bağlayıcı ve sözleşme sürümüyle damgalanır. ``--upgrade`` müşterinin
``connector.yaml`` ve ``queries/`` dosyalarına dokunmadan yalnızca dokümanları, şemaları ve
openapi.json'u yeniler. Mevcut dosyanın üzerine ``--force`` olmadan yazılmaz.
"""

from __future__ import annotations

import json
import shutil
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from hmut import CONTRACT_VERSIONS, __version__
from hmut.config import config_json_schema
from hmut.contracts import CONTRACTS, json_schema
from hmut.errors import config_error

WORKSPACE_DIR = "hizlimutabakat-integration"

MODE_LABELS = {
    "transactions": "Hareket modu",
    "balances": "Bakiye + Açık Kalem modu",
    None: "seçilmedi",
}

MODE_BODY = {
    "transactions": (
        "Şirket **cari hareketlerini** gönderir; dönem bakiyeleri, açık alacaklar ve açık borçlar\n"
        "HızlıMutabakat'ta hareketlerden hesaplanır. Bakiye veya açık kalem **gönderme**; sunucu\n"
        "reddeder (`HMUT-API-005`). Gerekli entity'ler: `cari_cards`, `transactions`.\n"
        "Hareket geçmişi bir tarihten başlıyorsa o tarihe kadarki devri `belge_turu: DEVIR`\n"
        "satırı olarak gönder ve `history.opening_included: true` yaz; `false` iken HızlıMutabakat\n"
        "bu geçmişten bakiye ve açık kalem üretmez."
    ),
    "balances": (
        "Şirket **dönem bakiyelerini ve açık kalemlerini** gönderir. Entity'ler: `cari_cards`,\n"
        "`period_balances` (her dönem için tam bakiye görüntüsü, sorguda `:period_end`) ve\n"
        "`open_items` (açık alacak/borç kalemlerinin TAM listesi; alacakta vade zorunlu).\n"
        "`transactions` isteğe bağlıdır ve yalnızca fark raporunda kullanılır. Görüntü ya tamamen\n"
        "yayınlanır ya hiç: tek geçersiz satır varsa HızlıMutabakat'ta önceki veri kalır. Gerçekten\n"
        "sıfır kalem olabiliyorsa `empty_is_valid: true` yaz. Açık kalem mantığı ERP'ye özgüdür;\n"
        "hangi kalemin açık sayılacağına sorgu karar verir. Aynı belgenin taksitleri için ayrı satır\n"
        "ve `kalem_id` gönder. Kontrol için `period_balances.balances_check_query` tanımla.\n"
        "ERP hareket dökümü verebiliyorsa panelde Hareket moduna geçmek önerilir."
    ),
    None: (
        "Panelde entegrasyon modu seçilmemiş. Kullanıcıdan Ayarlar › Entegrasyonlar ekranında\n"
        "modu seçmesini iste; mod seçilmeden onaya gönderilemez."
    ),
}


def _template_text(rel: str) -> str:
    return (resources.files("hmut") / "templates" / "workspace" / rel).read_text(encoding="utf-8")


def _render(text: str, values: dict[str, str]) -> str:
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    return text


def openapi_subset() -> dict[str, Any]:
    """Bağlayıcının kullandığı uçların özeti (tam şema: sunucunun /openapi.json'u)."""

    def op(summary: str, auth: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {"summary": summary, "responses": {"200": {"description": "OK"}}}
        if auth:
            out["security"] = [{"ApiKey": []}]
        return out

    return {
        "openapi": "3.1.0",
        "info": {"title": "HızlıMutabakat Connector API (alt küme)", "version": __version__},
        "servers": [{"url": "https://hizlimutabakat.com"}],
        "components": {
            "securitySchemes": {"ApiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"}}
        },
        "paths": {
            "/api/v1/public/connector/pair": {"post": op("Tek kullanımlık kodla eşleşme", False)},
            "/api/v1/public/connector/heartbeat": {"post": op("Durum + komut + takvim")},
            "/api/v1/public/connector/approval-request": {"post": op("Doğrulama raporu (onaya)")},
            "/api/v1/public/connector/reconcile-totals": {"get": op("Hedef toplamlar")},
            "/api/v1/public/connector/disconnect": {"post": op("Bağlantıyı kaldır")},
            "/api/v1/public/cari-transactions/sessions": {"post": op("Aktarım oturumu aç")},
            "/api/v1/public/cari-transactions/sessions/{session_id}/chunks/{seq}": {
                "put": op("Parça gönder (idempotent)")
            },
            "/api/v1/public/cari-transactions/sessions/{session_id}/finalize": {
                "post": op("Kontrol toplamlarıyla kapat")
            },
            "/api/v1/public/cari-transactions/sessions/{session_id}": {
                "get": op("Oturum durumu"),
                "delete": op("Oturumu iptal et"),
            },
            "/api/v1/public/cari-balance-sync": {"post": op("Cari kartları gönder")},
            "/api/v1/public/snapshots": {"post": op("Tam görüntü aç (bakiye/açık kalem)")},
            "/api/v1/public/snapshots/{snapshot_id}/parts/{seq}": {"put": op("Parça gönder")},
            "/api/v1/public/snapshots/{snapshot_id}/finalize": {
                "post": op("Toplamlarla yayınla (ya hep ya hiç)")
            },
            "/api/v1/public/snapshots/{snapshot_id}": {"delete": op("Vazgeç")},
        },
    }


def init_workspace(
    target: Path,
    *,
    mode: str | None,
    dialect: str = "mssql",
    erp_type: str | None = None,
    template_dir: Path | None = None,
    force: bool = False,
    upgrade: bool = False,
) -> dict[str, Any]:
    target.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    skipped: list[str] = []
    values = {
        "version": __version__,
        "contracts": ", ".join(CONTRACT_VERSIONS),
        "mode_label": MODE_LABELS.get(mode, mode or "seçilmedi"),
        "mode_body": MODE_BODY.get(mode, MODE_BODY[None]),
        "erp_type": erp_type or "generic",
        "dialect": dialect,
    }

    def write(rel: str, content: str, *, user_owned: bool) -> None:
        path = target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            allowed = (force and not upgrade) if user_owned else (force or upgrade)
            if not allowed:
                skipped.append(rel)
                return
        path.write_text(content, encoding="utf-8")
        written.append(rel)

    guide = _render(_template_text("AGENT_GUIDE.md"), values)
    write("CLAUDE.md", guide, user_owned=False)
    write("AGENTS.md", guide, user_owned=False)
    write("README.md", _render(_template_text("README.md"), values), user_owned=False)
    write(
        "openapi.json", json.dumps(openapi_subset(), ensure_ascii=False, indent=2), user_owned=False
    )
    write(
        "schemas/connector.schema.json",
        json.dumps(config_json_schema(), ensure_ascii=False, indent=2),
        user_owned=False,
    )
    for name, contract in CONTRACTS.items():
        if contract.supported:
            write(
                f"schemas/{name}.json",
                json.dumps(json_schema(name), ensure_ascii=False, indent=2, default=str),
                user_owned=False,
            )
    fields = resources.files("hmut") / "templates" / "contract" / "connector-fields.md"
    write("schemas/FIELDS.md", fields.read_text(encoding="utf-8"), user_owned=False)
    for rel in ("examples/readonly_user.sql", "examples/erp_patterns.md"):
        write(rel, _template_text(rel), user_owned=False)
    write(
        "adapters/README.md",
        "Bu klasöre kod koymayın. Veritabanı dışında iki kaynak desteklenir ve kod gerektirmez:\n"
        "dışa aktarım dosyaları (dialect: files) ve HTTP API (dialect: rest). Bkz. CLAUDE.md §7.\n",
        user_owned=False,
    )
    write(".gitignore", ".hmut/\n*.sqlite\nsecrets.json\nsecret.key\n", user_owned=True)

    if template_dir is not None:
        if not (template_dir / "connector.yaml").exists():
            raise config_error("HMUT-CFG-001", f"Şablon eksik: {template_dir.name}")
        write(
            "connector.yaml",
            (template_dir / "connector.yaml").read_text(encoding="utf-8"),
            user_owned=True,
        )
        for sql in sorted((template_dir / "queries").glob("*.sql")):
            write(f"queries/{sql.name}", sql.read_text(encoding="utf-8"), user_owned=True)
    else:
        yaml_text = _render(_template_text("connector.transactions.yaml"), values)
        if mode == "balances":
            data = yaml.safe_load(yaml_text)
            data["entities"]["transactions"]["enabled"] = False
            data["entities"]["period_balances"] = {
                "query_file": "queries/period_balances.sql",
                "strategy": "full",
                "periods_back": 1,
                "mapping": {
                    "cari_kod": "CARI_KOD",
                    "cari_unvan": "UNVAN",
                    "tutar": "BAKIYE",
                    "para_birimi": "DOVIZ",
                },
            }
            data["entities"]["open_items"] = {
                "query_file": "queries/open_items.sql",
                "strategy": "full",
                "directions": ["alacak", "borc"],
                "mapping": {
                    "yon": {"column": "YON", "map": {"A": "alacak", "B": "borc"}},
                    "cari_kod": "CARI_KOD",
                    "belge_no": "BELGE_NO",
                    "belge_tarihi": "BELGE_TARIHI",
                    "vade_tarihi": "VADE",
                    "tutar": "KALAN",
                    "para_birimi": {"column": "DOVIZ", "default": "TRY"},
                },
            }
            yaml_text = (
                "# Bakiye + Açık Kalem modu: hareketler yalnızca fark raporu için (isteğe bağlı)\n"
                + yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
            )
        write("connector.yaml", yaml_text, user_owned=True)
        rels = [
            "queries/cari_cards.sql",
            "queries/transactions.sql",
            "queries/transactions_window.sql",
            "queries/transactions_ids.sql",
            "queries/balances_check.sql",
        ]
        if mode == "balances":
            rels += ["queries/period_balances.sql", "queries/open_items.sql"]
        for rel in rels:
            write(rel, _template_text(rel), user_owned=True)
    return {"path": str(target), "written": written, "skipped": skipped}


# --------------------------------------------------------------------------- şablonlar


def templates_root() -> Path:
    return Path(str(resources.files("hmut") / "templates" / "erp"))


def list_templates() -> list[dict[str, Any]]:
    out = []
    root = templates_root()
    for meta_file in sorted(root.glob("*/template.yaml")):
        meta = yaml.safe_load(meta_file.read_text(encoding="utf-8")) or {}
        out.append(
            {
                "name": meta_file.parent.name,
                "title": meta.get("title"),
                "erp": meta.get("erp"),
                "dialect": meta.get("dialect"),
                "status": meta.get("status", "unverified"),
                "versions": meta.get("versions"),
                "notes": meta.get("notes"),
            }
        )
    return out


def template_path(name: str) -> Path:
    path = templates_root() / name
    if not (path / "template.yaml").exists():
        raise config_error(
            "HMUT-CFG-001",
            f"Şablon bulunamadı: {name}",
            "Mevcut şablonlar: hmut templates list",
        )
    return path


def copy_template(name: str, target: Path) -> None:  # pragma: no cover - yardımcı
    shutil.copytree(template_path(name), target, dirs_exist_ok=True)
