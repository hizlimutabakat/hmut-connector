# Connector API

## Kontrol düzlemi (SaaS)

| Uç | Kimlik | Amaç |
|---|---|---|
| `POST /api/v1/public/connector/pair` | yok (IP rate limit) | `{code, connector_version, os_info, source_dialect}` → bağlayıcı kimliği (bir kez), şirket, mod, takvim |
| `POST /api/v1/public/connector/heartbeat` | `X-API-Key` + `connector:agent` | Sürüm, parmak izi, entity sayaçları, kuyruk, komut sonuçları → durum, takvim, komutlar, kimlik yenileme, `write_allowed` |
| `POST /api/v1/public/connector/approval-request` | aynı | Doğrulama/dry-run özeti (toplamlar; bakiye kontrolünde en büyük 20 farkın cari kodu, ünvanı ve bakiyeleri) → `awaiting_approval` |
| `GET /api/v1/public/connector/reconcile-totals` | aynı | Aktif hareketlerin (cari, tür, para birimi) toplamları |
| `PUT /api/v1/public/balance-checks` | `X-API-Key` + `cari:write` | ERP bakiyesiyle tutmayan hesapların tam listesi (cari kodu, tür, para birimi, iki bakiye; en çok 5000); öncekinin yerine geçer, boş liste = hepsi tutuyor |
| (heartbeat yanıtı) `features` | | `gzip`, `contract_v1_1`, `runtime_v2`, `snapshots`, `full_resync`, `balance_differences`; bağlayıcı yalnızca bildirilen yetenekleri kullanır, eski sunucuyla eski yoldan çalışır |
| (heartbeat yanıtı) `server_has_data` | | Sunucuda veri yoksa (temizlenmiş) bağlayıcı kendiliğinden baştan gönderir |
| `POST /api/v1/public/connector/disconnect` | aynı | Kimliği iptal |

Sunucu kapısı: onaysız (`test`/`awaiting_approval`) bağlayıcı yalnızca `dry_run` hareket oturumu
açabilir; gerçek yazma `production` + parmak izi eşleşmesi ister. Hata kodları:
`CONNECTOR_NOT_APPROVED`, `CONNECTOR_CONFIG_CHANGED`, `CONNECTOR_PAUSED`, `CONNECTOR_REVOKED` (409).

Panel uçları (`/api/v1/integrations/connectors`): liste, oluştur (+kod), detay, talimatlar,
yeni kod, onay, duraklat/devam, şimdi senkronla, takvim, kimlik yenile, iptal.

## Veri (mevcut sözleşmeler)

Hareket: `POST /cari-transactions/sessions` (Idempotency-Key) → `PUT …/chunks/{seq}` (içerik
hash'iyle idempotent) → `POST …/finalize` (toplam parça/satır/borç/alacak) → `GET …` durum.
Oturum açılışı `kapsam_bitis`, `okuma_zamani`, `gecmis_baslangic`, `devir_dahil` taşır; finalize
`eksik_satir` bildirir. Her veri isteği `X-Connector-Fingerprint` başlığıyla gider.
Bakiye/açık kalem: `POST /snapshots` → `PUT …/parts/{seq}` (en çok 2000) → `POST …/finalize`.
Alan özeti: `src/hmut/templates/contract/connector-contract.json` (sunucuyla karşılaştırılır).
Kartlar: `POST /cari-balance-sync` (bakiyesiz, 200'lük, Idempotency-Key).

## CLI exit code'ları

0 başarılı · 1 doğrulama · 2 yapılandırma · 3 veritabanı · 4 güvenlik/kimlik · 5 sunucu reddi ·
6 ağ · 7 kilit (eşzamanlı senkron) · 8 reconcile farkı · 10 beklenmeyen. Kod kataloğu:
`hmut doctor --codes --json`.
