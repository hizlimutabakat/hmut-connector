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
hmut approval request        # rapor panele gider; aktarımı yönetici panelden başlatır
sudo hmut service install    # arka plan servisi (Linux/systemd)
```

Hazır şablonu olmayan ERP'de yukarıdaki **AI ile kurulum** yolunu kullanın. Agent yalnızca SQL
ve YAML hazırlar; bağlayıcı koduna dokunmaz.

## Komutlar

`connect`, `init`, `templates list`, `db configure|test|inspect`, `query test`, `validate`,
`sync [--dry-run] [--full] [--entity]`, `reconcile [--details]`, `approval request`, `status`,
`logs [--dead-letters]`, `doctor [--codes]`, `run`, `service install|start|stop|uninstall`,
`update [--check]`, `disconnect`, `version`. Bilgi dönen her komutta `--json`; exit code'lar `docs/CONNECTOR_API.md`.

## Desteklenenler (0.1.x)

- Veritabanları: MSSQL, PostgreSQL, MySQL/MariaDB, SQLite, genel ODBC (Oracle/Progress: Faz 4)
- Entity'ler: Hareket modu `cari_cards`, `transactions`; Bakiye + Açık Kalem modu ayrıca
  `period_balances` (dönem bakiyesi tam görüntüsü) ve `open_items` (açık alacak/borç tam listesi).
- Hazır şablonlar (doğrulanmamış): `generic_sql`, `logo_tiger`, `mikro`, `netsis`.
- Kurulum: `installers/linux/install.sh` (Ed25519 imza + SHA256 doğrulamalı),
  `installers/windows/install.ps1` (Authenticode + SHA256), WinSW servisi; tek dosya ikili
  (PyInstaller, `packaging/hmut.spec`). `hmut update` imzalı yayınları doğrular.
- Stratejiler: `timestamp` (bileşik cursor), `id` (yalnızca değişmeyen kayıt), `hash`,
  `rolling_window`, `full_refresh` (silme tespiti).

Belgeler: [docs/](docs/) · Güvenlik: [SECURITY.md](SECURITY.md) · Katkı: [CONTRIBUTING.md](CONTRIBUTING.md)
