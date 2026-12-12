"""connector.yaml modeli, yükleme ve ayar parmak izi.

connector.yaml yalnızca ERP'ye özgü *yapılandırmayı* tutar: sorgu dosyaları, strateji, eşleştirme.
Kimlik/şifre burada YOKTUR; ``source.connection`` güvenli depodaki bağlantının takma adıdır.

Parmak izi (``fingerprint``): eşleştirme + strateji + sorgu dosyalarının içeriği + verinin geldiği
kaynağın kimliği (sunucu, veritabanı, firma/dönem) üzerinden SHA-256. Şifre ve kullanıcı adı dahil
değildir. Panel onayı bu parmak izine verilir; değişirse sunucu üretim yazmasını durdurur.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from hmut.contracts import CONTRACTS
from hmut.errors import config_error

CONFIG_FILE = "connector.yaml"
Dialect = Literal["mssql", "postgresql", "mysql", "sqlite", "oracle", "odbc", "files", "rest"]
#: SQL'e ``{{AD}}`` ile yerleşen firma/dönem değerleri; tablo adının parçası olabildiği için yalnızca
#: harf, rakam ve alt çizgi kabul edilir.
_VAR_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,31}$")
_VAR_VALUE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
_IDENT = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"
Strategy = Literal["timestamp", "id", "hash", "full"]


class PeriodConfig(BaseModel):
    """Firma/mali yıl değerleri. Yeni dönem önceden yazılıp onaylanır, ``valid_from`` günü başlar."""

    model_config = ConfigDict(extra="forbid")

    valid_from: date
    vars: dict[str, str] = Field(min_length=1)

    @field_validator("vars")
    @classmethod
    def _safe(cls, value: dict[str, str]) -> dict[str, str]:
        for name, content in value.items():
            if not _VAR_NAME.match(name):
                raise ValueError(f"Değişken adı büyük harf, rakam ve _ olmalı: {name[:40]}")
            if not _VAR_VALUE.match(content):
                raise ValueError(f"{name} değeri yalnızca harf, rakam ve _ içerebilir.")
        return value


class FileTable(BaseModel):
    """Klasördeki dosya(lar) → SQL'de kullanılacak tablo."""

    model_config = ConfigDict(extra="forbid")

    table: str = Field(pattern=_IDENT)
    #: Bağlantıdaki klasöre göre yol; ``*`` kullanılabilir (hareket_*.csv)
    path: str = Field(min_length=1, max_length=255)
    format: Literal["csv", "json"] = "csv"
    delimiter: str = Field(default=";", min_length=1, max_length=1)
    encoding: str = Field(default="utf-8-sig", max_length=32)
    #: JSON'da satır listesinin yolu (data.items)
    items: str | None = None
    #: JSON'da kolon → alan yolu (customer.code); boşsa üst düzey alanlar
    columns: dict[str, str] = Field(default_factory=dict)
    #: Tutar kolonları ve ondalık ayırıcı: 1.234,56 → 1234.56
    numbers: list[str] = Field(default_factory=list)
    decimal: Literal["comma", "dot"] = "dot"
    #: Tarih kolonları → biçim (%d.%m.%Y); SQL'de YYYY-MM-DD olarak görünür
    dates: dict[str, str] = Field(default_factory=dict)


class PaginationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["none", "page", "offset", "cursor"] = "none"
    param: str = "page"
    start: int = 1
    size_param: str | None = None
    size: int = Field(default=500, ge=1, le=10_000)
    #: cursor: yanıttaki sonraki değer yolu (meta.next_cursor)
    next: str | None = None

    @model_validator(mode="after")
    def _cursor(self) -> PaginationConfig:
        if self.type == "cursor" and not self.next:
            raise ValueError("cursor sayfalamada next (yanıttaki alan yolu) gerekir.")
        return self


class RestTable(BaseModel):
    """ERP'nin HTTP API'sindeki liste → SQL'de kullanılacak tablo (yalnızca GET)."""

    model_config = ConfigDict(extra="forbid")

    table: str = Field(pattern=_IDENT)
    path: str = Field(pattern=r"^/[^/\\].*$|^/$", max_length=500)
    #: Sabit sorgu parametreleri; {range_start}, {today} kullanılabilir
    params: dict[str, str] = Field(default_factory=dict)
    items: str | None = None
    columns: dict[str, str] = Field(min_length=1)
    dates: dict[str, str] = Field(default_factory=dict)
    pagination: PaginationConfig = Field(default_factory=PaginationConfig)


class SourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dialect: Dialect
    connection: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    query_timeout_seconds: int = Field(default=120, ge=5, le=3600)
    fetch_size: int = Field(default=2000, ge=100, le=50_000)
    periods: list[PeriodConfig] = Field(default_factory=list, max_length=50)
    files: list[FileTable] = Field(default_factory=list, max_length=50)
    rest: list[RestTable] = Field(default_factory=list, max_length=50)
    #: files: son değişikliği bundan yeni dosya hâlâ yazılıyor sayılır ve okunmaz
    file_settle_seconds: int = Field(default=60, ge=0, le=3600)
    #: files/rest: belleğe alınacak en fazla veri
    max_megabytes: int = Field(default=200, ge=1, le=2000)

    @model_validator(mode="after")
    def _kinds(self) -> SourceConfig:
        for kind in ("files", "rest"):
            tables = getattr(self, kind)
            if tables and self.dialect != kind:
                raise ValueError(f"source.{kind} yalnızca dialect: {kind} ile kullanılır.")
            if self.dialect == kind and not tables:
                raise ValueError(f"dialect: {kind} için source.{kind} listesi gerekir.")
            names = [t.table.lower() for t in tables]
            if len(names) != len(set(names)):
                raise ValueError(f"source.{kind} içinde aynı tablo adı iki kez var.")
        self.periods = sorted(self.periods, key=lambda p: p.valid_from)
        starts = [p.valid_from for p in self.periods]
        if len(starts) != len(set(starts)):
            raise ValueError("source.periods içinde aynı valid_from iki kez var.")
        if len({frozenset(p.vars) for p in self.periods}) > 1:
            raise ValueError("source.periods: her dönemde aynı değişkenler tanımlı olmalı.")
        return self


class CursorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timestamp_column: str | None = None
    id_column: str | None = None
    id_type: Literal["int", "str"] = "int"
    #: Saat sapması/aynı saniyede yazılan kayıtlar için geriye örtüşme (hash ile tekrarı elenir)
    lookback_seconds: int = Field(default=300, ge=0, le=86_400)


class FullRefreshConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    every_days: int = Field(default=7, ge=1, le=90)
    range_start: date
    #: Tam yenilemede kullanılacak ayrı sorgu (yoksa ana sorgu en baştan çalıştırılır)
    query_file: str | None = None
    #: Satırın tarihi bu alandan okunur (aralık dışı satırlar gönderilmez)
    date_field: Literal["belge_tarihi", "kayit_tarihi"] = "belge_tarihi"


class DeletionCheckConfig(BaseModel):
    """timestamp/id stratejisinde ERP'den silinen kaydı bulan hafif kontrol.

    Sorgu, ERP'de bugün var olan TÜM kayıtların yalnızca ``erp_kayit_id`` için gereken kolonlarını
    döner. Daha önce gönderilip listede olmayan kayıt iptal olarak bildirilir.
    """

    model_config = ConfigDict(extra="forbid")

    query_file: str
    every_hours: int = Field(default=24, ge=1, le=168)


class HistoryConfig(BaseModel):
    """Gönderilen hareket geçmişinin beyanı."""

    model_config = ConfigDict(extra="forbid")

    start: date
    #: true: start öncesi bakiye DEVIR satırıyla gönderiliyor (veya öncesi yok).
    #: false: öncesi eksik; HızlıMutabakat bu geçmişten bakiye üretmez.
    opening_included: bool


class RollingWindowConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    days: int = Field(ge=1, le=400)
    query_file: str


MappingSpec = str | dict[str, Any]


class EntityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    query_file: str
    strategy: Strategy
    #: id stratejisi yalnızca kayıtları sonradan değişmeyen tablolar için (açıkça beyan edilir)
    records_immutable: bool = False
    cursor: CursorConfig = Field(default_factory=CursorConfig)
    rolling_window: RollingWindowConfig | None = None
    full_refresh: FullRefreshConfig | None = None
    batch_size: int = Field(default=2000, ge=50, le=5000)
    mapping: dict[str, MappingSpec]
    #: period_balances: bugünkü aya ek olarak kaç önceki ayın bakiyesi gönderilir
    periods_back: int = Field(default=1, ge=0, le=24)
    #: open_items: tam listesi gönderilen yönler (kapsam)
    directions: list[Literal["alacak", "borc"]] = Field(default_factory=lambda: ["alacak"])
    #: ERP'nin KENDİ bakiyesi (bakiye/mizan tablosu veya görünümü; aktarım sorgusundan ayrı).
    #: Kolonlar: cari_kod, para_birimi, bakiye veya borc+alacak; isteğe bağlı satir, tur.
    balances_check_query: str | None = None
    history: HistoryConfig | None = None
    deletion_check: DeletionCheckConfig | None = None
    #: Dönemli kaynakta hangi dönem tabloları okunur (boşsa transactions: all, diğerleri: current)
    periods: Literal["all", "current"] | None = None
    #: Tam görüntüde (period_balances, open_items) sorgunun boş dönmesi geçerli bir sonuç mu?
    #: true ise boş liste ikinci kez okunarak doğrulanır ve "kayıt yok" olarak bildirilir.
    empty_is_valid: bool = False

    @model_validator(mode="after")
    def _strategy_rules(self) -> EntityConfig:
        if self.strategy == "timestamp" and not (
            self.cursor.timestamp_column and self.cursor.id_column
        ):
            raise ValueError(
                "timestamp stratejisi için cursor.timestamp_column ve cursor.id_column gerekir "
                "(aynı zaman damgalı kayıtlar kaçmasın diye bileşik cursor)."
            )
        if self.strategy == "id":
            if not self.cursor.id_column:
                raise ValueError("id stratejisi için cursor.id_column gerekir.")
            if not self.records_immutable:
                raise ValueError(
                    "id stratejisi yalnızca kayıtları sonradan değişmeyen tablolar için güvenlidir. "
                    "Kayıtlar değişebiliyorsa timestamp veya hash kullanın; değişmiyorsa "
                    "records_immutable: true yazın."
                )
        if self.deletion_check and self.strategy not in ("timestamp", "id"):
            raise ValueError(
                "deletion_check yalnızca timestamp/id stratejisinde gerekir; hash ve full her "
                "turda silinenleri kendisi bulur."
            )
        return self


class ConnectorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    erp_type: str | None = Field(default=None, max_length=50)
    source: SourceConfig
    entities: dict[str, EntityConfig]

    @model_validator(mode="after")
    def _snapshot_entities(self) -> ConnectorConfig:
        for name in ("period_balances", "open_items"):
            entity = self.entities.get(name)
            if entity is not None and entity.strategy != "full":
                raise ValueError(
                    f"{name} her çalışmada tam görüntü gönderir; strategy: full olmalı."
                )
        for name, entity in self.entities.items():
            if entity.strategy == "id" and period_scope(name, entity) == "all":
                if len(self.source.periods) > 1:
                    raise ValueError(
                        f"{name}: birden çok dönem tablosunda id stratejisi güvenli değil (ID her "
                        "dönemde baştan başlar). timestamp veya hash kullanın."
                    )
        return self

    @field_validator("entities")
    @classmethod
    def _known_entities(cls, value: dict[str, EntityConfig]) -> dict[str, EntityConfig]:
        unknown = set(value) - set(CONTRACTS)
        if unknown:
            raise ValueError(
                f"Bilinmeyen entity: {', '.join(sorted(unknown))}. "
                f"Geçerli: {', '.join(sorted(CONTRACTS))}"
            )
        return value


def period_scope(name: str, entity: EntityConfig) -> str:
    return entity.periods or ("all" if name == "transactions" else "current")


def placeholders(sql: str) -> set[str]:
    return set(_PLACEHOLDER.findall(sql))


