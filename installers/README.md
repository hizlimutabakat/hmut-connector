# Kurulum paketleri

| Dosya | Ne yapar |
|---|---|
| `linux/install.sh` | Mimari/yetki/araç kontrolü → `latest.json` → `SHA256SUMS` + Ed25519 imzası (OpenSSL `pkeyutl -rawin`) → ikilinin sha256'sı → `/opt/hmut/bin/hmut`, `/usr/local/bin/hmut`, `hmut` sistem kullanıcısı, `/var/lib/hmut` (0700), `/var/log/hmut` → `hmut version` + ODBC sürücü kontrolü. İmza/özet tutmazsa hiçbir şey kurulmaz. |
| `windows/install.ps1` | Yönetici kontrolü → `hmut-windows-x64|x86.exe` + `hmut-service.exe` (WinSW) → SHA256 + Authenticode (yayıncı) doğrulaması → Program Files, ProgramData (yalnız Administrators+SYSTEM), makine ortam değişkenleri, PATH. 32-bit ODBC için `-Arch x86`. |
| `../packaging/hmut.spec` | PyInstaller tek dosya ikili (Python gerekmez). Linux x86_64'te derlenip duman testinden geçti (31 MB). |
| `../scripts/sign_release.py` | `SHA256SUMS`, `SHA256SUMS.sig` (Ed25519) ve `latest.json` üretir; özel anahtar yalnızca CI secret'ında. |
| `../.github/workflows/release.yml` | Tag → test + ruff/black → gitleaks + pip-audit → 4 platform ikili (Windows'ta Authenticode) → WinSW (sabit sürüm + özet) → SBOM → imza → **taslak** GitHub Release. |

Yayın öncesi yapılacaklar (kullanıcı onayı gerektirir):
1. Ed25519 yayın anahtarı üret, özel anahtarı CI secret'ına koy; genel anahtarı
   `install.sh` (`RELEASE_PUBKEY_PEM`) ve `src/hmut/update.py` (`RELEASE_PUBLIC_KEYS`) içine ekle.
2. Windows kod imzalama sertifikası (EV önerilir) al; `HMUT_SIGN_CERT` secret'ları.
3. `vars.WINSW_SHA256` değerini WinSW'nin yayın sayfasından doğrulayarak gir.
4. Taslak yayını incele, `hizlimutabakat.com/connector/releases/` altına kopyala; panelde kurulum komutunu aç.
5. winget manifesti (MSI/EXE yayınlandıktan sonra).
