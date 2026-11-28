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
| Silme tespiti yalnızca sunucudaki `full` oturumla | Kontrol toplamı ve toplu düşüş koruması tek yerde; boş tam yenileme hiç gönderilmez |
| Sabit komut listesi | Bulut hesabı ele geçirilse bile müşteri makinesinde SQL/shell çalıştırılamaz |
| Varsayılan 15 dk hareket, 60 dk kart, 60 sn heartbeat (+jitter); 1 dk yok | Mutabakat dönemsel; ERP ve sunucu türetme yükü |

## Genişleme noktaları

- **Bakiye + Açık Kalem modu**: `contracts.py`'ye `period_balances/v1`, `open_items/v1` model +
  `sync.py`'de gönderici (sunucu uçları hazır).
- **Adapter (Faz 4)**: `Source` arayüzü (`stream`, `inspect`, `write_privileges`) REST/SDK
  kaynakları için aynen uygulanır; serbest Python adapter varsayılan kapalı, hash'i onaya dahil.
- **MCP (gelecek)**: CLI `--json` sözleşmesi ve hata kodları sabit; MCP sunucusu aynı komutları sarar.
- **Write-back (gelecek)**: ayrı scope (`erp:write`), ayrı DB kullanıcısı, işlem bazında panelde
  çift onay, yerel izin bayrağı. Bugünkü kod yazma yolu içermez.
