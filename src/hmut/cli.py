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
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import typer

from hmut import CONTRACT_VERSIONS, __version__
from hmut.api import DEFAULT_SERVER, ApiClient
from hmut.config import LoadedConfig, load_config, source_identity
from hmut.contracts import CONTRACTS
from hmut.database import Source, build_source, process_bits
from hmut.errors import (
    CATALOG,
    EXIT_CONFIG,
    EXIT_INTERNAL,
    EXIT_LOCKED,
    EXIT_RECONCILE,
    EXIT_SECURITY,
    EXIT_VALIDATION,
    HmutError,
)
from hmut.paths import INSTANCE_ENV, Paths, get_paths, instance_name, service_name
from hmut.secrets import SecretStore
from hmut.state import State

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="HızlıMutabakat ERP Connector. Numaralı menü için: hmut menu",
)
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
        loaded = self._load_config()
        # Onay verinin geldiği kaynağı da kapsar: başka veritabanına bağlanmak yeniden onay ister
        connection = self.secrets.connection(loaded.config.source.connection)
        loaded.source_identity = source_identity(connection)
        return loaded

    def _load_config(self) -> LoadedConfig:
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
            config=src,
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
            if exc is None or isinstance(exc, typer.Exit | typer.Abort | KeyboardInterrupt):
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
        previous = c.identity
        if previous.get("company_id") not in (None, response["company_id"]):
            # Başka şirkete eşleşti: eski şirketin izleri yeni şirkete aktarımı eksiltmesin
            for entity in CONTRACTS:
                c.state.reset_entity(entity)
        if previous.get("connector_id") != response["connector_id"] and c.state.has_hashes(
            "transactions"
        ):
            c.state.request_full(sorted(CONTRACTS))
        c.state.set("paused_locally", False)  # yeni bağlayıcı eski duraklatmayı devralmaz
        c.state.delete("last_control")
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
    dialect: str = typer.Option(
        None, "--dialect", help="mssql|postgresql|mysql|sqlite|odbc|files|rest"
    ),
    host: str = typer.Option(None, "--host"),
    port: int = typer.Option(None, "--port"),
    database: str = typer.Option(None, "--database", help="Veritabanı adı / SQLite dosyası"),
    username: str = typer.Option(None, "--username"),
    driver: str = typer.Option(None, "--driver", help="ODBC sürücü adı"),
    dsn: str = typer.Option(None, "--dsn", help="ODBC DSN"),
    trust_server_certificate: bool = typer.Option(False, "--trust-server-certificate"),
    auth: str = typer.Option(None, "--auth", help="rest: bearer|header|basic|none"),
    auth_header: str = typer.Option(None, "--auth-header", help="rest: jeton başlığının adı"),
    allow_http: bool = typer.Option(
        False, "--allow-http", help="rest: yerel ağda şifresiz http adresine izin ver"
    ),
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
            dialect = typer.prompt("Bağlantı türü (mssql/postgresql/mysql/sqlite/odbc/files/rest)")
        if dialect == "sqlite":
            database = database or typer.prompt("SQLite dosya yolu")
        elif dialect == "files":
            database = database or (typer.prompt("Dışa aktarım klasörü") if interactive else None)
        elif dialect == "rest":
            host = host or (typer.prompt("API adresi (https://…)") if interactive else None)
            if auth not in (None, "bearer", "header", "basic", "none"):
                raise HmutError("HMUT-CFG-004", f"Geçersiz --auth: {auth}", EXIT_CONFIG)
        elif not dsn:
            host = host or (typer.prompt("Sunucu", default="localhost") if interactive else None)
            database = database or (typer.prompt("Veritabanı") if interactive else None)
            username = username or (
                typer.prompt("Kullanıcı (salt okunur önerilir)") if interactive else None
            )
        password = os.environ.get("HMUT_DB_PASSWORD")
        if password is None and interactive:
            if dialect == "rest" and auth != "none":
                password = typer.prompt("API jetonu/şifresi", hide_input=True)
            elif username:
                password = typer.prompt("Şifre", hide_input=True)
        options: dict[str, Any] = {}
        if trust_server_certificate:
            options["trust_server_certificate"] = True
        if dialect == "rest":
            options.update({k: v for k, v in (("auth", auth), ("auth_header", auth_header)) if v})
            if allow_http:
                options["allow_http"] = True
        info = {
            "dialect": dialect,
            "host": host,
            "port": port,
            "database": database,
            "username": username,
            "password": password,
            "driver": driver,
            "dsn": dsn,
            "options": options,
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
                        getattr(e.deletion_check, "query_file", None),
                        e.balances_check_query,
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
    lines += [f"uyarı: {w}" for w in result.get("warnings", [])]
    db = result.get("database", {})
    if db.get("problem"):
        lines.append(f"HATA {db['problem']['code']}: {db['problem']['message']}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- senkron


def _engine(c: Ctx, loaded: LoadedConfig, *, local_only: bool, accept_drop: bool = False):
    from hmut.sync import SyncEngine, write_guard

    api = None if local_only else c.api()
    return (
        SyncEngine(
            loaded,
            c.source(loaded),
            api,
            c.state,
            company_id=c.identity.get("company_id"),
            guard=write_guard(c.state, loaded.fingerprint),
            accept_drop=accept_drop,
        ),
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
    full: bool = typer.Option(False, "--full", help="Baştan gönder (tam yenileme)"),
    accept_drop: bool = typer.Option(
        False, "--accept-drop", help="Kayıt sayısındaki büyük azalmayı/silmeyi bilerek onayla"
    ),
    local: bool = typer.Option(False, "--local", help="Sunucuya göndermeden yalnızca yerel test"),
    as_json: bool = JsonOpt,
):
    """Manuel senkron. Üretim aktarımı yalnızca panel onayından sonra yapılır."""
    with guarded(as_json):
        c = ctx()
        loaded = c.loaded()
        engine, api = _engine(c, loaded, local_only=local, accept_drop=accept_drop)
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
                f"reddedilen {r['rows_rejected']}, silinen {r['rows_deleted']} "
                f"({r['server_status'] or r['mode']})"
                + "".join(f"\n  uyarı: {w}" for w in r["warnings"])
                for r in results
            ),
        )


