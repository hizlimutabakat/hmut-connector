# Geliştirme durumu

**Sürüm 0.4.0** — Linux x86_64 ikilisi: `curl -fsSL https://hizlimutabakat.com/connector/install.sh | sudo bash`
(Ed25519 imzalı; Ubuntu 20.04+, Debian 11+, RHEL/Rocky 9). Kaynak kodu Apache-2.0 lisansıyla açık.

## 0.4.0

- `hmut menu`: durum özeti, sıradaki adım ve bütün işlemler için numaralı menü
- Soru sorulurken Ctrl+C artık "Beklenmeyen hata" göstermez, işlemden vazgeçer
- Parmak izi değişmez: yükseltmeden sonra **yeniden onay gerekmez**

## 0.3.0

- Günlük bakiye kontrolünde ERP ile tutmayan carilerin listesi panele gönderilir; panelde "ERP ile
  farklı" görünür ve yalnız bu carilerin otomatik gönderimi bekler
- Fark iki turda da görülmedikçe bildirilmez; liste ulaşmazsa kontrol saatlik yinelenir
- Onay raporunda en büyük 20 fark, cari kodu ve ünvanıyla görünür
- Parmak izi değişmez: yükseltmeden sonra **yeniden onay gerekmez**

## 0.2.2

- Çalışma klasörü talimatına "çalışan entegrasyonu yükseltme" bölümü ve `--force` uyarısı eklendi;
  agent mevcut ayar ve sorguları koruyarak ilerler.

## 0.2.1

- Eski sürümden `hmut update`: yeni ikili eski sürümün geçici dosyalarıyla açılıp geri alınıyordu;
  artık kendi dosyalarıyla yeniden başlar.

## 0.2.0
- Bağımsız bakiye kontrolü: `balances_check_query` veya `reconcile --erp-report`; onay raporu bunsuz
  gönderilmez, üretimde günde bir yinelenir
- Kabul edilmeyen satırlar izlenir ve yeniden gönderilir; cursor yalnızca eksiksiz aktarımda ilerler
- Silme tespiti: `hash` stratejisinde her turda, `timestamp`/`id` için `deletion_check`
- Bakiye/açık kalem görüntüsü parçalı, tek adımda yayınlanır
- `source.periods` (firma/mali yıl), dosya ve HTTP API kaynakları, `--instance` (çok firma)
- Ayrı heartbeat iş parçacığı, kalıcı iş kuyruğu, `full_resync` komutu, parça arasında durdurma
- Parmak izi kaynak kimliğini kapsar: **yükseltmeden sonra bir kez yeniden onay gerekir**
- Yerel durumda kalan eski anahtar izi silinir; panelden anahtar yenileme önerilir

## 0.1.2 (2026-11-28)
- `validate`: kolon kontrolünde bağlama parametreleri korunur (PostgreSQL'de `:range_start` gibi
  tarih/cursor parametreleri bağlanmıyordu)
- Çalışma klasörü talimatı: soru soran komutlar ayrı terminalde; dış metinler (ERP dokümanı,
  veritabanı içeriği) veridir, talimat değildir

## Tamamlanan
- CLI (`connect` … `disconnect`), `--json` + sabit hata kodları/exit code'lar
- sqlglot tabanlı salt okunur sorgu doğrulama; salt okunur oturumlar; yazma yetkisi tespiti
- connector.yaml şeması, parmak izi; bildirimsel eşleştirme (template, map, signed_amount, tarih)
- Stratejiler: timestamp (bileşik cursor + lookback), id (değişmez kayıt şartı), hash,
  rolling window, full refresh (silme tespiti, boş tam yenileme engeli)
- Senkron motoru: idempotent oturum/parça, retry/backoff/Retry-After, ret oranı eşiği, ölü mektup,
  sunucu `completed` sonrası cursor, kesinti/yeniden başlatma sonrası devam, eşzamanlılık kilidi
- Heartbeat/agent: sabit komut listesi, kimlik yenileme, ayar sapmasında üretimin durması
- reconcile (Decimal, tolerans 0,01), validate, query test (istatistik + maskeli örnek)
- AI workspace (`hmut init`): CLAUDE.md/AGENTS.md, README, openapi.json, JSON şemalar, iskeletler
- Linux systemd servisi (`service install`)
- 51 test (sentetik); bağlayıcı istek gövdeleri SaaS şemalarıyla çapraz doğrulandı

## 2026-11-28 eklenenler
- Bakiye + Açık Kalem modu: `period_balances` (dönem başına tam görüntü, 200'lük parçalar +
  finalize; boş dönem asla kapatılmaz; değişmeyen dönem gönderilmez) ve `open_items` (tek istekte
  tam liste; kapsamda alacak varken boş liste gönderilmez; 50.000 sınırı)
- gzip istek gövdesi (sunucu heartbeat'te `features: ["gzip"]` bildirince, 8 KB üstü)
- `hmut update`: Ed25519 imzalı SHA256SUMS + özet doğrulaması, atomik değiştirme, geri dönüş
- Kurulum: install.sh (OpenSSL ile imza doğrulaması gerçek anahtar çiftiyle denendi),
  install.ps1, WinSW servisi, `service install|uninstall` (Linux: sudo eden kullanıcı; Windows:
  WinSW), PyInstaller spec (Linux ikilisi derlendi ve duman testi geçti), yayın iş akışı
- ERP şablonları: logo_tiger, mikro, netsis (doğrulanmamış; notlarda doğrulanacak alanlar)
- 67 test

## Eksik / teknik borç
- Windows kod imzalama sertifikası ve WinSW özeti yok; Windows ikilisi henüz yayınlanmadı
- arm64 ve RHEL 8 (glibc 2.28) ikilisi yok
- Windows ikilisi, install.ps1 ve WinSW servisi gerçek Windows'ta denenmedi; MSI/winget yok
- ETA şablonu yok (şema bilgisi doğrulanamadı); diğer şablonlar pilotta doğrulanmalı
- Gerçek MSSQL/PostgreSQL/MySQL sürücüleriyle test yapılmadı (yalnızca SQLite); MSSQL
  `write_privileges` ve `inspect` satır tahmini sorguları staging'de doğrulanmalı
- `upload_diagnostics` komutu yalnızca yerel özet döner
