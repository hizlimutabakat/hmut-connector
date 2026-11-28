# hmut — HızlıMutabakat ERP Connector

ERP'nizdeki cari kart ve cari hareketleri **salt okunur** okuyup HızlıMutabakat'a güvenli
biçimde aktaran bağlayıcı. Müşteri sunucusunda çalışır, yalnızca giden HTTPS kullanır (public IP,
açık port, VPN, Docker gerekmez).

**İlke:** bağlayıcı bir kez yazılır, her ERP yalnızca yapılandırılır — `connector.yaml` + SQL.

## Hızlı başlangıç

```bash
hmut connect                 # panelden aldığınız tek kullanımlık kod
hmut init                    # AI-ready entegrasyon klasörü (CLAUDE.md, AGENTS.md, şemalar, sorgular)
cd hizlimutabakat-integration
hmut db configure            # bağlantıyı siz girin; şifre güvenli depoda
hmut validate && hmut sync --dry-run
hmut approval request        # rapor panele gider; aktarımı yönetici panelden başlatır
sudo hmut service install    # arka plan servisi (Linux/systemd)
```

Şablonsuz ERP'de klasörde Claude Code veya Codex'i başlatın ve panelin ürettiği talimatı verin.
Agent yalnızca SQL ve YAML hazırlar; bağlayıcı koduna dokunmaz.

## Komutlar

`connect`, `init`, `templates list`, `db configure|test|inspect`, `query test`, `validate`,
`sync [--dry-run] [--full] [--entity]`, `reconcile [--details]`, `approval request`, `status`,
`logs [--dead-letters]`, `doctor [--codes]`, `run`, `service install|start|stop|uninstall`,
`update [--check]`, `disconnect`, `version`. Bilgi dönen her komutta `--json`; exit code'lar `docs/CONNECTOR_API.md`.

## Desteklenenler (0.1.0)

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
