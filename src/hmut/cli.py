"""`hmut` komut satırı.

Her bilgi komutunda ``--json``: çıktı ``{"ok": bool, ...}`` biçimindedir; hata durumunda
``{"ok": false, "error": {"code", "message", "hint"}}`` ve dokümante exit code (errors.py).
Kimlik, şifre ve satır verisi hiçbir çıktıda yer almaz.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import ssl
import subprocess
import sys
from dataclasses import dataclass
from decimal import Decimal
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import typer

from hmut import CONTRACT_VERSIONS, __version__
from hmut.api import DEFAULT_SERVER, ApiClient
from hmut.config import LoadedConfig, load_config
from hmut.database import Source, build_source, process_bits
from hmut.errors import (
    CATALOG,
    EXIT_CONFIG,
    EXIT_INTERNAL,
    EXIT_RECONCILE,
    EXIT_SECURITY,
    EXIT_VALIDATION,
    HmutError,
)
from hmut.paths import Paths, get_paths
from hmut.secrets import SecretStore
from hmut.state import State

app = typer.Typer(add_completion=False, no_args_is_help=True, help="HızlıMutabakat ERP Connector")
db_app = typer.Typer(no_args_is_help=True, help="ERP veritabanı bağlantısı")
query_app = typer.Typer(no_args_is_help=True, help="SQL sorgu testleri")
service_app = typer.Typer(no_args_is_help=True, help="Arka plan servisi")
templates_app = typer.Typer(no_args_is_help=True, help="Hazır ERP şablonları")
approval_app = typer.Typer(no_args_is_help=True, help="Panel onayı")
app.add_typer(db_app, name="db")
app.add_typer(query_app, name="query")
app.add_typer(service_app, name="service")
app.add_typer(templates_app, name="templates")
app.add_typer(approval_app, name="approval")

JsonOpt = typer.Option(False, "--json", help="Makine okunur JSON çıktı")


# --------------------------------------------------------------------------- bağlam


@dataclass
class Ctx:
    paths: Paths
    state: State
    secrets: SecretStore

    @property
    def identity(self) -> dict[str, Any]:
        return self.state.get("identity") or {}

    def api(self, *, auth: bool = True) -> ApiClient:
        server = self.identity.get("server") or os.environ.get("HMUT_SERVER") or DEFAULT_SERVER
        key = self.secrets.connector_key() if auth else None
        if auth and not key:
            raise HmutError(
                "HMUT-AUTH-001",
                "Bağlayıcı eşleştirilmemiş.",
                EXIT_SECURITY,
                "Panelden eşleştirme kodu alın ve çalıştırın: hmut connect",
            )
        client = ApiClient(server, key)
        client.gzip = "gzip" in ((self.state.get("last_heartbeat") or {}).get("features") or [])
        return client

    def loaded(self) -> LoadedConfig:
        workspace = self.state.get("workspace")
        try:
            return load_config()
        except (HmutError, PermissionError):
            if workspace and Path(workspace).exists():
                return load_config(Path(workspace))
            raise

    def source(self, loaded: LoadedConfig) -> Source:
        src = loaded.config.source
        return build_source(
            self.secrets.connection(src.connection),
            timeout=src.query_timeout_seconds,
            fetch_size=src.fetch_size,
        )


def ctx() -> Ctx:
    from hmut.paths import is_system_install

    if is_system_install() and os.name != "nt":
        os.umask(0o002)  # entegrasyon klasörü `hmut` grubunca düzenlenebilsin
    paths = get_paths()
    _setup_logging(paths)
    return Ctx(paths, State(paths.state_db), SecretStore(paths))


def _setup_logging(paths: Paths) -> None:
    root = logging.getLogger("hmut")
    if root.handlers:
        return
    handler = RotatingFileHandler(
        paths.logs / "hmut.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root.addHandler(handler)
    root.setLevel(logging.INFO)


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, set):
        return sorted(value)
    return str(value)


def emit(data: dict[str, Any], as_json: bool, human: str | None = None) -> None:
    if as_json:
        typer.echo(json.dumps(data, ensure_ascii=False, indent=2, default=_jsonable))
    else:
        typer.echo(
            human
            if human is not None
            else json.dumps(data, ensure_ascii=False, indent=2, default=_jsonable)
        )


def fail(exc: HmutError, as_json: bool) -> None:
    if as_json:
        typer.echo(
            json.dumps(
                {"ok": False, "error": exc.as_dict()},
                ensure_ascii=False,
                indent=2,
                default=_jsonable,
            )
        )
    else:
        typer.secho(f"Hata [{exc.code}]: {exc.message}", fg=typer.colors.RED, err=True)
        if exc.hint:
            typer.secho(f"Ne yapmalı: {exc.hint}", err=True)
    raise typer.Exit(exc.exit_code)


def guarded(as_json: bool):
    """HmutError → yapılandırılmış çıktı + exit code; beklenmeyen hata log'a, kullanıcıya kod."""

    class _G:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            if exc is None or isinstance(exc, typer.Exit):
                return False
            if isinstance(exc, HmutError):
                fail(exc, as_json)
            logging.getLogger("hmut").exception("beklenmeyen hata")
            fail(
                HmutError(
                    "HMUT-INTERNAL",
                    f"Beklenmeyen hata: {type(exc).__name__}",
                    EXIT_INTERNAL,
                    "Ayrıntı: hmut logs",
                ),
                as_json,
            )
            return True

    return _G()