def render_sql(sql: str, variables: dict[str, str]) -> str:
    """``{{AD}}`` → dönem değeri. Değerler yapılandırmada harf/rakam/_ ile sınırlandırılmıştır."""

    def _value(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in variables:
            raise config_error(
                "HMUT-CFG-002",
                f"Sorguda tanımsız değişken: {{{{{name}}}}}",
                "source.periods altında tanımlayın.",
            )
        return variables[name]

    return _PLACEHOLDER.sub(_value, sql)


class LoadedConfig(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    root: Path
    config: ConnectorConfig
    queries: dict[str, str]  # göreli yol → içerik
    #: Verinin geldiği yer (şifresiz); bağlantı deposundan okunur, parmak izine girer
    source_identity: dict[str, Any] | None = None

    def query(self, rel: str) -> str:
        return self.queries[rel]

    def renderings(self, rel: str, *, as_of: date, scope: str = "all") -> list[str]:
        """Sorgunun okunacak her dönem için hazır hali (dönem tanımı yoksa tek sorgu)."""
        sql = self.queries[rel]
        periods = self.config.source.periods
        if not periods or not placeholders(sql):
            return [render_sql(sql, {})]
        active = [p for p in periods if p.valid_from <= as_of]
        if not active:
            raise config_error(
                "HMUT-CFG-002",
                f"{as_of.isoformat()} için geçerli dönem yok.",
                "source.periods altına valid_from tarihi uygun bir dönem ekleyin.",
            )
        chosen = active if scope == "all" else active[-1:]
        return list(dict.fromkeys(render_sql(sql, p.vars) for p in chosen))

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.config, self.queries, self.source_identity)


def find_root(start: Path | None = None) -> Path:
    here = (start or Path.cwd()).resolve()
    for candidate in (here, *here.parents):
        try:
            if (candidate / CONFIG_FILE).exists():
                return candidate
        except PermissionError:  # servis kullanıcısı başkasının ev klasörünü okuyamaz
            continue
    raise config_error(
        "HMUT-CFG-001",
        f"{CONFIG_FILE} bulunamadı.",
        "Entegrasyon klasöründe çalıştırın veya önce `hmut init` ile oluşturun.",
    )


def _query_files(cfg: ConnectorConfig) -> list[str]:
    files: list[str] = []
    for entity in cfg.entities.values():
        files.append(entity.query_file)
        if entity.full_refresh and entity.full_refresh.query_file:
            files.append(entity.full_refresh.query_file)
        if entity.rolling_window:
            files.append(entity.rolling_window.query_file)
        if entity.balances_check_query:
            files.append(entity.balances_check_query)
        if entity.deletion_check:
            files.append(entity.deletion_check.query_file)
    return sorted(set(files))


def _safe_rel(root: Path, rel: str) -> Path:
    path = (root / rel).resolve()
    if root.resolve() not in path.parents and path != root.resolve():
        raise config_error("HMUT-CFG-002", f"Sorgu dosyası entegrasyon klasörünün dışında: {rel}")
    return path


def load_config(root: Path | None = None) -> LoadedConfig:
    root = root or find_root()
    path = root / CONFIG_FILE
    if not path.exists():
        raise config_error(
            "HMUT-CFG-001",
            f"{CONFIG_FILE} bulunamadı: {root}",
            "Önce `hmut init` ile entegrasyon klasörünü oluşturun.",
        )
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise config_error("HMUT-CFG-002", f"{CONFIG_FILE} okunamadı: {exc}"[:300]) from exc
    try:
        cfg = ConnectorConfig.model_validate(raw)
    except ValidationError as exc:
        problems = [
            {"yer": ".".join(str(p) for p in e["loc"]), "hata": e["msg"]} for e in exc.errors()
        ]
        raise config_error(
            "HMUT-CFG-002",
            f"{CONFIG_FILE} geçersiz: {problems[0]['yer']}: {problems[0]['hata']}",
            "Şema: schemas/connector.schema.json",
            problems=problems,
        ) from exc
    queries: dict[str, str] = {}
    for rel in _query_files(cfg):
        qpath = _safe_rel(root, rel)
        if not qpath.exists():
            raise config_error("HMUT-CFG-003", f"Sorgu dosyası bulunamadı: {rel}")
        queries[rel] = qpath.read_text(encoding="utf-8")
    return LoadedConfig(root=root, config=cfg, queries=queries)


def _normalize_sql(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    return "\n".join(lines).strip()


def source_identity(connection: dict[str, Any] | None) -> dict[str, Any] | None:
    """Verinin hangi sunucu/veritabanından geldiği. Şifre ve kullanıcı adı dahil DEĞİLDİR.

    Oracle'da kullanıcı adı varsayılan şemayı (dolayısıyla okunan veriyi) belirlediği için istisnadır.
    """
    if not connection:
        return None
    options = connection.get("options") or {}
    out = {
        "dialect": connection.get("dialect"),
        "host": (connection.get("host") or "").strip().lower() or None,
        "port": connection.get("port"),
        "database": connection.get("database"),
        "dsn": connection.get("dsn"),
        "schema": options.get("schema"),
    }
    if connection.get("dialect") == "oracle":
        out["schema"] = out["schema"] or connection.get("username")
    return {k: v for k, v in out.items() if v not in (None, "")}


def fingerprint(
    cfg: ConnectorConfig, queries: dict[str, str], identity: dict[str, Any] | None = None
) -> str:
    """Onaya esas parmak izi. Bağlantı takma adı, zaman aşımı ve parça boyutu hariç.

    Varsayılan değerde bırakılan ayar yazılmaz: yeni sürümün eklediği ayar mevcut onayı bozmaz.
    """
    payload = {
        "version": cfg.version,
        "dialect": cfg.source.dialect,
        "source": identity,
        "layout": cfg.source.model_dump(
            mode="json", include={"periods", "files", "rest"}, exclude_defaults=True
        ),
        "entities": {
            name: entity.model_dump(mode="json", exclude_defaults=True, exclude={"batch_size"})
            for name, entity in sorted(cfg.entities.items())
        },
        "queries": {rel: _normalize_sql(sql) for rel, sql in sorted(queries.items())},
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    return f"sha256:{digest}"


def config_json_schema() -> dict[str, Any]:
    schema = ConnectorConfig.model_json_schema()
    schema["title"] = "hmut connector.yaml v1"
    return schema