def _production_control(c: Ctx, loaded: LoadedConfig, api: ApiClient):
    """ERP bakiyesi ↔ HızlıMutabakat'taki güncel toplamlar (sorgu ve aktarım birlikte denetlenir)."""
    from hmut.reconcile import independent_control, target_totals

    server, truncated = target_totals(api)
    return independent_control(
        loaded, c.source(loaded), server=None if truncated or not server else server
    )


def _checked_control(c: Ctx, loaded: LoadedConfig, api: ApiClient, resync: Callable[[], None]):
    """Üretim kontrolü. Fark çıkarsa ERP'ye bu arada kayıt girilmiş olabilir: hareketler bir kez daha
    aktarılır, kontrol yinelenir ve yalnızca iki turda da farklı çıkan hesaplar sayılır."""
    report = _production_control(c, loaded, api)
    if not report.result.mismatches:
        return report
    entity = loaded.config.entities.get("transactions")
    if entity is not None and entity.enabled and _last(c).get("write_allowed"):
        try:
            resync()
        except HmutError as exc:
            if exc.exit_code != EXIT_LOCKED:  # servis o sırada zaten aktarıyor olabilir
                raise
    second = _production_control(c, loaded, api)
    second.keep_confirmed(report)
    return second


def _last(c: Ctx) -> dict[str, Any]:
    return c.state.get("last_heartbeat") or {}


def _publish_control(c: Ctx, loaded: LoadedConfig, api: ApiClient, report) -> bool | None:
    """Fark listesini gönderir, sonra kontrolü kaydeder. Kayıt ve liste aynı zamanı taşır; liste
    ulaşmadıysa sunucu kontrolü güncel saymaz ve kimseye otomatik gönderim yapmaz.

    Dönüş: ``True`` gönderildi, ``False`` gönderilemedi, ``None`` gönderilmesi gerekmiyor."""
    record = report.record(loaded.fingerprint)
    last = _last(c)
    published: bool | None = None
    if last.get("write_allowed") and "balance_differences" in (last.get("features") or []):
        api.fingerprint = loaded.fingerprint
        try:
            api.put_balance_check(
                {
                    "company_id": c.identity.get("company_id"),
                    "kontrol_zamani": record["checked_at"],
                    **report.balance_list(),
                }
            )
            published = True
            c.state.set("last_published_control", record["checked_at"])
        except HmutError as exc:
            published = False
            logging.getLogger("hmut").warning("fark listesi gönderilemedi: %s", exc.code)
    c.state.set("last_control", record)
    return published