# --------------------------------------------------------------------------- eşleştirme


@app.command()
def connect(
    code: str = typer.Option(None, "--code", help="Panelde üretilen tek kullanımlık kod"),
    server: str = typer.Option(None, "--server", help="Sunucu (varsayılan hizlimutabakat.com)"),
    as_json: bool = JsonOpt,
):
    """Bağlayıcıyı panelde oluşturulan kodla HızlıMutabakat hesabına eşleştirir."""
    with guarded(as_json):
        c = ctx()
        if not code:
            code = typer.prompt("Eşleştirme kodu (HM-XXXXX-XXXXX)")
        base = server or os.environ.get("HMUT_SERVER") or DEFAULT_SERVER
        api = ApiClient(base)
        loaded = None
        try:
            loaded = c.loaded()
        except HmutError:
            pass
        response = api.pair(
            code.strip(),
            os_info=_os_info(),
            dialect=loaded.config.source.dialect if loaded else None,
        )
        c.secrets.set_connector_key(response["api_key"])
        identity = {
            "server": base,
            "connector_id": response["connector_id"],
            "connector_name": response["connector_name"],
            "company_id": response["company_id"],
            "company_name": response["company_name"],
            "integration_mode": response.get("integration_mode"),
            "status": response.get("status"),
        }
        c.state.set("identity", identity)
        c.state.set(
            "last_heartbeat",
            {
                "schedule": response.get("schedule") or {},
                "heartbeat_interval_seconds": response.get("heartbeat_interval_seconds"),
            },
        )
        emit(
            {"ok": True, **identity, "secret_backend": c.secrets.backend.name},
            as_json,
            f"Bağlandı: {identity['company_name']} · {identity['connector_name']}\n"
            f"Entegrasyon modu: {identity['integration_mode'] or 'seçilmedi (panelden seçin)'}\n"
            "Sonraki adım: hmut init",
        )


@app.command()
def disconnect(
    yes: bool = typer.Option(False, "--yes", help="Onay sorma"),
    as_json: bool = JsonOpt,
):
    """Bağlantıyı kaldırır: sunucuda kimliği iptal eder ve yerelde siler."""
    with guarded(as_json):
        c = ctx()
        if not yes and not typer.confirm("Bağlayıcının kimliği iptal edilecek. Emin misiniz?"):
            raise typer.Exit(0)
        try:
            c.api().disconnect()
        except HmutError as exc:
            if exc.code not in ("HMUT-AUTH-002", "HMUT-AUTH-001"):
                raise
        c.secrets.delete_connector_key()
        c.state.delete("identity")
        emit(
            {"ok": True},
            as_json,
            "Bağlantı kaldırıldı. Aktarılmış veriler HızlıMutabakat'ta kalır.",
        )


# --------------------------------------------------------------------------- çalışma alanı


@app.command()
def init(
    directory: Path = typer.Option(
        None, "--dir", help="Klasör (varsayılan ./hizlimutabakat-integration)"
    ),
    template: str = typer.Option(None, "--template", help="Hazır şablon adı"),
    dialect: str = typer.Option("mssql", "--dialect"),
    force: bool = typer.Option(False, "--force", help="Mevcut yaml/sql dosyalarının üzerine yaz"),
    upgrade: bool = typer.Option(False, "--upgrade", help="Yalnızca doküman/şemaları güncelle"),
    as_json: bool = JsonOpt,
):
    """AI-ready entegrasyon klasörünü oluşturur."""
    from hmut.workspace import init_workspace, template_path

    with guarded(as_json):
        c = ctx()
        from hmut.paths import default_workspace

        target = (directory or default_workspace()).resolve()
        try:
            if directory is None and (Path.cwd() / "connector.yaml").exists():
                target = Path.cwd().resolve()
        except PermissionError:
            pass
        identity = c.identity
        result = init_workspace(
            target,
            mode=identity.get("integration_mode"),
            dialect=dialect,
            erp_type=template,
            template_dir=template_path(template) if template else None,
            force=force,
            upgrade=upgrade,
        )
        c.state.set("workspace", str(target))
        emit(
            {"ok": True, **result},
            as_json,
            f"Entegrasyon klasörü: {target}\n"
            f"Yazılan: {len(result['written'])}, korunan: {len(result['skipped'])}\n"
            "Sonraki adım: hmut db configure",
        )


