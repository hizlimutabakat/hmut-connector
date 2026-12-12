"""ERP veritabanı erişimi: salt okunur oturum, zaman aşımı, yazma yetkisi kontrolü, metadata.

Salt okunurluk katmanları (B1):
1. Müşteriye salt okunur DB kullanıcısı önerilir; ``write_privileges`` yazma yetkisini katalogdan
   kontrol eder ve üretime geçişi engeller.
2. Her sorgu salt okunur oturumda çalışır (PostgreSQL ``default_transaction_read_only``, MySQL
   ``TRANSACTION READ ONLY``, SQLite ``mode=ro`` + ``query_only``, MSSQL
   ``ApplicationIntent=ReadOnly``) ve sonunda **rollback** edilir.
3. sqlguard tek SELECT dışındaki her şeyi reddeder.
"""

from __future__ import annotations

import re
import struct
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote_plus

from hmut.errors import config_error, database_error

if TYPE_CHECKING:
    from datetime import datetime

    from hmut.config import SourceConfig

_DRIVER_HINTS = {
    "mssql": "pip paketi: pyodbc + Microsoft ODBC Driver 18 for SQL Server",
    "odbc": "pip paketi: pyodbc + ERP'nin ODBC sürücüsü",
    "postgresql": "pip paketi: psycopg[binary]",
    "mysql": "pip paketi: PyMySQL",
    "oracle": "pip paketi: oracledb",
}


def process_bits() -> int:
    return struct.calcsize("P") * 8


@dataclass
class ConnectionInfo:
    dialect: str
    database: str | None = None
    host: str | None = None
    port: int | None = None
    username: str | None = None
    password: str | None = None
    driver: str | None = None  # ODBC sürücü adı
    dsn: str | None = None
    options: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConnectionInfo:
        known = {k: data.get(k) for k in cls.__dataclass_fields__ if k in data}
        return cls(**known)

    def redacted(self) -> dict[str, Any]:
        return {
            "dialect": self.dialect,
            "host": self.host,
            "port": self.port,
            "database": self.database,
            "username": self.username,
            "driver": self.driver,
            "dsn": self.dsn,
            "password": "***" if self.password else None,
        }


def _odbc_connect_string(info: ConnectionInfo) -> str:
    parts = []
    if info.dsn:
        parts.append(f"DSN={info.dsn}")
    else:
        parts.append(f"DRIVER={{{info.driver or 'ODBC Driver 18 for SQL Server'}}}")
        server = info.host or "localhost"
        if info.port:
            server = f"{server},{info.port}"
        parts.append(f"SERVER={server}")
    if info.database:
        parts.append(f"DATABASE={info.database}")
    if info.username:
        parts.append(f"UID={info.username}")
        parts.append(f"PWD={{{info.password or ''}}}")
    else:
        parts.append("Trusted_Connection=yes")
    if info.dialect == "mssql":
        parts.append("ApplicationIntent=ReadOnly")
        parts.append(f"Encrypt={info.options.get('encrypt', 'yes')}")
        if info.options.get("trust_server_certificate"):
            parts.append("TrustServerCertificate=yes")
    return ";".join(parts)


