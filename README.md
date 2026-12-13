# hmut — HızlıMutabakat ERP Connector

ERP'nizdeki cari kart ve cari hareketleri **salt okunur** okuyup HızlıMutabakat'a güvenli
biçimde aktaran bağlayıcı. Müşteri sunucusunda çalışır, yalnızca giden HTTPS kullanır (public IP,
açık port, VPN, Docker gerekmez).

**İlke:** bağlayıcı bir kez yazılır, her ERP yalnızca yapılandırılır — `connector.yaml` + SQL.

## AI ile kurulum (önerilen)

Yazılımcı gerekmez. ERP veritabanına erişebilen Linux sunucusunda Claude Code veya Codex'i açın
ve şunu yazın:

> https://github.com/hizlimutabakat/hmut-connector adresindeki `INSTALL_WITH_AI.md` talimatıyla
> HızlıMutabakat entegrasyonunu kur. ERP'miz: **(ör. Logo Tiger, Mikro, Netsis)**.

Hazır şablonu olmayan ERP'de tablo bilgisini aynı mesaja ekleyebilirsiniz; agent bunu başlangıç
alır ve veritabanından doğrular. Yalnızca adlar ve kurallar yazın, gerçek veri satırı veya şifre
yapıştırmayın:

```
Tablolarımız:
- Cari kartlar: dbo.CARI (CARI_KOD, UNVAN, VERGI_NO, DOVIZ)
- Cari hareketler: dbo.CARI_HAREKET (ID, CARI_KOD, TARIH, VADE, BORC, ALACAK, DOVIZ, IPTAL, GUNCELLEME_TARIHI)
- İlişki: CARI_HAREKET.CARI_KOD = CARI.CARI_KOD
- Notlar: iptal kayıtlar IPTAL=1; kayıtlar sonradan düzeltilebiliyor
```

Agent bağlayıcıyı kurdurur, panelle eşleştirir, veritabanını tanır ve sorgu + eşleştirme
dosyalarını hazırlayıp test eder. Şifreleri ve eşleştirme kodunu agent'a vermezsiniz; onları
ayrı bir terminalde kendiniz girersiniz. Aktarımı panelden siz onaylarsınız. Panelde
**ERP Bağlayıcısı › AI ile kurulum** bölümünde bu mesajın şirketinize göre hazırlanmış hali var.

AI agent'lar için talimat: **[INSTALL_WITH_AI.md](INSTALL_WITH_AI.md)**.

## Elle kurulum

```bash
curl -fsSL https://hizlimutabakat.com/connector/install.sh | sudo bash   # imzalı kurulum
hmut connect                 # panelden aldığınız tek kullanımlık kod
hmut init                    # AI-ready entegrasyon klasörü (CLAUDE.md, AGENTS.md, şemalar, sorgular)
cd /srv/hmut/integration
hmut db configure            # bağlantıyı siz girin; şifre güvenli depoda
hmut validate && hmut sync --dry-run
hmut reconcile              # ERP'nin kendi bakiyesiyle karşılaştırma (onay için zorunlu)
hmut approval request        # rapor panele gider; aktarımı yönetici panelden başlatır
sudo hmut service install    # arka plan servisi (Linux/systemd)
```

Hazır şablonu olmayan ERP'de yukarıdaki **AI ile kurulum** yolunu kullanın. Agent yalnızca SQL
ve YAML hazırlar; bağlayıcı koduna dokunmaz.

## Menü

Komutları ezberlemeden kullanmak için `hmut menu` yazın: bağlayıcının durumunu, sıradaki adımı ve
bütün işlemleri numaralı listeler; seçtiğiniz işlemin komutunu da gösterir. Yönetici yetkisi isteyen
işlemlerde (servis, güncelleme) çalıştırılacak `sudo` komutunu yazar. Menü insanlar içindir; betikler
ve AI aracı komutları doğrudan kullanır.

## Komutlar

`menu`, `connect`, `init`, `templates list`, `db configure|test|inspect`, `query test`, `validate`,
`sync [--dry-run] [--full] [--entity] [--accept-drop]`,
`reconcile [--erp-report CSV] [--as-of] [--transfer] [--details]`, `approval request`, `status`,
`logs [--dead-letters]`, `doctor [--codes]`, `run`, `service install|start|stop|uninstall`,
`update [--check]`, `disconnect`, `version`. Bilgi dönen her komutta `--json`; exit code'lar `docs/CONNECTOR_API.md`.

Aynı sunucuda ikinci firma: bütün komutların sonuna `--instance <ad>` ekleyin; kimlik, durum, klasör ve
servis ayrı tutulur.

## Özelleştirme nerede yapılır

HızlıMutabakat her şirkette aynı standartla çalışır; şirkete veya ERP'ye özel ayarı yoktur. ERP'ye
özgü her şey (işaret kuralı, kod eşlemesi, firma/yıl tabloları, devir, açık kalem mantığı) bu
bağlayıcının yapılandırmasında, müşterinin kendi sunucusunda çözülür.

## Desteklenenler (0.4.x)

- Kaynaklar: MSSQL, PostgreSQL, MySQL/MariaDB, SQLite, genel ODBC; dışa aktarım dosyaları
  (CSV/JSON) ve HTTPS API'leri (yalnızca GET)
- Entity'ler: Hareket modu `cari_cards`, `transactions`; Bakiye + Açık Kalem modu ayrıca
  `period_balances` (dönem bakiyesi tam görüntüsü) ve `open_items` (açık alacak/borç tam listesi).
- Hazır şablonlar (doğrulanmamış): `generic_sql`, `logo_tiger`, `mikro`, `netsis`.
- Kurulum: `installers/linux/install.sh` (Ed25519 imza + SHA256 doğrulamalı),
  `installers/windows/install.ps1` (Authenticode + SHA256), WinSW servisi; tek dosya ikili
  (PyInstaller, `packaging/hmut.spec`). `hmut update` imzalı yayınları doğrular.
- Stratejiler: `timestamp` (bileşik cursor), `id` (yalnızca değişmeyen kayıt), `hash`,
  `rolling_window`, `full_refresh`; silinen kayıt için `deletion_check` (günlük kimlik listesi).
- Firma/mali yıl dönemleri: `source.periods`; gelecek yıl önceden onaylanır, kesinti olmaz.
- Bağımsız bakiye kontrolü: ERP'nin kendi bakiyesiyle, onayda ve her gün. Yalnızca tutmayan cariler
  panele bildirilir; orada "ERP ile farklı" görünür ve yalnız onların otomatik gönderimi bekler.

Belgeler: [docs/](docs/) · Güvenlik: [SECURITY.md](SECURITY.md) · Katkı: [CONTRIBUTING.md](CONTRIBUTING.md)