@templates_app.command("list")
def templates_list(as_json: bool = JsonOpt):
    """Hazır ERP şablonlarını listeler (durum: unverified / verified)."""
    from hmut.workspace import list_templates

    with guarded(as_json):
        items = list_templates()
        emit(
            {"ok": True, "templates": items},
            as_json,
            "\n".join(f"{t['name']:<20} {t['status']:<11} {t['title']}" for t in items),
        )


# --------------------------------------------------------------------------- veritabanı


@db_app.command("configure")
def db_configure(
    alias: str = typer.Option(None, "--alias", help="Bağlantı takma adı (connector.yaml)"),
    dialect: str = typer.Option(None, "--dialect", help="mssql|postgresql|mysql|sqlite|odbc"),
    host: str = typer.Option(None, "--host"),
    port: int = typer.Option(None, "--port"),
    database: str = typer.Option(None, "--database", help="Veritabanı adı / SQLite dosyası"),
    username: str = typer.Option(None, "--username"),
    driver: str = typer.Option(None, "--driver", help="ODBC sürücü adı"),
    dsn: str = typer.Option(None, "--dsn", help="ODBC DSN"),
    trust_server_certificate: bool = typer.Option(False, "--trust-server-certificate"),
    as_json: bool = JsonOpt,
):
    """ERP bağlantısını güvenli depoya kaydeder. Şifre yalnızca gizli girişle veya
    HMUT_DB_PASSWORD ortam değişkeniyle alınır; komut satırında verilmez."""
    with guarded(as_json):
        c = ctx()
        loaded = None
        try:
            loaded = c.loaded()
        except HmutError:
            pass
        alias = alias or (loaded.config.source.connection if loaded else "ERP_DATABASE")
        dialect = dialect or (loaded.config.source.dialect if loaded else None)
        interactive = sys.stdin.isatty() and not as_json
        if not dialect:
            dialect = typer.prompt("Bağlantı türü (mssql/postgresql/mysql/sqlite/odbc)")
        if dialect == "sqlite":
            database = database or typer.prompt("SQLite dosya yolu")
        elif not dsn:
            host = host or (typer.prompt("Sunucu", default="localhost") if interactive else None)
            database = database or (typer.prompt("Veritabanı") if interactive else None)
            username = username or (
                typer.prompt("Kullanıcı (salt okunur önerilir)") if interactive else None
            )
        password = os.environ.get("HMUT_DB_PASSWORD")
        if password is None and username and interactive:
            password = typer.prompt("Şifre", hide_input=True)
        info = {
            "dialect": dialect,
            "host": host,
            "port": port,
            "database": database,
            "username": username,
            "password": password,
            "driver": driver,
            "dsn": dsn,
            "options": {"trust_server_certificate": True} if trust_server_certificate else {},
        }
        c.secrets.set_connection(alias, info)
        emit(
            {
                "ok": True,
                "alias": alias,
                "dialect": dialect,
                "secret_backend": c.secrets.backend.name,
            },
            as_json,
            f"Bağlantı '{alias}' güvenli depoya kaydedildi. Test: hmut db test",
        )


@db_app.command("test")
def db_test(as_json: bool = JsonOpt):
    """Bağlantıyı ve kullanıcının yazma yetkisini kontrol eder."""
    with guarded(as_json):
        c = ctx()
        loaded = c.loaded()
        source = c.source(loaded)
        with source.connection():
            pass
        privileges = source.write_privileges()
        data = {
            "ok": privileges["writable"] is not True,
            "dialect": source.info.dialect,
            "connection": source.info.redacted(),
            "writable": privileges["writable"],
            "evidence": privileges["evidence"],
        }
        human = "Bağlantı başarılı."
        if privileges["writable"]:
            human += (
                "\nUYARI [HMUT-DB-002]: kullanıcının yazma yetkisi var. Salt okunur kullanıcı "
                "kullanın (examples/readonly_user.sql)."
            )
        elif privileges["writable"] is None:
            human += "\nYazma yetkisi kontrol edilemedi; salt okunur kullanıcı kullandığınızdan emin olun."
        emit(data, as_json, human)
        if privileges["writable"]:
            raise typer.Exit(EXIT_SECURITY)


@db_app.command("inspect")
def db_inspect(
    like: str = typer.Option(None, "--like", help="Tablo adı filtresi (SQL LIKE: CARI%)"),
    max_tables: int = typer.Option(500, "--max-tables"),
    as_json: bool = JsonOpt,
):
    """Şema metadata'sı (tablo, kolon, tip, anahtar, index, satır tahmini). Satır verisi yok."""
    with guarded(as_json):
        c = ctx()
        loaded = c.loaded()
        data = c.source(loaded).inspect(like=like, max_tables=max_tables)
        human = "\n".join(
            f"{t['name']:<40} {t['row_estimate'] if t['row_estimate'] is not None else '?':>10} "
            f"satır  {len(t['columns'])} kolon"
            for t in data["tables"]
        )
        emit({"ok": True, **data}, as_json, human)