class Source:
    """SQLAlchemy tabanlı kaynak (MSSQL, PostgreSQL, MySQL, SQLite, Oracle)."""

    def __init__(self, info: ConnectionInfo, *, timeout_seconds: int = 120, fetch_size: int = 2000):
        self.info = info
        self.timeout = timeout_seconds
        self.fetch_size = fetch_size
        self._engine = None

    @property
    def sqlite_like(self) -> bool:
        return self.info.dialect == "sqlite"

    def data_as_of(self) -> datetime | None:
        """Veri okunduğu andan eskiyse (ör. dosya dışa aktarımı) ait olduğu an; değilse None."""
        return None

    # ------------------------------------------------------------------ bağlantı
    def _url(self) -> str:
        i = self.info
        if i.dialect == "sqlite":
            if not i.database:
                raise config_error("HMUT-CFG-004", "SQLite için dosya yolu gerekli.")
            return f"sqlite:///file:{i.database}?mode=ro&uri=true"
        auth = ""
        if i.username:
            auth = quote_plus(i.username)
            if i.password:
                auth += ":" + quote_plus(i.password)
            auth += "@"
        host = i.host or "localhost"
        port = f":{i.port}" if i.port else ""
        if i.dialect == "postgresql":
            return f"postgresql+psycopg://{auth}{host}{port}/{i.database or ''}"
        if i.dialect == "mysql":
            return f"mysql+pymysql://{auth}{host}{port}/{i.database or ''}"
        if i.dialect == "oracle":
            return f"oracle+oracledb://{auth}{host}{port}/?service_name={i.database or ''}"
        if i.dialect in ("mssql", "odbc"):
            return "mssql+pyodbc:///?odbc_connect=" + quote_plus(_odbc_connect_string(i))
        raise config_error("HMUT-CFG-004", f"Desteklenmeyen bağlantı türü: {i.dialect}")

    def engine(self):
        if self._engine is not None:
            return self._engine
        from sqlalchemy import create_engine, event
        from sqlalchemy.exc import NoSuchModuleError

        connect_args: dict[str, Any] = {}
        if self.info.dialect == "postgresql":
            ms = self.timeout * 1000
            connect_args["options"] = (
                f"-c default_transaction_read_only=on -c statement_timeout={ms}"
            )
            connect_args["connect_timeout"] = 15
        elif self.info.dialect == "mysql":
            connect_args["connect_timeout"] = 15
            connect_args["read_timeout"] = self.timeout
        try:
            engine = create_engine(self._url(), connect_args=connect_args, pool_pre_ping=True)
        except (ImportError, NoSuchModuleError) as exc:
            raise database_error(
                "HMUT-DB-003",
                f"{self.info.dialect} sürücüsü kurulu değil.",
                _DRIVER_HINTS.get(self.info.dialect),
            ) from exc

        dialect = self.info.dialect
        timeout = self.timeout

        @event.listens_for(engine, "connect")
        def _on_connect(dbapi_conn, _record):  # pragma: no cover - sürücüye bağlı
            if dialect == "sqlite":
                dbapi_conn.execute("PRAGMA query_only = ON")
            elif dialect == "mysql":
                cur = dbapi_conn.cursor()
                cur.execute("SET SESSION TRANSACTION READ ONLY")
                cur.execute(f"SET SESSION max_execution_time = {int(timeout * 1000)}")
                cur.close()
            elif dialect in ("mssql", "odbc"):
                try:
                    dbapi_conn.timeout = int(timeout)
                except Exception:  # noqa: BLE001
                    pass

        self._engine = engine
        return engine

    @contextmanager
    def connection(self) -> Iterator[Any]:
        from sqlalchemy.exc import DBAPIError, OperationalError

        try:
            conn = self.engine().connect()
        except (ImportError, ModuleNotFoundError) as exc:
            raise database_error(
                "HMUT-DB-003",
                f"{self.info.dialect} sürücüsü kurulu değil.",
                _DRIVER_HINTS.get(self.info.dialect),
            ) from exc
        except (OperationalError, DBAPIError) as exc:
            raise database_error(
                "HMUT-DB-001",
                "ERP veritabanına bağlanılamadı.",
                _connect_hint(self.info, exc),
                reason=_short(exc),
            ) from exc
        try:
            if self.sqlite_like:
                self._install_sqlite_deadline(conn)
            yield conn
        finally:
            try:
                conn.rollback()  # salt okunur: hiçbir şey commit edilmez
            finally:
                conn.close()

    def _install_sqlite_deadline(self, conn) -> None:
        raw = conn.connection.dbapi_connection
        deadline = time.monotonic() + self.timeout

        def _check() -> int:
            return 1 if time.monotonic() > deadline else 0

        raw.set_progress_handler(_check, 10_000)

    # ------------------------------------------------------------------ sorgu
    def stream(self, sql: str, params: dict[str, Any] | None = None) -> Iterator[list[dict]]:
        """Sorgu sonucunu ``fetch_size``'lık parçalar halinde verir (tüm sonuç belleğe alınmaz)."""
        from sqlalchemy import text
        from sqlalchemy.exc import DBAPIError, OperationalError

        from hmut.sqlguard import strip_comments

        sql = strip_comments(sql)
        bound = self._bind(sql, params or {})
        with self.connection() as conn:
            try:
                result = conn.execution_options(stream_results=True).execute(text(sql), bound)
                keys = list(result.keys())
                while True:
                    chunk = result.fetchmany(self.fetch_size)
                    if not chunk:
                        break
                    yield [dict(zip(keys, row, strict=False)) for row in chunk]
            except (OperationalError, DBAPIError) as exc:
                message = _short(exc).lower()
                if (
                    "interrupt" in message
                    or "timeout" in message
                    or "canceling statement" in message
                ):
                    raise database_error(
                        "HMUT-DB-004",
                        f"Sorgu {self.timeout} sn içinde bitmedi.",
                        "Sorguya index kullanan bir filtre ekleyin veya "
                        "source.query_timeout_seconds değerini artırın.",
                    ) from exc
                raise database_error(
                    "HMUT-DB-005", "Sorgu çalıştırılamadı.", reason=_short(exc)
                ) from exc

    def _bind(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        """Yalnızca sorguda geçen parametreler; SQLite'ta tarih/saat ISO metin olarak bağlanır."""
        import datetime as dt

        bound = {k: v for k, v in params.items() if f":{k}" in sql}
        if self.sqlite_like:
            for k, v in bound.items():
                if isinstance(v, dt.datetime):
                    bound[k] = v.isoformat(" ")
                elif isinstance(v, dt.date):
                    bound[k] = v.isoformat()
        return bound

    def columns_of(self, sql: str, params: dict[str, Any]) -> list[str]:
        from sqlalchemy import text

        from hmut.sqlguard import strip_comments

        sql = strip_comments(sql)
        with self.connection() as conn:
            result = conn.execute(text(sql), self._bind(sql, params))
            keys = list(result.keys())
            result.close()
            return keys

    # ------------------------------------------------------------------ yetki
    def write_privileges(self) -> dict[str, Any]:
        """Kullanıcının yazma yetkisi var mı? ``writable``: True / False / None (bilinmiyor)."""
        from sqlalchemy import text

        dialect = self.info.dialect
        if self.sqlite_like:
            return {"writable": False, "evidence": ["SQLite salt okunur (mode=ro) açıldı"]}
        queries = {
            "postgresql": [
                (
                    "superuser",
                    "SELECT CASE WHEN rolsuper THEN 1 ELSE 0 END FROM pg_roles "
                    "WHERE rolname = current_user",
                ),
                (
                    "write_grants",
                    "SELECT count(*) FROM information_schema.table_privileges WHERE grantee = "
                    "current_user AND privilege_type IN ('INSERT','UPDATE','DELETE','TRUNCATE')",
                ),
                (
                    "owned_tables",
                    "SELECT count(*) FROM pg_tables WHERE tableowner = current_user "
                    "AND schemaname NOT IN ('pg_catalog','information_schema')",
                ),
            ],
            "mssql": [
                ("sysadmin", "SELECT ISNULL(IS_SRVROLEMEMBER('sysadmin'),0)"),
                ("db_owner", "SELECT ISNULL(IS_ROLEMEMBER('db_owner'),0)"),
                ("db_datawriter", "SELECT ISNULL(IS_ROLEMEMBER('db_datawriter'),0)"),
                (
                    "database_perms",
                    "SELECT count(*) FROM fn_my_permissions(NULL,'DATABASE') WHERE "
                    "permission_name IN ('INSERT','UPDATE','DELETE','ALTER','CONTROL')",
                ),
            ],
        }
        evidence: list[str] = []
        try:
            with self.connection() as conn:
                if dialect == "mysql":
                    grants = [str(r[0]) for r in conn.execute(text("SHOW GRANTS"))]
                    bad = [g for g in grants if re.search(r"\b(ALL|INSERT|UPDATE|DELETE)\b", g)]
                    return {"writable": bool(bad), "evidence": [f"{len(bad)} yazma yetkisi"]}
                if dialect not in queries:
                    return {"writable": None, "evidence": ["Bu bağlantı türünde kontrol yok"]}
                writable = False
                for name, sql in queries[dialect]:
                    value = conn.execute(text(sql)).scalar() or 0
                    if int(value) > 0:
                        writable = True
                        evidence.append(name)
                return {"writable": writable, "evidence": evidence}
        except Exception as exc:  # noqa: BLE001 - kontrol yapılamadı, bilinmiyor say
            return {"writable": None, "evidence": [f"kontrol yapılamadı: {_short(exc)}"]}

    # ------------------------------------------------------------------ metadata
    def inspect(self, *, like: str | None = None, max_tables: int = 500) -> dict[str, Any]:
        """Şema metadata'sı: tablo, kolon, tip, PK/FK, index, satır tahmini. Satır verisi dönmez."""
        from sqlalchemy import inspect as sa_inspect

        with self.connection() as conn:
            insp = sa_inspect(conn)
            schema = self.info.options.get("schema")
            names = sorted(insp.get_table_names(schema=schema))
            try:
                names += sorted(insp.get_view_names(schema=schema))
            except Exception:  # noqa: BLE001
                pass
            if like:
                pattern = re.compile(like.replace("%", ".*").replace("_", "."), re.IGNORECASE)
                names = [n for n in names if pattern.fullmatch(n)]
            truncated = len(names) > max_tables
            estimates = self._row_estimates(conn)
            tables = []
            for name in names[:max_tables]:
                try:
                    cols = insp.get_columns(name, schema=schema)
                    pk = insp.get_pk_constraint(name, schema=schema) or {}
                    fks = insp.get_foreign_keys(name, schema=schema)
                    idx = insp.get_indexes(name, schema=schema)
                except Exception:  # noqa: BLE001 - yetki yoksa atla
                    continue
                tables.append(
                    {
                        "name": name,
                        "row_estimate": estimates.get(name.lower()),
                        "columns": [
                            {
                                "name": c["name"],
                                "type": str(c["type"]),
                                "nullable": bool(c.get("nullable", True)),
                            }
                            for c in cols
                        ],
                        "primary_key": pk.get("constrained_columns") or [],
                        "foreign_keys": [
                            {
                                "columns": fk.get("constrained_columns"),
                                "references": fk.get("referred_table"),
                                "referred_columns": fk.get("referred_columns"),
                            }
                            for fk in fks
                        ],
                        "indexes": [
                            {"name": i.get("name"), "columns": i.get("column_names")} for i in idx
                        ],
                    }
                )
            return {"dialect": self.info.dialect, "tables": tables, "truncated": truncated}

    def _row_estimates(self, conn) -> dict[str, int]:
        from sqlalchemy import text

        sql = {
            "postgresql": "SELECT relname, reltuples::bigint FROM pg_class WHERE relkind = 'r'",
            "mssql": "SELECT t.name, SUM(p.rows) FROM sys.tables t JOIN sys.partitions p ON "
            "p.object_id = t.object_id AND p.index_id IN (0,1) GROUP BY t.name",
            "mysql": "SELECT TABLE_NAME, TABLE_ROWS FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE()",
        }.get(self.info.dialect)
        if not sql:
            return {}
        try:
            return {str(n).lower(): int(c or 0) for n, c in conn.execute(text(sql))}
        except Exception:  # noqa: BLE001
            return {}


def _short(exc: BaseException) -> str:
    text = str(getattr(exc, "orig", exc) or exc)
    # Bağlantı dizesi/şifre sızmasın
    text = re.sub(r"(PWD|password)=[^;\s]*", r"\1=***", text, flags=re.IGNORECASE)
    return text.splitlines()[0][:240] if text else type(exc).__name__


def _connect_hint(info: ConnectionInfo, exc: BaseException) -> str:
    message = _short(exc).lower()
    if info.dialect in ("mssql", "odbc") and sys.platform.startswith("win"):
        if "architecture mismatch" in message or "data source name not found" in message:
            return (
                f"ODBC sürücüsü/DSN bu bağlayıcının mimarisiyle ({process_bits()}-bit) eşleşmiyor "
                "olabilir. 32-bit DSN kullanıyorsanız 32-bit hmut sürümünü kurun."
            )
    if "login failed" in message or "authentication" in message or "password" in message:
        return "Kullanıcı adı/şifreyi kontrol edin: hmut db configure"
    return "Sunucu adresi, port ve güvenlik duvarını kontrol edin; sonra: hmut db test"


def build_source(
    connection: dict[str, Any] | None,
    *,
    timeout: int,
    fetch_size: int,
    config: SourceConfig | None = None,
) -> Source:
    if not connection:
        raise config_error(
            "HMUT-CFG-004",
            "ERP veritabanı bağlantısı yapılandırılmamış.",
            "Bağlantıyı siz kurun (şifre AI agent'a verilmemeli): hmut db configure",
        )
    info = ConnectionInfo.from_dict(connection)
    if config is not None and config.dialect in ("files", "rest"):
        if info.dialect != config.dialect:
            raise config_error(
                "HMUT-CFG-004",
                f"connector.yaml '{config.dialect}' istiyor, kayıtlı bağlantı '{info.dialect}'.",
                f"hmut db configure --dialect {config.dialect}",
            )
        from hmut.tablesource import FileSource, RestSource

        kind = FileSource if config.dialect == "files" else RestSource
        return kind(info, config, timeout_seconds=timeout, fetch_size=fetch_size)
    return Source(info, timeout_seconds=timeout, fetch_size=fetch_size)
