"""SQL dışı kaynaklar: ERP'nin dosya dışa aktarımı (CSV/JSON) ve HTTP API'si.

Her iki kaynak da connector.yaml'da tanımlanan tablolara çevrilip **bellek içi** SQLite'a yüklenir;
sonrası aynı SQL + eşleştirme hattıdır. Diske satır yazılmaz. Kolonlar metin olarak tutulur; tutar
ve tarih kolonları yüklenirken standart biçime (1234.56, YYYY-MM-DD) çevrilir.

Güvenlik sınırları: dosyalar yalnızca bağlantıda verilen klasörün içinden okunur. API'ye yalnızca
GET ve HTTPS ile gidilir (yerel ağ için açıkça ``--allow-http``), yönlendirme izlenmez, jeton
güvenli depodadır. Eksik, boş klasörden gelen veya hâlâ yazılan dosya "kayıt yok" sayılmaz; hata verir.
"""

from __future__ import annotations

import base64
import csv
import io
import json
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from hmut.config import FileTable, RestTable, SourceConfig
from hmut.database import ConnectionInfo, Source
from hmut.errors import EXIT_CONFIG, EXIT_DATABASE, HmutError

_MB = 1024 * 1024
_BATCH = 1000


def _source_error(message: str, hint: str | None = None, *, limit: bool = False) -> HmutError:
    return HmutError(
        "HMUT-SRC-002" if limit else "HMUT-SRC-001",
        message,
        EXIT_CONFIG if limit else EXIT_DATABASE,
        hint,
    )


def dig(value: Any, path: str | None) -> Any:
    """``data.items`` gibi noktalı yol; ara alan yoksa None."""
    if not path:
        return value
    for part in path.split("."):
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return None
    return value


def normalize_number(text: str, decimal: str) -> str:
    raw = text.strip().replace(" ", "").replace(" ", "")
    if not raw:
        return ""
    if decimal == "comma":
        raw = raw.replace(".", "").replace(",", ".")
    else:
        raw = raw.replace(",", "")
    if raw.endswith("-"):  # bazı ERP raporlarında eksi işareti sondadır
        raw = "-" + raw[:-1]
    if not re.fullmatch(r"[+-]?\d+(\.\d+)?", raw):
        raise ValueError("sayı değil")
    return raw