@app.command()
def reconcile(
    details: bool = typer.Option(False, "--details", help="Farklı carileri listele"),
    tolerance: str = typer.Option("0.01", "--tolerance"),
    erp_report: Path = typer.Option(
        None, "--erp-report", help="ERP'den alınan bakiye raporu (CSV); kontrol sorgusu yoksa"
    ),
    as_of: str = typer.Option(
        None, "--as-of", help="Raporun tarihi (YYYY-AA-GG, varsayılan bugün)"
    ),
    decimal: str = typer.Option(None, "--decimal", help="Rapordaki ondalık ayırıcı: comma|dot"),
    transfer: bool = typer.Option(
        False, "--transfer", help="Yalnızca gönderilen verinin eksiksiz ulaştığını denetle"
    ),
    as_json: bool = JsonOpt,
):
    """ERP'nin kendi bakiyesi ile aktarılan veriyi (cari × para birimi) karşılaştırır."""
    from datetime import UTC, date, datetime

    from hmut.reconcile import (
        DEFAULT_TOLERANCE,
        REPORT_MAX_AGE_DAYS,
        compare,
        control_entities,
        independent_control,
        read_erp_report,
        source_totals,
        target_totals,
    )

    with guarded(as_json):
        c = ctx()
        loaded = c.loaded()
        limit = Decimal(tolerance)
        if decimal not in (None, "comma", "dot"):
            raise HmutError("HMUT-REC-003", "--decimal comma veya dot olmalı.", EXIT_VALIDATION)
        try:
            day = date.fromisoformat(as_of) if as_of else None
        except ValueError as exc:
            raise HmutError(
                "HMUT-REC-003", "--as-of YYYY-AA-GG biçiminde olmalı.", EXIT_VALIDATION
            ) from exc
        if not transfer and (erp_report or control_entities(loaded)):
            rows = read_erp_report(erp_report, decimal=decimal) if erp_report else None
            production = bool(_last(c).get("write_allowed"))
            published = None
            if production and rows is None and day is None and limit == DEFAULT_TOLERANCE:
                # Panelde görünen sonuçla aynı kontrol (karşı taraf HızlıMutabakat'taki veridir)
                engine, api = _engine(c, loaded, local_only=False)
                report = _checked_control(
                    c, loaded, api, lambda: engine.run("transactions", dry_run=False)
                )
                published = _publish_control(c, loaded, api, report)
            else:
                report = independent_control(
                    loaded, c.source(loaded), as_of=day, erp_report=rows, tolerance=limit
                )
                recent = (datetime.now(UTC).date() - report.as_of).days <= REPORT_MAX_AGE_DAYS
                if not production:
                    c.state.set("last_control", report.record(loaded.fingerprint))
                elif rows is not None and recent and limit == DEFAULT_TOLERANCE:
                    published = _publish_control(c, loaded, c.api(), report)
                # Üretimde eski tarihli veya farklı toleranslı kontrol yalnızca ekrana yazılır
            result = report.result
            data = {
                **result.as_dict(details=details),
                **{k: report.payload()[k] for k in ("independent", "as_of", "scope", "totals")},
                "published": published,
            }
            human = (
                f"ERP bakiyesiyle karşılaştırılan hesap: {result.compared}, "
                f"farklı: {len(result.mismatches)}, en büyük fark: {result.max_abs_difference}"
            )
            if published is not None:
                human += (
                    "\nFarklı cariler panele gönderildi."
                    if published
                    else "\nFark listesi panele gönderilemedi; servis yeniden dener."
                )
        else:
            src, kind = source_totals(loaded, c.source(loaded))
            tgt, truncated = target_totals(c.api())
            result = compare(src, tgt, tolerance=limit)
            result.source_kind = kind
            result.target_truncated = truncated
            note = (
                "Bu kontrol yalnızca gönderilen verinin ulaştığını gösterir; üretim onayı için "
                "ERP'nin kendi bakiyesiyle karşılaştırma gerekir (balances_check_query veya "
                "--erp-report)."
            )
            data = {**result.as_dict(details=details), "independent": False, "note": note}
            human = (
                f"Karşılaştırılan hesap: {result.compared}, farklı: {len(result.mismatches)}, "
                f"en büyük fark: {result.max_abs_difference}\n{note}"
            )
        emit(data, as_json, human)
        if not result.ok:
            raise typer.Exit(EXIT_RECONCILE)


