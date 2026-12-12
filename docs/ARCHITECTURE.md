# Mimari

```
Müşteri ağı                                            HızlıMutabakat (SaaS)
┌──────────────────────────────┐   giden HTTPS (443)   ┌───────────────────────────────┐
│ ERP DB (salt okunur kullanıcı)│                       │ Kontrol düzlemi (connector)    │
│        ▲ SELECT (ro oturum)  │                       │  /public/connector/pair        │
│ hmut ──┴─ sync motoru ───────┼──────────────────────▶│  /heartbeat /approval-request  │
│   │     heartbeat + komut ◀──┼───────────────────────│  /reconcile-totals /disconnect │
│   └ state.sqlite (cursor,    │                       │ Veri sözleşmeleri (mevcut)     │
│     hash, sayaç; veri yok)   │                       │  /cari-transactions            │
│ connector.yaml + queries/    │                       │  /cari-balance-sync            │
└──────────────────────────────┘                       └───────────────────────────────┘
```

Üç katman: **SaaS API** (mevcut veri sözleşmeleri + yeni kontrol düzlemi) · **Connector Core**
(bu repo, her müşteride aynı) · **ERP yapılandırması** (`connector.yaml` + SQL; şablon veya AI agent).

## Kararlar

| Karar | Gerekçe |
|---|---|
| Veri için yeni ingestion API yok; mevcut public veri sözleşmeleri kullanılır | Aynı gerçeğin ikinci yolu çelişen rakam üretir; mevcut uçlar test/yük/izolasyon kanıtlı |
| Bağlayıcı kimliği = şirkete bağlı, `hmc_` önekli `api_keys` satırı | Mevcut public uçlar değişmeden çalışır; scope mod ile en az yetki |
| Üretim onayı yalnızca panelde; onay ayar parmak izine verilir | AI agent kendini onaylayamaz; SQL/eşleştirme sonradan değişirse yazma sunucuda durur |
| Cursor yalnızca sunucu oturumu `completed` olunca ilerler | Yarım/başarısız aktarımda veri kaybı yok |
| ERP satırı diske yazılmaz | Veri azaltma; kesintide aynı cursor'dan yeniden okunur, idempotent parça gönderimi çift kayıt üretmez |
| SaaS'ta şirkete/ERP'ye özel kural yok; özelleştirme yalnızca burada | Tek standart herkes için aynı rakamı üretir; fark sorgu ve eşleştirmede çözülür |
| Silinen kayıt üç yolla bulunur: `hash` okuması, `deletion_check` kimlik listesi, sunucudaki `full` oturum | Toplu azalma (en az 50 kayıt ve %20) uygulanmaz, `--accept-drop` ister; boş okuma hiçbir zaman silme sayılmaz |
| Kabul edilmeyen satır `eksik_satir` olarak bildirilir, hash'i yazılmaz, cursor ilerlemez | Satır kabul edilene kadar her turda yeniden gönderilir; tam yenileme günde bir denenir |
| Bakiye/açık kalem görüntüsü parçalı gönderilir, toplamlar tutunca tek adımda yayınlanır | Yarım görüntü görünmez; tek geçersiz satırda önceki veri kalır |
| Bağımsız bakiye kontrolü (ERP'nin kendi bakiyesi) onayda ve günde bir | Aktarım sorgusunu kendisiyle karşılaştırmak sorgu hatasını göstermez |
| Heartbeat ayrı iş parçacığında | Uzun okumada bağlayıcı çevrimdışı görünmez; duraklat en geç bir sonraki parçada etkili olur |
| Parmak izi kaynak kimliğini (sunucu, veritabanı) kapsar, şifreyi kapsamaz | Başka firmanın veritabanına bağlanmak yeniden onay ister; şifre değişimi istemez |
| Sabit komut listesi | Bulut hesabı ele geçirilse bile müşteri makinesinde SQL/shell çalıştırılamaz |
| Varsayılan 15 dk hareket, 60 dk kart, 60 sn heartbeat (+jitter); 1 dk yok | Mutabakat dönemsel; ERP ve sunucu türetme yükü |

## Genişleme noktaları

- **Yeni kaynak türü**: `Source` arayüzünü uygular (`tablesource.py` örneği: dosya ve HTTP API
  içeriği bellekte salt okunur tabloya yüklenir, sorgular aynı kalır). Serbest Python adapter yok.
- **MCP (gelecek)**: CLI `--json` sözleşmesi ve hata kodları sabit; MCP sunucusu aynı komutları sarar.
- **Write-back (gelecek)**: ayrı scope (`erp:write`), ayrı DB kullanıcısı, işlem bazında panelde
  çift onay, yerel izin bayrağı. Bugünkü kod yazma yolu içermez.
