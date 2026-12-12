"""HızlıMutabakat public sözleşmelerinin yerel kopyası (sürümlü).

Sunucudaki doğrulamanın aynası: satırlar göndermeden önce burada doğrulanır, böylece hatalar
müşteri makinesinde ve ham veri ağa çıkmadan yakalanır. Sunucu yine kendi doğrulamasını yapar
(tek doğru kaynak sunucudur).

- ``transactions/v1``  → POST /api/v1/public/cari-transactions/sessions/...
- ``cari_cards/v1``    → POST /api/v1/public/cari-balance-sync (yalnızca kart, bakiyesiz)

Tutarlar Decimal'dir; float kabul edilmez (B3).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_ZERO = Decimal(0)


#: Standart belge türleri. ERP kodu connector.yaml'da bu listeye eşlenir.
DOCUMENT_TYPES = (
    "FATURA",
    "IADE",
    "TAHSILAT",
    "ODEME",
    "DEKONT",
    "CEK_SENET",
    "VIRMAN",
    "KUR_FARKI",
    "DEVIR",
    "DIGER",
)


class TransactionRowV1(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    erp_kayit_id: str = Field(min_length=1, max_length=255)
    islem: Literal["kaydet", "iptal"] = "kaydet"
    cari_kod: str | None = Field(default=None, max_length=100)
    vkn: str | None = Field(default=None, max_length=50)
    cari_unvan: str | None = Field(default=None, max_length=500)
    belge_no: str | None = Field(default=None, max_length=100)
    belge_turu: str | None = Field(default=None, max_length=100)
    belge_tarihi: date | None = None
    kayit_tarihi: date | None = None
    vade_tarihi: date | None = None
    aciklama: str | None = Field(default=None, max_length=2000)
    borc: Decimal = Field(default=_ZERO, ge=0, max_digits=18, decimal_places=2)
    alacak: Decimal = Field(default=_ZERO, ge=0, max_digits=18, decimal_places=2)
    #: Yerel para birimi; varsayılanı yoktur, her hareket açıkça taşır.
    para_birimi: str | None = Field(default=None, min_length=3, max_length=10)
    doviz_borc: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=2)
    doviz_alacak: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=2)
    doviz_cinsi: str | None = Field(default=None, max_length=10)
    kur: Decimal | None = Field(default=None, gt=0, max_digits=18, decimal_places=6)
    muhasebe_hesabi: str | None = Field(default=None, max_length=100)
    kapanan_belge_no: str | None = Field(default=None, max_length=100)

    @field_validator("para_birimi", "doviz_cinsi")
    @classmethod
    def _upper(cls, value: str | None) -> str | None:
        return value.strip().upper() or None if value else value

    @model_validator(mode="after")
    def _rules(self) -> TransactionRowV1:
        if self.islem == "iptal":
            return self
        if not (self.cari_kod or self.vkn):
            raise ValueError("cari_kod veya vkn alanlarından biri zorunludur.")
        if not (self.kayit_tarihi or self.belge_tarihi):
            raise ValueError("kayit_tarihi veya belge_tarihi alanlarından biri zorunludur.")
        if not self.para_birimi:
            raise ValueError("para_birimi (yerel para birimi) zorunludur.")
        if self.borc > 0 and self.alacak > 0:
            raise ValueError("Aynı satırda hem borç hem alacak dolu olamaz.")
        if (self.doviz_borc is not None or self.doviz_alacak is not None) and not self.doviz_cinsi:
            raise ValueError("Döviz tutarı varsa doviz_cinsi zorunludur.")
        return self


class CariCardV1(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    cari_kod: str | None = Field(default=None, max_length=100)
    vkn: str | None = Field(default=None, max_length=50)
    cari_unvan: str | None = Field(default=None, max_length=500)
    email: str | None = Field(default=None, max_length=255)
    phone: str | None = Field(default=None, max_length=50)
    muhasebe_hesabi: str | None = Field(default=None, max_length=100)
    ulke: str | None = Field(default=None, max_length=100)
    cari_tipi: Literal["musteri", "tedarikci", "her_ikisi"] | None = None

    @model_validator(mode="after")
    def _rules(self) -> CariCardV1:
        if not (self.cari_kod or self.vkn):
            raise ValueError("cari_kod veya vkn alanlarından biri zorunludur.")
        return self


class PeriodBalanceRowV1(BaseModel):
    """Dönem sonu net bakiye satırı (cari × para birimi [× muhasebe hesabı]). İşaret: borç − alacak."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    cari_kod: str | None = Field(default=None, max_length=100)
    vkn: str | None = Field(default=None, max_length=50)
    cari_unvan: str | None = Field(default=None, max_length=500)
    email: str | None = Field(default=None, max_length=255)
    cari_tipi: Literal["musteri", "tedarikci", "her_ikisi"] | None = None
    tutar: Decimal = Field(max_digits=18, decimal_places=2)
    para_birimi: str = Field(min_length=3, max_length=10)
    muhasebe_hesabi: str | None = Field(default=None, max_length=100)

    @field_validator("para_birimi")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.strip().upper()

    @model_validator(mode="after")
    def _rules(self) -> PeriodBalanceRowV1:
        if not (self.cari_kod or self.vkn):
            raise ValueError("cari_kod veya vkn alanlarından biri zorunludur.")
        return self