def _approval_control(c: Ctx, loaded: LoadedConfig, *, details: bool) -> dict[str, Any]:
    """Onay raporuna girecek bağımsız bakiye kontrolü (varsa sorgu yeniden çalıştırılır).

    ``details``: sunucu en büyük farkları (cari kodu ve ünvanıyla) kabul ediyor."""
    from datetime import UTC, datetime, timedelta

    from hmut.reconcile import (
        APPROVAL_DIFFERENCES,
        REPORT_MAX_AGE_DAYS,
        card_names,
        control_entities,
        independent_control,
    )

    if control_entities(loaded):
        source = c.source(loaded)
        report = independent_control(loaded, source)
        c.state.set("last_control", report.record(loaded.fingerprint))
        payload = report.payload()
        if details:
            rows = report.balance_list(limit=APPROVAL_DIFFERENCES)["farklar"]
            names = card_names(loaded, source, {r["cari_kod"] for r in rows})
            payload["differences"] = [
                {**r, "cari_unvan": (names.get(r["cari_kod"]) or "")[:255] or None} for r in rows
            ]
        return payload
    last = c.state.get("last_control") or {}
    fresh = last.get("checked_at") and datetime.now(UTC) - datetime.fromisoformat(
        last["checked_at"]
    ) < timedelta(days=REPORT_MAX_AGE_DAYS)
    if last.get("fingerprint") == loaded.fingerprint and fresh:
        return last["payload"]
    raise HmutError(
        "HMUT-REC-002",
        "Üretim onayı için ERP'nin kendi bakiyesiyle karşılaştırma gerekli.",
        EXIT_VALIDATION,
        "connector.yaml'da balances_check_query tanımlayın veya güncel ayarla çalıştırın: "
        "hmut reconcile --erp-report rapor.csv --as-of YYYY-AA-GG",
    )


def dry_run_for(state: State, entity: str, fingerprint: str | None) -> dict[str, Any] | None:
    """Verilen ayarlarla yapılmış son deneme aktarımı."""
    return next(
        (
            r
            for r in state.last_runs(entity, limit=20)
            if r["status"] == "dry_run" and (r.get("stats") or {}).get("fingerprint") == fingerprint
        ),
        None,
    )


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
        warnings: list[str] = list(check.get("warnings") or [])
        for name, entity in loaded.config.entities.items():
            if not entity.enabled:
                continue
            run = dry_run_for(c.state, name, loaded.fingerprint)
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
                "rejected_rows": int(st.get("unresolved_rows") or 0),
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
        features = _last(c).get("features") or []
        control = _approval_control(c, loaded, details="balance_differences" in features)
        if "contract_v1_1" not in features:  # eski sunucu yalnızca özet sayıları tanır
            control = {
                k: control[k]
                for k in (
                    "compared_accounts",
                    "mismatched_accounts",
                    "max_abs_difference",
                    "tolerance",
                )
            }
        payload["reconcile"] = control
        response = api.approval_request(payload)
        emit(
            {"ok": True, **response, "fingerprint": loaded.fingerprint},
            as_json,
            response.get("message"),
        )


# --------------------------------------------------------------------------- menü