# --------------------------------------------------------------------------- sorgu / doğrulama


@query_app.command("test")
def query_test_cmd(
    file: str = typer.Argument(..., help="queries/... dosyası"),
    entity: str = typer.Option(None, "--entity", help="Entity (varsayılan: dosyayı kullanan)"),
    sample: int = typer.Option(0, "--sample", min=0, max=20, help="Maskeli örnek satır sayısı"),
    max_rows: int = typer.Option(10_000, "--max-rows", min=1, max=1_000_000),
    as_json: bool = JsonOpt,
):
    """Sorguyu çalıştırır, sözleşmeye göre doğrular ve istatistik döner."""
    from hmut.validate import query_test

    with guarded(as_json):
        c = ctx()
        loaded = c.loaded()
        rel = Path(file).as_posix()
        if rel not in loaded.queries:
            path = (Path.cwd() / file).resolve()
            try:
                rel = path.relative_to(loaded.root.resolve()).as_posix()
            except ValueError:
                pass
        if rel not in loaded.queries:
            raise HmutError(
                "HMUT-CFG-003", f"Sorgu connector.yaml'da kullanılmıyor: {file}", EXIT_CONFIG
            )
        if entity is None:
            entity = next(
                (
                    n
                    for n, e in loaded.config.entities.items()
                    if rel
                    in {
                        e.query_file,
                        getattr(e.rolling_window, "query_file", None),
                        getattr(e.full_refresh, "query_file", None),
                    }
                ),
                None,
            )
        result = query_test(loaded, c.source(loaded), rel, entity, max_rows=max_rows, sample=sample)
        emit(result, as_json)
        if not result["ok"]:
            raise typer.Exit(EXIT_VALIDATION)


@app.command()
def validate(
    offline: bool = typer.Option(False, "--offline", help="Veritabanına bağlanmadan"),
    allow_writable_user: bool = typer.Option(False, "--allow-writable-user"),
    as_json: bool = JsonOpt,
):
    """connector.yaml, sorgular, strateji ve eşleştirmeyi doğrular."""
    from hmut.validate import validate as run_validate

    with guarded(as_json):
        c = ctx()
        loaded = c.loaded()
        source = None if offline else c.source(loaded)
        result = run_validate(
            loaded,
            source,
            allow_writable_user=allow_writable_user,
            mode=c.identity.get("integration_mode"),
        )
        emit(result, as_json, _validate_human(result))
        if not result["ok"]:
            raise typer.Exit(EXIT_VALIDATION)