class OpenItemRowV1(BaseModel):
    """Açık alacak/borç kalemi (open-items sözleşmesi)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    yon: Literal["alacak", "borc"]
    cari_kod: str | None = Field(default=None, max_length=100)
    vkn: str | None = Field(default=None, max_length=50)
    cari_unvan: str | None = Field(default=None, max_length=255)
    email: str | None = Field(default=None, max_length=255)
    belge_no: str = Field(min_length=1, max_length=100)
    #: Belge numarasından bağımsız kararlı kalem/taksit kimliği
    kalem_id: str | None = Field(default=None, max_length=120)
    belge_tarihi: date | None = None
    vade_tarihi: date | None = None
    tutar: Decimal = Field(gt=0, max_digits=18, decimal_places=2)
    para_birimi: str = Field(min_length=3, max_length=10)
    aciklama: str | None = Field(default=None, max_length=2000)
    muhasebe_hesabi: str | None = Field(default=None, max_length=100)

    @field_validator("para_birimi")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.strip().upper()

    @model_validator(mode="after")
    def _rules(self) -> OpenItemRowV1:
        if not (self.cari_kod or self.vkn):
            raise ValueError("cari_kod veya vkn alanlarından biri zorunludur.")
        if self.yon == "alacak" and self.vade_tarihi is None:
            raise ValueError("Alacak kaleminde vade_tarihi zorunludur.")
        if self.yon == "alacak" and not self.cari_kod:
            raise ValueError("Alacak kaleminde cari_kod zorunludur.")
        return self


class EntityContract(BaseModel):
    name: str
    version: str
    model: Any
    record_id_field: str
    #: Eşleştirmede bulunması zorunlu hedef alanlar (en az biri gereken gruplar ayrı)
    required: tuple[str, ...]
    one_of: tuple[tuple[str, ...], ...] = ()
    amount_fields: tuple[str, ...] = ()
    date_fields: tuple[str, ...] = ()
    max_per_request: int
    supported: bool = True


CONTRACTS: dict[str, EntityContract] = {
    "transactions": EntityContract(
        name="transactions",
        version="transactions/v1",
        model=TransactionRowV1,
        record_id_field="erp_kayit_id",
        required=("erp_kayit_id", "para_birimi"),
        one_of=(("cari_kod", "vkn"), ("belge_tarihi", "kayit_tarihi"), ("borc", "signed_amount")),
        amount_fields=("borc", "alacak", "doviz_borc", "doviz_alacak", "kur"),
        date_fields=("belge_tarihi", "kayit_tarihi", "vade_tarihi"),
        max_per_request=5000,
    ),
    "cari_cards": EntityContract(
        name="cari_cards",
        version="cari_cards/v1",
        model=CariCardV1,
        record_id_field="cari_kod",
        required=(),
        one_of=(("cari_kod", "vkn"),),
        max_per_request=200,
    ),
    "period_balances": EntityContract(
        name="period_balances",
        version="period_balances/v1",
        model=PeriodBalanceRowV1,
        record_id_field="cari_kod",
        required=("tutar", "para_birimi"),
        one_of=(("cari_kod", "vkn"),),
        amount_fields=("tutar",),
        max_per_request=200,
    ),
    "open_items": EntityContract(
        name="open_items",
        version="open_items/v1",
        model=OpenItemRowV1,
        record_id_field="belge_no",
        required=("yon", "belge_no", "tutar", "para_birimi"),
        one_of=(("cari_kod", "vkn"),),
        amount_fields=("tutar",),
        date_fields=("belge_tarihi", "vade_tarihi"),
        max_per_request=50_000,
    ),
}


def target_fields(entity: str) -> list[str]:
    contract = CONTRACTS[entity]
    if contract.model is None:
        return []
    return list(contract.model.model_fields)


def json_schema(entity: str) -> dict[str, Any]:
    contract = CONTRACTS[entity]
    if contract.model is None:
        return {"title": contract.version, "description": "Bu sürümde desteklenmiyor."}
    schema = contract.model.model_json_schema()
    schema["$id"] = f"https://hizlimutabakat.com/connector/schemas/{contract.version}.json"
    schema["title"] = contract.version
    return schema