def _scalar(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _parse_json(data: bytes | str) -> Any:
    return json.loads(data, parse_float=Decimal)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class TableSource(Source):
    """Tabloları ilk kullanımda belleğe yükleyen kaynak. Bir nesne = tek tutarlı okuma."""

    def __init__(
        self,
        info: ConnectionInfo,
        config: SourceConfig,
        *,
        timeout_seconds: int = 120,
        fetch_size: int = 2000,
    ):
        super().__init__(info, timeout_seconds=timeout_seconds, fetch_size=fetch_size)
        self.config = config
        self.max_bytes = config.max_megabytes * _MB
        self.used_bytes = 0
        self._loaded: set[str] = set()
        self._as_of: datetime | None = None

    @property
    def sqlite_like(self) -> bool:
        return True

    def data_as_of(self) -> datetime | None:
        return self._as_of

    def engine(self):
        if self._engine is None:
            from sqlalchemy import create_engine
            from sqlalchemy.pool import StaticPool

            self._engine = create_engine(
                "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
            )
        return self._engine

    @contextmanager
    def connection(self) -> Iterator[Any]:
        self.check()
        with super().connection() as conn:
            yield conn

    def check(self) -> None:
        """Kaynağa erişilebiliyor mu (veri okumadan)?"""

    def tables(self) -> list[FileTable] | list[RestTable]:
        raise NotImplementedError

    def rows(self, table: Any, params: dict[str, Any]) -> Iterator[tuple[list[str], list[list]]]:
        raise NotImplementedError

    def stream(self, sql: str, params: dict[str, Any] | None = None) -> Iterator[list[dict]]:
        self._load(sql, params or {})
        yield from super().stream(sql, params)

    def columns_of(self, sql: str, params: dict[str, Any]) -> list[str]:
        self._load(sql, params)
        return super().columns_of(sql, params)

    def inspect(self, *, like: str | None = None, max_tables: int = 500) -> dict[str, Any]:
        self._load(" ".join(t.table for t in self.tables()), {})
        out = super().inspect(like=like, max_tables=max_tables)
        return {**out, "dialect": self.info.dialect}

    def _charge(self, size: int) -> None:
        self.used_bytes += size
        if self.used_bytes > self.max_bytes:
            raise _source_error(
                f"Kaynak verisi {self.config.max_megabytes} MB sınırını aştı.",
                "Dışa aktarımı daraltın veya source.max_megabytes değerini artırın (bellek kadar).",
                limit=True,
            )

    def _load(self, sql: str, params: dict[str, Any]) -> None:
        for table in self.tables():
            if table.table in self._loaded:
                continue
            if not re.search(rf"\b{re.escape(table.table)}\b", sql, re.IGNORECASE):
                continue
            self._load_table(table, params)
            self._loaded.add(table.table)

    def _load_table(self, table: Any, params: dict[str, Any]) -> None:
        raw = self.engine().raw_connection()
        try:
            cursor = raw.cursor()
            created: list[str] | None = None
            for columns, rows in self.rows(table, params):
                if created is None:
                    if not columns or len({c.lower() for c in columns}) != len(columns):
                        raise _source_error(f"{table.table}: kolon adları boş veya yinelenmiş.")
                    created = columns
                    names = ", ".join(f"{_quote(c)} TEXT" for c in columns)
                    cursor.execute(f"CREATE TABLE {_quote(table.table)} ({names})")
                elif [c.lower() for c in columns] != [c.lower() for c in created]:
                    raise _source_error(f"{table.table}: dosyaların kolonları farklı.")
                marks = ", ".join("?" * len(created))
                cursor.executemany(f"INSERT INTO {_quote(table.table)} VALUES ({marks})", rows)
            if created is None:
                raise _source_error(f"{table.table}: kaynakta veri bulunamadı.")
            raw.commit()
        finally:
            raw.close()

    def _clean(self, table: Any, columns: list[str], values: list[Any], line: int) -> list[Any]:
        """Tutar ve tarih kolonlarını standart biçime çevirir. Hata mesajı değer içermez."""
        numbers = {c.lower() for c in getattr(table, "numbers", [])}
        dates = {k.lower(): v for k, v in table.dates.items()}
        out: list[Any] = []
        for name, value in zip(columns, values, strict=True):
            text = _scalar(value)
            key = name.lower()
            if text is not None and text.strip():
                try:
                    if key in numbers and isinstance(value, str):
                        text = normalize_number(text, table.decimal)
                    elif key in dates:
                        text = datetime.strptime(text.strip(), dates[key]).date().isoformat()
                except ValueError as exc:
                    raise _source_error(
                        f"{table.table}: {line}. satırda '{name}' okunamadı.",
                        "Kolonun numbers/decimal veya dates tanımını kontrol edin.",
                    ) from exc
            out.append(text)
        return out


class FileSource(TableSource):
    def tables(self) -> list[FileTable]:
        return self.config.files

    def check(self) -> None:
        if not self.info.database or not Path(self.info.database).is_dir():
            raise _source_error("Dışa aktarım klasörü bulunamadı.", "hmut db configure")

    def _files(self, table: FileTable) -> list[Path]:
        self.check()
        root = Path(self.info.database).resolve()
        if Path(table.path).is_absolute() or ".." in Path(table.path).parts:
            raise _source_error(f"{table.table}: yol klasörün dışına çıkamaz.")
        found = sorted(
            p for p in root.glob(table.path) if p.is_file() and root in p.resolve().parents
        )
        if not found:
            raise _source_error(
                f"{table.table}: '{table.path}' ile eşleşen dosya yok.",
                "ERP'nin dışa aktarım görevinin çalıştığını kontrol edin.",
            )
        return found

    def rows(self, table: FileTable, params: dict[str, Any]) -> Iterator[tuple[list[str], list]]:
        for path in self._files(table):
            before = path.stat()
            if time.time() - before.st_mtime < self.config.file_settle_seconds:
                raise _source_error(
                    f"{table.table}: dosya henüz yazılıyor olabilir ({path.name}).",
                    "Sonraki çalışmada yeniden denenecek.",
                )
            self._charge(before.st_size)
            modified = datetime.fromtimestamp(before.st_mtime, UTC)
            # En eski dosya belirler: veri en fazla o ana kadar tamdır
            self._as_of = min(self._as_of, modified) if self._as_of else modified
            data = path.read_bytes()
            after = path.stat()
            if (after.st_mtime_ns, after.st_size) != (before.st_mtime_ns, before.st_size):
                raise _source_error(f"{table.table}: dosya okunurken değişti ({path.name}).")
            yield from self._parse(table, data)

    def _parse(self, table: FileTable, data: bytes) -> Iterator[tuple[list[str], list]]:
        try:
            if table.format == "json":
                yield from self._json(table, _parse_json(data.decode(table.encoding)))
                return
            reader = csv.reader(io.StringIO(data.decode(table.encoding)), delimiter=table.delimiter)
            header = [c.strip() for c in next(reader, [])]
            batch: list[list[Any]] = []
            for line, values in enumerate(reader, start=2):
                if not any(v.strip() for v in values):
                    continue
                if len(values) != len(header):
                    raise _source_error(
                        f"{table.table}: {line}. satırda {len(header)} yerine {len(values)} kolon."
                    )
                batch.append(self._clean(table, header, values, line))
                if len(batch) >= _BATCH:
                    yield header, batch
                    batch = []
            yield header, batch
        except (UnicodeDecodeError, LookupError, json.JSONDecodeError, csv.Error) as exc:
            raise _source_error(
                f"{table.table}: dosya biçimi okunamadı ({type(exc).__name__}).",
                "encoding, delimiter ve format ayarlarını kontrol edin.",
            ) from exc

    def _json(self, table: FileTable, payload: Any) -> Iterator[tuple[list[str], list]]:
        items = dig(payload, table.items)
        if not isinstance(items, list):
            raise _source_error(f"{table.table}: '{table.items or 'kök'}' bir liste değil.")
        columns = table.columns or {k: k for item in items[:1] for k in item}
        if not columns:
            raise _source_error(f"{table.table}: boş listede kolon adları için columns yazın.")
        names = list(columns)
        rows = [
            self._clean(table, names, [dig(item, columns[n]) for n in names], i)
            for i, item in enumerate(items, start=1)
        ]
        yield names, rows


class RestSource(TableSource):
    """Bağlantı: ``host`` = temel adres, ``password`` = jeton, ``options.auth`` = kimlik biçimi."""

    MAX_PAGES = 10_000

    def __init__(self, *args: Any, transport: httpx.BaseTransport | None = None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.transport = transport

    def tables(self) -> list[RestTable]:
        return self.config.rest

    def check(self) -> None:
        base = self.info.host or ""
        if base.startswith("http://") and self.info.options.get("allow_http"):
            return
        if not base.startswith("https://"):
            raise _source_error(
                "ERP API adresi https:// ile başlamalı.",
                "Yalnızca yerel ağda ve bilerek: hmut db configure --allow-http",
            )

    def _client(self) -> httpx.Client:
        self.check()
        options = self.info.options
        headers = {"Accept": "application/json"}
        token = self.info.password or ""
        auth = options.get("auth") or ("bearer" if token else "none")
        if auth == "bearer":
            headers["Authorization"] = f"Bearer {token}"
        elif auth == "header":
            headers[options.get("auth_header") or "X-API-Key"] = token
        elif auth == "basic":
            pair = f"{self.info.username or ''}:{token}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(pair).decode()
        return httpx.Client(
            base_url=(self.info.host or "").rstrip("/"),
            headers=headers,
            timeout=httpx.Timeout(float(self.timeout), connect=15.0),
            follow_redirects=False,
            transport=self.transport,
        )

    def _get(self, client: httpx.Client, table: RestTable, params: dict[str, Any]) -> Any:
        for attempt in range(1, 5):
            try:
                with client.stream("GET", table.path, params=params) as response:
                    status = response.status_code
                    if status == 200:
                        parts = []
                        for part in response.iter_bytes():
                            self._charge(len(part))
                            parts.append(part)
                        return _parse_json(b"".join(parts))
            except json.JSONDecodeError as exc:
                raise _source_error(f"{table.table}: API yanıtı JSON değil.") from exc
            except httpx.TransportError as exc:
                if attempt == 4:
                    raise _source_error(
                        f"{table.table}: ERP API'sine ulaşılamadı ({type(exc).__name__})."
                    ) from exc
                status = 503
            if status not in (429, 500, 502, 503, 504) or attempt == 4:
                raise _source_error(
                    f"{table.table}: ERP API'si HTTP {status} döndü.",
                    "Jetonu ve yetkiyi kontrol edin: hmut db configure" if status < 500 else None,
                )
            time.sleep(0 if self.transport else 2.0 ** (attempt - 1))
        raise AssertionError("ulaşılamaz")  # pragma: no cover

    def rows(self, table: RestTable, params: dict[str, Any]) -> Iterator[tuple[list[str], list]]:
        # Sayfalar okunurken gelen kayıt sonraki tura kalır; kapsam okumanın BAŞINA göredir.
        self._as_of = self._as_of or datetime.now(UTC)
        names = list(table.columns)
        values = {
            "today": datetime.now(UTC).date().isoformat(),
            "range_start": str(params.get("range_start") or ""),
        }
        fixed = {k: _fill(v, values) for k, v in table.params.items()}
        page = table.pagination
        position: Any = page.start if page.type == "page" else 0 if page.type == "offset" else None
        seen: set[str] = set()
        line = 0
        with self._client() as client:
            for _ in range(self.MAX_PAGES):
                query = dict(fixed)
                if page.type != "none":
                    if page.size_param:
                        query[page.size_param] = str(page.size)
                    if position is not None:
                        query[page.param] = str(position)
                payload = self._get(client, table, query)
                items = dig(payload, table.items)
                if not isinstance(items, list):
                    raise _source_error(
                        f"{table.table}: yanıtta '{table.items or 'kök'}' bir liste değil."
                    )
                rows = []
                for item in items:
                    line += 1
                    cells = [dig(item, table.columns[n]) for n in names]
                    rows.append(self._clean(table, names, cells, line))
                yield names, rows
                if page.type == "none" or (page.type != "cursor" and not items):
                    return
                if page.type == "page":
                    position += 1
                elif page.type == "offset":
                    position += len(items)
                else:
                    position = dig(payload, page.next)
                    if position in (None, "", False):
                        return
                    if str(position) in seen:
                        raise _source_error(f"{table.table}: API aynı sayfayı tekrar döndürüyor.")
                    seen.add(str(position))
        raise _source_error(f"{table.table}: sayfa sınırı aşıldı.", limit=True)


def _fill(template: str, values: dict[str, str]) -> str:
    for name, value in values.items():
        template = template.replace("{" + name + "}", value)
    return template