def _validate_human(result: dict[str, Any]) -> str:
    lines = [
        f"Doğrulama: {'TAMAM' if result['ok'] else 'SORUN VAR'}  ({result['fingerprint'][:19]}…)"
    ]
    for name, entity in result["entities"].items():
        lines.append(f"- {name}: {'kapalı' if not entity['enabled'] else entity.get('strategy')}")
        lines += [f"    HATA {p['code']}: {p['message']}" for p in entity["problems"]]
        lines += [f"    uyarı {w['code']}: {w['message']}" for w in entity["warnings"]]
    db = result.get("database", {})
    if db.get("problem"):
        lines.append(f"HATA {db['problem']['code']}: {db['problem']['message']}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- senkron


def _engine(c: Ctx, loaded: LoadedConfig, *, local_only: bool):
    from hmut.sync import SyncEngine

    api = None if local_only else c.api()
    return (
        SyncEngine(loaded, c.source(loaded), api, c.state, company_id=c.identity.get("company_id")),
        api,
    )


def _heartbeat(c: Ctx, api: ApiClient) -> dict[str, Any]:
    from hmut.agent import Agent

    agent = Agent(c.state, api, load=c.loaded, on_new_key=c.secrets.set_connector_key)
    return agent.heartbeat()


@app.command()
def sync(
    dry_run: bool = typer.Option(False, "--dry-run", help="Sunucu doğrular, hiçbir şey yazılmaz"),
    entity: list[str] = typer.Option(None, "--entity", help="Yalnızca bu entity (tekrarlanabilir)"),
    full: bool = typer.Option(False, "--full", help="Tam yenileme (silme tespiti)"),
    local: bool = typer.Option(False, "--local", help="Sunucuya göndermeden yalnızca yerel test"),
    as_json: bool = JsonOpt,
):
    """Manuel senkron. Üretim aktarımı yalnızca panel onayından sonra yapılır."""
    with guarded(as_json):
        c = ctx()
        loaded = c.loaded()
        engine, api = _engine(c, loaded, local_only=local)
        if api is not None:
            hb = _heartbeat(c, api)  # sunucu güncel ayar parmak izini bilsin
            if not dry_run and not hb.get("write_allowed"):
                raise HmutError(
                    "HMUT-API-002",
                    hb.get("write_block_message") or "Bağlayıcı henüz onaylanmadı.",
                    5,
                    "Önce: hmut sync --dry-run → hmut approval request → panelden onay.",
                )
        names = entity or [n for n, e in loaded.config.entities.items() if e.enabled]
        names = sorted(names, key=lambda n: (n != "cari_cards", n))
        results = []
        for name in names:
            stats = engine.run(name, dry_run=dry_run or local, force_full=full, local_only=local)
            results.append(stats.as_dict())
        emit(
            {"ok": True, "dry_run": dry_run or local, "results": results},
            as_json,
            "\n".join(
                f"{r['entity']}: okunan {r['rows_read']}, gönderilen {r['rows_sent']}, "
                f"değişmeyen {r['rows_unchanged']}, geçersiz {r['rows_invalid']}, "
                f"reddedilen {r['rows_rejected']} ({r['server_status'] or r['mode']})"
                for r in results
            ),
        )


@app.command()
def reconcile(
    details: bool = typer.Option(False, "--details", help="Farklı carileri listele"),
    tolerance: str = typer.Option("0.01", "--tolerance"),
    as_json: bool = JsonOpt,
):
    """ERP ile HızlıMutabakat toplamlarını (cari × para birimi) karşılaştırır."""
    from hmut.reconcile import compare, source_totals, target_totals

    with guarded(as_json):
        c = ctx()
        loaded = c.loaded()
        src, kind = source_totals(loaded, c.source(loaded))
        tgt, truncated = target_totals(c.api())
        result = compare(
            src, tgt, tolerance=Decimal(tolerance), compare_rows=kind == "transactions_query"
        )
        result.source_kind = kind
        result.target_truncated = truncated
        c.state.set("last_reconcile", result.summary())
        data = result.as_dict(details=details)
        emit(
            data,
            as_json,
            f"Karşılaştırılan hesap: {result.compared}, farklı: {len(result.mismatches)}, "
            f"en büyük fark: {result.max_abs_difference}",
        )
        if not result.ok:
            raise typer.Exit(EXIT_RECONCILE)


@approval_app.command("request")
def approval_request(as_json: bool = JsonOpt):
    """Doğrulama + dry-run raporunu panele gönderir. Aktarımı yönetici panelden başlatır."""
    from hmut.validate import validate as run_validate

    with guarded(as_json):
        c = ctx()
        loaded = c.loaded()
        check = run_validate(loaded, c.source(loaded), mode=c.identity.get("integration_mode"))
        if not check["ok"]:
            raise HmutError(
                "HMUT-VAL-001",
                "Doğrulama başarısız; önce sorunları giderin.",
                EXIT_VALIDATION,
                "hmut validate",
            )
        entities: dict[str, Any] = {}
        warnings: list[str] = []
        for name, entity in loaded.config.entities.items():
            if not entity.enabled:
                continue
            run = next(
                (
                    r
                    for r in c.state.last_runs(name, limit=20)
                    if r["status"] == "dry_run"
                    and (r.get("stats") or {}).get("fingerprint") == loaded.fingerprint
                ),
                None,
            )
            if run is None:
                raise HmutError(
                    "HMUT-VAL-001",
                    f"'{name}' için güncel ayarla yapılmış dry-run yok.",
                    EXIT_VALIDATION,
                    "Çalıştırın: hmut sync --dry-run",
                )
            st = run["stats"]
            entities[name] = {
                "strategy": entity.strategy,
                "row_count": int(st.get("rows_sent") or 0),
                "debit_total": st.get("debit_total") if name == "transactions" else None,
                "credit_total": st.get("credit_total") if name == "transactions" else None,
                "currencies": st.get("currencies") or [],
                "date_min": st.get("date_min"),
                "date_max": st.get("date_max"),
                "rejected_rows": int(st.get("rows_rejected") or 0)
                + int(st.get("rows_invalid") or 0),
                "dry_run_session_id": st.get("session_id"),
            }
            warnings += st.get("warnings") or []
            warnings += [w["message"] for w in check["entities"].get(name, {}).get("warnings", [])]
        api = c.api()
        _heartbeat(c, api)
        payload: dict[str, Any] = {
            "config_fingerprint": loaded.fingerprint,
            "entities": entities,
            "warnings": list(dict.fromkeys(warnings))[:50],
        }
        last_reconcile = c.state.get("last_reconcile")
        if last_reconcile:
            payload["reconcile"] = {
                "compared_accounts": last_reconcile["compared_accounts"],
                "mismatched_accounts": last_reconcile["mismatched_accounts"],
                "max_abs_difference": last_reconcile["max_abs_difference"],
                "tolerance": last_reconcile["tolerance"],
            }
        response = api.approval_request(payload)
        emit(
            {"ok": True, **response, "fingerprint": loaded.fingerprint},
            as_json,
            response.get("message"),
        )


# --------------------------------------------------------------------------- durum


@app.command()
def status(as_json: bool = JsonOpt):
    """Bağlayıcı durumu: eşleşme, mod, onay, entity'lerin son çalışmaları."""
    with guarded(as_json):
        c = ctx()
        identity = c.identity
        last = c.state.get("last_heartbeat") or {}
        fingerprint = None
        workspace_error = None
        try:
            loaded = c.loaded()
            fingerprint = loaded.fingerprint
        except HmutError as exc:
            workspace_error = exc.as_dict()
        entities = {}
        for run in reversed(c.state.last_runs(limit=50)):
            entities[run["entity"]] = {
                "last_status": run["status"],
                "mode": run["mode"],
                "dry_run": bool(run["dry_run"]),
                "started_at": run["started_at"],
                "finished_at": run["finished_at"],
                "error_code": run["error_code"],
            }
        data = {
            "ok": True,
            "version": __version__,
            "connected": bool(identity.get("connector_id")),
            "company_name": identity.get("company_name"),
            "connector_name": identity.get("connector_name"),
            "integration_mode": identity.get("integration_mode"),
            "status": identity.get("status"),
            "write_allowed": last.get("write_allowed"),
            "write_block_code": last.get("write_block_code"),
            "last_heartbeat_at": c.state.get("last_heartbeat_at"),
            "config_fingerprint": fingerprint,
            "workspace": c.state.get("workspace"),
            "workspace_error": workspace_error,
            "schedule": last.get("schedule"),
            "paused_locally": c.state.get("paused_locally", False),
            "dead_letters": c.state.dead_letter_count(),
            "entities": entities,
        }
        human = (
            f"hmut {__version__} · "
            + (
                f"{data['company_name']} / {data['connector_name']}"
                if data["connected"]
                else "eşleşmemiş (hmut connect)"
            )
            + f"\nDurum: {data['status'] or '-'} · mod: {data['integration_mode'] or '-'} · "
            f"üretim yazma: {'açık' if data['write_allowed'] else 'kapalı'}"
        )
        emit(data, as_json, human)


@app.command()
def logs(
    dead_letters: bool = typer.Option(False, "--dead-letters", help="Reddedilen satır kimlikleri"),
    limit: int = typer.Option(50, "--limit"),
    as_json: bool = JsonOpt,
):
    """Son çalışmalar, ölü mektup kayıtları veya log dosyasının sonu (satır verisi içermez)."""
    with guarded(as_json):
        c = ctx()
        if dead_letters:
            emit({"ok": True, "dead_letters": c.state.dead_letters(limit)}, as_json)
            return
        if as_json:
            emit({"ok": True, "runs": c.state.last_runs(limit=limit)}, True)
            return
        log_file = c.paths.logs / "hmut.log"
        lines = (
            log_file.read_text(encoding="utf-8").splitlines()[-limit:] if log_file.exists() else []
        )
        emit({}, False, "\n".join(lines) or "Log yok.")


@app.command()
def doctor(
    codes: bool = typer.Option(False, "--codes", help="Hata kodu kataloğu"),
    as_json: bool = JsonOpt,
):
    """Sistem, sürücü, ağ ve yapılandırma kontrolü."""
    with guarded(as_json):
        if codes:
            emit(
                {"ok": True, "codes": CATALOG},
                as_json,
                "\n".join(f"{k}  {v}" for k, v in CATALOG.items()),
            )
            return
        c = ctx()
        checks: list[dict[str, Any]] = []

        def add(name: str, ok: bool | None, detail: str = "") -> None:
            checks.append({"check": name, "ok": ok, "detail": detail})

        add("python", True, f"{platform.python_version()} {process_bits()}-bit")
        add("os", True, _os_info())
        add("tls", True, ssl.OPENSSL_VERSION)
        add("state_dir", os.access(c.paths.home, os.W_OK), str(c.paths.home))
        add("secret_backend", True, c.secrets.backend.name)
        for module, label in (("pyodbc", "ODBC"), ("psycopg", "PostgreSQL"), ("pymysql", "MySQL")):
            try:
                __import__(module)
                add(f"driver:{label}", True, module)
            except ImportError:
                add(f"driver:{label}", None, "kurulu değil (gerekiyorsa)")
        try:
            import pyodbc  # type: ignore

            drivers = pyodbc.drivers()
            add(
                "odbc_drivers",
                True if drivers else None,
                ", ".join(drivers)[:200]
                or "kurulu ODBC sürücüsü yok (MSSQL için Microsoft ODBC Driver 18 gerekir)",
            )
            if sys.platform.startswith("win"):
                dsns = list(pyodbc.dataSources().keys())
                add("odbc_dsn", True, f"{process_bits()}-bit DSN'ler: {', '.join(dsns)[:200]}")
        except ImportError:
            pass
        identity = c.identity
        add(
            "paired",
            True if identity.get("connector_id") else None,
            identity.get("company_name") or "henüz eşleşmedi: hmut connect",
        )
        if identity.get("connector_id"):
            try:
                hb = _heartbeat(c, c.api())
                add("server", True, f"durum={hb.get('status')} mod={hb.get('integration_mode')}")
                if hb.get("update_required"):
                    add("version", False, f"en az {hb.get('min_version')} gerekli: hmut update")
            except HmutError as exc:
                add("server", False, f"{exc.code} {exc.message}")
        try:
            loaded = c.loaded()
            add("workspace", True, str(loaded.root))
            try:
                with c.source(loaded).connection():
                    add("database", True, loaded.config.source.dialect)
            except HmutError as exc:
                add("database", False, f"{exc.code} {exc.message}")
        except HmutError as exc:
            add("workspace", None, exc.message)
        ok = all(ch["ok"] is not False for ch in checks)
        emit(
            {"ok": ok, "checks": checks},
            as_json,
            "\n".join(
                f"{'OK ' if ch['ok'] else ('-- ' if ch['ok'] is None else 'XX ')}"
                f"{ch['check']:<16} {ch['detail']}"
                for ch in checks
            ),
        )
        if not ok:
            raise typer.Exit(EXIT_CONFIG)


# --------------------------------------------------------------------------- servis


@app.command()
def run(
    once: bool = typer.Option(False, "--once", help="Tek döngü (test)"),
):
    """Arka plan döngüsü: heartbeat + zamanlanmış senkron (servis bunu çalıştırır)."""
    from hmut.agent import Agent
    from hmut.reconcile import compare, source_totals, target_totals

    with guarded(False):
        c = ctx()
        api = c.api()

        def run_entity(name: str, dry: bool):
            loaded = c.loaded()
            engine, _ = _engine(c, loaded, local_only=False)
            return engine.run(name, dry_run=dry)

        def do_reconcile() -> dict[str, Any]:
            loaded = c.loaded()
            src, kind = source_totals(loaded, c.source(loaded))
            tgt, _ = target_totals(api)
            result = compare(src, tgt, compare_rows=kind == "transactions_query")
            c.state.set("last_reconcile", result.summary())
            return result.summary()

        agent = Agent(
            c.state,
            api,
            load=c.loaded,
            run_entity=run_entity,
            reconcile=do_reconcile,
            on_new_key=c.secrets.set_connector_key,
        )
        logging.getLogger("hmut").info("hmut run başladı (sürüm %s)", __version__)
        agent.run_forever(max_ticks=1 if once else None)


SYSTEMD_UNIT = """[Unit]
Description=HizliMutabakat ERP Connector (hmut)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
Environment=HMUT_HOME={home}
WorkingDirectory={workspace}
ExecStart={exe} run
Restart=always
RestartSec=30
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths={home}
PrivateTmp=true

[Install]
WantedBy=multi-user.target
"""


@service_app.command("install")
def service_install(
    user: str = typer.Option(
        None, "--user", help="Servis kullanıcısı (Linux; varsayılan: sudo eden)"
    ),
    as_json: bool = JsonOpt,
):
    """Arka plan servisini kurar (Linux: systemd, Windows: WinSW). Yalnızca onaylı bağlayıcıda."""
    with guarded(as_json):
        c = ctx()
        last = c.state.get("last_heartbeat") or {}
        if not last.get("write_allowed"):
            raise HmutError(
                "HMUT-API-002",
                "Servis kurulumu için önce panel onayı gerekli.",
                5,
                "hmut approval request → panelden onay → tekrar deneyin.",
            )
        if c.secrets.backend.name == "os-keyring":
            raise HmutError(
                "HMUT-CFG-005",
                "Kimlik masaüstü anahtarlığında; arka plan servisi buna erişemez.",
                2,
                "HMUT_SECRET_BACKEND=file ile `hmut connect` ve `hmut db configure` adımlarını "
                "yineleyin.",
            )
        workspace = c.state.get("workspace") or str(c.paths.home)
        if sys.platform.startswith("win"):
            _install_windows_service(c, workspace)
            emit({"ok": True, "service": "hmut"}, as_json, "Windows servisi kuruldu ve başlatıldı.")
            return
        if not sys.platform.startswith("linux"):
            raise HmutError("HMUT-CFG-005", "Bu işletim sisteminde servis kurulumu yok.", 2)
        if os.geteuid() != 0:
            raise HmutError(
                "HMUT-CFG-005", "Servis kurulumu root yetkisi ister: sudo hmut service install", 4
            )
        service_user = user or _home_owner(c.paths.home)
        if service_user == "root":
            raise HmutError("HMUT-CFG-005", "Servis root olarak çalıştırılmaz; --user verin.", 4)
        exe = shutil.which("hmut") or sys.argv[0]
        unit = SYSTEMD_UNIT.format(
            user=service_user, home=c.paths.home, exe=exe, workspace=workspace
        )
        Path("/etc/systemd/system/hmut.service").write_text(unit, encoding="utf-8")
        _restore_ownership(c.paths.home, service_user)
        subprocess.run(["systemctl", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "enable", "--now", "hmut.service"], check=True)
        emit(
            {"ok": True, "unit": "/etc/systemd/system/hmut.service", "user": service_user},
            as_json,
            f"Servis kuruldu ve başlatıldı (kullanıcı: {service_user}): systemctl status hmut",
        )


def _restore_ownership(home: Path, user: str) -> None:
    """Root ile çalışan komut durum klasöründe dosya bıraktıysa servis kullanıcısına geri ver."""
    for path in [home, *home.rglob("*")]:
        try:
            if path.stat().st_uid == 0:
                shutil.chown(path, user=user, group=user)
        except (OSError, LookupError):
            continue


def _home_owner(home: Path) -> str:
    """Servis, kimlik ve durumun sahibi olan kullanıcıyla çalışır (sistem kurulumunda `hmut`)."""
    import pwd

    return pwd.getpwuid(home.stat().st_uid).pw_name


def _install_windows_service(c: Ctx, workspace: str) -> None:
    from importlib import resources

    exe = Path(sys.executable if getattr(sys, "frozen", False) else shutil.which("hmut") or "")
    wrapper = exe.with_name("hmut-service.exe")
    if not wrapper.exists():
        raise HmutError("HMUT-CFG-005", "hmut-service.exe bulunamadı; install.ps1 ile kurun.", 2)
    template = (resources.files("hmut") / "templates" / "windows" / "hmut-service.xml").read_text(
        encoding="utf-8"
    )
    xml = (
        template.replace("{exe}", str(exe))
        .replace("{workspace}", workspace)
        .replace("{home}", str(c.paths.home))
    )
    wrapper.with_suffix(".xml").write_text(xml, encoding="utf-8")
    subprocess.run([str(wrapper), "install"], check=True)
    subprocess.run([str(wrapper), "start"], check=True)


@service_app.command("start")
def service_start(as_json: bool = JsonOpt):
    with guarded(as_json):
        _systemctl("start")
        emit({"ok": True}, as_json, "Servis başlatıldı.")


@service_app.command("stop")
def service_stop(as_json: bool = JsonOpt):
    with guarded(as_json):
        _systemctl("stop")
        emit({"ok": True}, as_json, "Servis durduruldu.")


def _systemctl(action: str) -> None:
    if sys.platform.startswith("win"):
        exe = Path(sys.executable if getattr(sys, "frozen", False) else shutil.which("hmut") or "")
        subprocess.run([str(exe.with_name("hmut-service.exe")), action], check=True)
        return
    if not sys.platform.startswith("linux"):
        raise HmutError("HMUT-CFG-005", "Bu işletim sisteminde servis yönetimi yok.", 2)
    subprocess.run(["systemctl", action, "hmut.service"], check=True)


@service_app.command("uninstall")
def service_uninstall(as_json: bool = JsonOpt):
    """Servisi durdurup kaldırır (bağlayıcı kimliği ve ayarlar kalır)."""
    with guarded(as_json):
        if sys.platform.startswith("win"):
            _systemctl("stop")
            _systemctl("uninstall")
        else:
            subprocess.run(["systemctl", "disable", "--now", "hmut.service"], check=False)
            Path("/etc/systemd/system/hmut.service").unlink(missing_ok=True)
            subprocess.run(["systemctl", "daemon-reload"], check=False)
        emit({"ok": True}, as_json, "Servis kaldırıldı.")


@app.command()
def update(
    check: bool = typer.Option(False, "--check", help="Yalnızca yeni sürüm var mı bak"),
    as_json: bool = JsonOpt,
):
    """Güvenli sürüm güncelleme: imza + özet doğrulaması, atomik değiştirme, geri dönüş."""
    from hmut.update import Updater, install_binary

    with guarded(as_json):
        updater = Updater()
        plan = updater.plan()
        data = {"ok": True, "current": plan.current, "latest": plan.latest, "needed": plan.needed}
        if check or not plan.needed:
            emit(
                data,
                as_json,
                f"Kurulu: {plan.current} · Son: {plan.latest}"
                + ("" if plan.needed else " · güncel"),
            )
            return
        if not getattr(sys, "frozen", False):
            raise HmutError(
                "HMUT-UPD-003",
                "Bu kurulum Python paketi olarak yapılmış; pip ile güncelleyin.",
                2,
                f"pip install --upgrade hmut-connector=={plan.latest}",
            )
        current = Path(sys.executable).resolve()
        new = updater.download(plan, current.parent)
        install_binary(new, current)
        if sys.platform.startswith("linux") and shutil.which("systemctl"):
            subprocess.run(["systemctl", "try-restart", "hmut.service"], check=False)
        emit({**data, "updated": True}, as_json, f"Güncellendi: {plan.current} → {plan.latest}")


@app.command()
def version(as_json: bool = JsonOpt):
    emit(
        {"ok": True, "version": __version__, "contracts": list(CONTRACT_VERSIONS)},
        as_json,
        f"hmut {__version__}",
    )


def _os_info() -> str:
    return f"{platform.system()} {platform.release()} {platform.machine()}"[:120]


def main() -> None:  # pragma: no cover
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
