"""Sabit hata kodları ve exit code'lar.

Kodlar AI agent'ların ve betiklerin ayrıştırabileceği kararlı bir sözleşmedir; anlamı değişmez,
yalnızca yeni kod eklenir. Her hata: ne oldu + ne yapmalı (hint) + kod.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Exit code'lar (docs/CONNECTOR_API.md ile aynı)
EXIT_OK = 0
EXIT_VALIDATION = 1  # sorgu/eşleştirme/veri doğrulaması başarısız
EXIT_CONFIG = 2  # connector.yaml / kurulum / bağlantı yapılandırması eksik veya hatalı
EXIT_DATABASE = 3  # ERP veritabanına bağlanılamadı / sorgu çalışmadı
EXIT_SECURITY = 4  # salt okunurluk, yetki, kimlik
EXIT_SERVER = 5  # sunucu isteği reddetti (onay yok, mod uyuşmazlığı ...)
EXIT_NETWORK = 6  # sunucuya ulaşılamadı
EXIT_LOCKED = 7  # aynı entity için başka bir senkron çalışıyor
EXIT_RECONCILE = 8  # kaynak-hedef farkı tolerans dışında
EXIT_INTERNAL = 10


@dataclass
class HmutError(Exception):
    code: str
    message: str
    exit_code: int = EXIT_INTERNAL
    hint: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}"

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hint:
            out["hint"] = self.hint
        if self.details:
            out["details"] = self.details
        return out


def config_error(code: str, message: str, hint: str | None = None, **details: Any) -> HmutError:
    return HmutError(code, message, EXIT_CONFIG, hint, details)


def validation_error(code: str, message: str, hint: str | None = None, **details: Any) -> HmutError:
    return HmutError(code, message, EXIT_VALIDATION, hint, details)


def security_error(code: str, message: str, hint: str | None = None, **details: Any) -> HmutError:
    return HmutError(code, message, EXIT_SECURITY, hint, details)


def database_error(code: str, message: str, hint: str | None = None, **details: Any) -> HmutError:
    return HmutError(code, message, EXIT_DATABASE, hint, details)


# Kod kataloğu (dokümantasyon ve `hmut doctor --codes` için)
CATALOG: dict[str, str] = {
    "HMUT-CFG-001": "connector.yaml bulunamadı",
    "HMUT-CFG-002": "connector.yaml geçersiz",
    "HMUT-CFG-003": "Sorgu dosyası bulunamadı",
    "HMUT-CFG-004": "Veritabanı bağlantısı yapılandırılmamış",
    "HMUT-CFG-005": "Bu entity bu sürümde desteklenmiyor",
    "HMUT-CFG-006": "Entegrasyon modu seçilmemiş",
    "HMUT-CFG-007": "Menü yalnızca etkileşimli terminalde açılır",
    "HMUT-DB-001": "Veritabanına bağlanılamadı",
    "HMUT-DB-002": "Veritabanı kullanıcısının yazma yetkisi var",
    "HMUT-DB-003": "Veritabanı sürücüsü kurulu değil",
    "HMUT-DB-004": "Sorgu zaman aşımına uğradı",
    "HMUT-DB-005": "Sorgu çalıştırılamadı",
    "HMUT-DB-006": "32/64-bit ODBC uyumsuzluğu",
    "HMUT-SQL-001": "SQL ayrıştırılamadı",
    "HMUT-SQL-002": "SQL salt okunur değil",
    "HMUT-SQL-003": "Birden fazla SQL ifadesi",
    "HMUT-SQL-004": "Strateji için gereken parametre sorguda yok",
    "HMUT-SQL-005": "İzin verilmeyen fonksiyon/ifade",
    "HMUT-MAP-001": "Zorunlu alan eşleştirilmemiş",
    "HMUT-MAP-002": "Eşleştirilen kolon sorgu sonucunda yok",
    "HMUT-MAP-003": "Değer dönüştürülemedi",
    "HMUT-MAP-004": "Kayan noktalı (float) tutar kolonu",
    "HMUT-VAL-001": "Satırlar sözleşmeye uymuyor",
    "HMUT-VAL-002": "Aynı dış kimlik birden fazla kayıtta",
    "HMUT-STR-001": "Incremental strateji güvenli değil",
    "HMUT-AUTH-001": "Bağlayıcı eşleştirilmemiş",
    "HMUT-AUTH-002": "Kimlik geçersiz veya iptal edilmiş",
    "HMUT-API-001": "Sunucu isteği reddetti",
    "HMUT-API-002": "Bağlayıcı henüz onaylanmadı",
    "HMUT-API-003": "Hız sınırı",
    "HMUT-API-004": "Ayar onaydan sonra değişti",
    "HMUT-API-005": "Entegrasyon modu uyuşmazlığı",
    "HMUT-API-006": "Bağlayıcı sürümü eski; güncelleme gerekli",
    "HMUT-NET-001": "Sunucuya ulaşılamadı",
    "HMUT-SYNC-001": "Aynı entity için senkron zaten çalışıyor",
    "HMUT-SYNC-002": "Senkron yarıda kaldı",
    "HMUT-SYNC-003": "Aktarım durduruldu (duraklatıldı, onay kalktı veya ayar değişti)",
    "HMUT-SYNC-004": "Görüntü yayınlanmadı; önceki veri geçerli",
    "HMUT-REC-001": "Kaynak ve hedef toplamları tutmuyor",
    "HMUT-REC-002": "ERP'nin kendi bakiyesiyle bağımsız kontrol yapılmamış",
    "HMUT-REC-003": "ERP bakiye raporu okunamadı",
    "HMUT-SRC-001": "Dosya/API kaynağı okunamadı",
    "HMUT-SRC-002": "Dosya/API kaynağı sınırı aştı",
    "HMUT-UPD-001": "Güncelleme imza anahtarı tanımlı değil",
    "HMUT-UPD-002": "Güncelleme imzası/özeti doğrulanamadı",
    "HMUT-UPD-003": "Bu kurulum türünde/platformda otomatik güncelleme yok",
    "HMUT-UPD-004": "Yeni sürüm doğrulanamadı, geri dönüldü",
}
