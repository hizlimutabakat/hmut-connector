"""connector.yaml modeli, yükleme ve ayar parmak izi.

connector.yaml yalnızca ERP'ye özgü *yapılandırmayı* tutar: sorgu dosyaları, strateji, eşleştirme.
Kimlik/şifre burada YOKTUR; ``source.connection`` güvenli depodaki bağlantının takma adıdır.

Parmak izi (``fingerprint``): eşleştirme + strateji + sorgu dosyalarının içeriğinin SHA-256'sı.
Panel onayı bu parmak izine verilir; değişirse sunucu üretim yazmasını durdurur (S5).
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from hmut.contracts import CONTRACTS
from hmut.errors import config_error

CONFIG_FILE = "connector.yaml"
Dialect = Literal["mssql", "postgresql", "mysql", "sqlite", "oracle", "odbc"]
Strategy = Literal["timestamp", "id", "hash", "full"]


class SourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dialect: Dialect
    connection: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    query_timeout_seconds: int = Field(default=120, ge=5, le=3600)
    fetch_size: int = Field(default=2000, ge=100, le=50_000)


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
    #: hmut reconcile için ERP'nin kendi bakiye toplamı (opsiyonel; cari_kod, para_birimi,
    #: borc, alacak kolonları döner)
    balances_check_query: str | None = None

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


class LoadedConfig(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    root: Path
    config: ConnectorConfig
    queries: dict[str, str]  # göreli yol → içerik

    def query(self, rel: str) -> str:
        return self.queries[rel]

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.config, self.queries)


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


def fingerprint(cfg: ConnectorConfig, queries: dict[str, str]) -> str:
    """Onaya esas parmak izi. Bağlantı takma adı ve zaman aşımı hariç (makineye özgü)."""
    payload = {
        "version": cfg.version,
        "dialect": cfg.source.dialect,
        "entities": {
            name: entity.model_dump(mode="json") for name, entity in sorted(cfg.entities.items())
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