@app.command()
def menu():
    """Numaralı menü: durum, sıradaki adım ve bütün işlemler (komut ezberlemeden)."""
    from hmut.menu import run_menu

    with guarded(False):
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise HmutError(
                "HMUT-CFG-007",
                "Menü yalnızca etkileşimli terminalde açılır.",
                EXIT_CONFIG,
                "Betik veya AI aracı komutları doğrudan kullanır: hmut --help",
            )
        command = typer.main.get_command(app)
        run_menu(
            ctx(), lambda args: command.main(args=args, prog_name="hmut", standalone_mode=False)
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
            live = c.state.get(f"runtime:{run['entity']}") or {}
            entities[run["entity"]] = {
                "unresolved_rows": live.get("unresolved_rows"),
                "covered_through": live.get("covered_through"),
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
            "last_control": c.state.get("last_control"),
            "full_resync_pending": c.state.get("force_full") or [],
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
    from hmut.reconcile import control_entities

    with guarded(False):
        c = ctx()
        api = c.api()

        def run_entity(name: str, dry: bool):
            loaded = c.loaded()
            engine, _ = _engine(c, loaded, local_only=False)
            return engine.run(name, dry_run=dry)

        def do_reconcile() -> dict[str, Any] | None:
            loaded = c.loaded()
            if not control_entities(loaded):
                return None  # tanımlı kontrol yok (onay ERP raporuyla verilmiş olabilir)
            report = _checked_control(c, loaded, api, lambda: run_entity("transactions", False))
            _publish_control(c, loaded, api, report)
            return c.state.get("last_control")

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
Description=HizliMutabakat ERP Connector ({name})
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
        unit_file = Path(f"/etc/systemd/system/{service_name()}.service")
        unit = SYSTEMD_UNIT.format(
            name=service_name(), user=service_user, home=c.paths.home, exe=exe, workspace=workspace
        )
        unit_file.write_text(unit, encoding="utf-8")
        _restore_ownership(c.paths.home, service_user)
        subprocess.run(["systemctl", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "enable", "--now", unit_file.name], check=True)
        emit(
            {"ok": True, "unit": str(unit_file), "user": service_user},
            as_json,
            f"Servis kuruldu ve başlatıldı (kullanıcı: {service_user}): "
            f"systemctl status {service_name()}",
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
    base = exe.with_name("hmut-service.exe")
    if not base.exists():
        raise HmutError("HMUT-CFG-005", "hmut-service.exe bulunamadı; install.ps1 ile kurun.", 2)
    wrapper = _windows_wrapper(exe)
    if wrapper != base:
        shutil.copyfile(base, wrapper)
    template = (resources.files("hmut") / "templates" / "windows" / "hmut-service.xml").read_text(
        encoding="utf-8"
    )
    xml = (
        template.replace("<id>hmut</id>", f"<id>{service_name()}</id>")
        .replace("Connector</name>", f"Connector ({service_name()})</name>")
        .replace("{exe}", str(exe))
        .replace("{workspace}", workspace)
        .replace("{home}", str(c.paths.home))
    )
    wrapper.with_suffix(".xml").write_text(xml, encoding="utf-8")
    subprocess.run([str(wrapper), "install"], check=True)
    subprocess.run([str(wrapper), "start"], check=True)


def _windows_wrapper(exe: Path) -> Path:
    name = instance_name()
    return exe.with_name(f"hmut-service-{name}.exe" if name else "hmut-service.exe")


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
        subprocess.run([str(_windows_wrapper(exe)), action], check=True)
        return
    if not sys.platform.startswith("linux"):
        raise HmutError("HMUT-CFG-005", "Bu işletim sisteminde servis yönetimi yok.", 2)
    subprocess.run(["systemctl", action, f"{service_name()}.service"], check=True)


@service_app.command("uninstall")
def service_uninstall(as_json: bool = JsonOpt):
    """Servisi durdurup kaldırır (bağlayıcı kimliği ve ayarlar kalır)."""
    with guarded(as_json):
        if sys.platform.startswith("win"):
            _systemctl("stop")
            _systemctl("uninstall")
        else:
            subprocess.run(
                ["systemctl", "disable", "--now", f"{service_name()}.service"], check=False
            )
            Path(f"/etc/systemd/system/{service_name()}.service").unlink(missing_ok=True)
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
            subprocess.run(
                ["systemctl", "try-restart", "hmut.service", "hmut-*.service"], check=False
            )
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


def _take_instance(argv: list[str]) -> list[str]:
    """``--instance AD`` komutun herhangi bir yerinde yazılabilir (aynı sunucuda ikinci firma)."""
    out: list[str] = []
    args = iter(argv)
    for arg in args:
        if arg == "--instance":
            os.environ[INSTANCE_ENV] = next(args, "")
        elif arg.startswith("--instance="):
            os.environ[INSTANCE_ENV] = arg.split("=", 1)[1]
        else:
            out.append(arg)
    try:
        if INSTANCE_ENV in os.environ and instance_name() is None:
            raise ValueError("--instance için bir ad yazın.")
    except ValueError as exc:
        raise SystemExit(f"Hata [HMUT-CFG-005]: {exc}") from exc
    return out


def main() -> None:
    sys.argv[1:] = _take_instance(sys.argv[1:])
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
