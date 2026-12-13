#!/usr/bin/env bash
# HızlıMutabakat ERP Connector (hmut) — Linux kurulum betiği
#
#   curl -fsSL https://hizlimutabakat.com/connector/install.sh | sudo bash
#
# Kurulumdan sonra herkes `hmut ...` yazar: komutlar `hmut` servis kullanıcısıyla çalışır, kimlik
# /var/lib/hmut (0700) içinde kalır; entegrasyon klasörü /srv/hmut/integration `hmut` grubunca
# düzenlenir (BT ekibi, AI aracı) ama kimlik dosyaları okunamaz.
#
# Doğrulama zinciri: SHA256SUMS'un Ed25519 imzası (aşağıdaki gömülü genel anahtar, OpenSSL ile)
# → ikilinin sha256'sı. İmza veya özet tutmazsa HİÇBİR ŞEY kurulmaz.
# Kurumsal ortamlar için iki adımlı yol: betiği indirip inceleyin, sonra çalıştırın.
set -euo pipefail

RELEASE_BASE="${HMUT_RELEASE_BASE:-https://hizlimutabakat.com/connector/releases}"
# Yayın imza genel anahtarı (PEM, Ed25519). Boşsa kurulum durur.
RELEASE_PUBKEY_PEM="-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAzLNY98i5Ncm+917NfUfB1Yrx3HqVbcXh87yEdT0uo+4=
-----END PUBLIC KEY-----"

INSTALL_DIR="/opt/hmut"
BIN_LINK="/usr/local/bin/hmut"
SERVICE_USER="hmut"

say()  { printf '\033[1;34m[hmut]\033[0m %s\n' "$*"; }
fail() { printf '\033[1;31m[hmut] HATA:\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(uname -s)" = "Linux" ] || fail "Bu betik yalnızca Linux içindir. Windows: install.ps1"
case "$(uname -m)" in
  x86_64|amd64) ARCH="x86_64" ;;
  aarch64|arm64) ARCH="arm64" ;;
  *) fail "Desteklenmeyen mimari: $(uname -m)" ;;
esac
case "$RELEASE_BASE" in https://*) ;; *) fail "Yayın adresi https olmalı." ;; esac
[ "$(id -u)" -eq 0 ] || fail "Kurulum yönetici yetkisi ister: sudo ile çalıştırın."
for tool in curl openssl sha256sum base64; do
  command -v "$tool" >/dev/null 2>&1 || fail "Gerekli araç yok: $tool"
done
[ -n "$RELEASE_PUBKEY_PEM" ] || fail "Bu betikte yayın imza anahtarı yok (yayın öncesi sürüm). Kurulum yapılmadı."

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
fetch() { curl -fsSL --proto '=https' --tlsv1.2 "$1" -o "$2" || fail "İndirilemedi: $1"; }

say "Son sürüm bilgisi alınıyor…"
fetch "$RELEASE_BASE/latest.json" "$TMP/latest.json"
VERSION="$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([0-9][0-9.a-z-]*\)".*/\1/p' "$TMP/latest.json" | head -n1)"
[ -n "$VERSION" ] || fail "Sürüm bilgisi okunamadı."
ARTIFACT="hmut-linux-$ARCH"

say "Sürüm $VERSION indiriliyor ($ARTIFACT)…"
fetch "$RELEASE_BASE/$VERSION/SHA256SUMS" "$TMP/SHA256SUMS"
fetch "$RELEASE_BASE/$VERSION/SHA256SUMS.sig" "$TMP/SHA256SUMS.sig.b64"
fetch "$RELEASE_BASE/$VERSION/$ARTIFACT" "$TMP/$ARTIFACT"

say "İmza doğrulanıyor…"
printf '%s\n' "$RELEASE_PUBKEY_PEM" > "$TMP/pub.pem"
base64 -d "$TMP/SHA256SUMS.sig.b64" > "$TMP/SHA256SUMS.sig" || fail "İmza dosyası bozuk."
openssl pkeyutl -verify -pubin -inkey "$TMP/pub.pem" -rawin \
  -in "$TMP/SHA256SUMS" -sigfile "$TMP/SHA256SUMS.sig" >/dev/null 2>&1 \
  || fail "Yayın imzası doğrulanamadı. Kurulum yapılmadı."
( cd "$TMP" && grep "  $ARTIFACT\$" SHA256SUMS | sha256sum -c --status ) \
  || fail "İkili dosyanın özeti tutmuyor. Kurulum yapılmadı."

say "Kuruluyor: $INSTALL_DIR"
install -d -m 0755 "$INSTALL_DIR/bin"
install -m 0755 "$TMP/$ARTIFACT" "$INSTALL_DIR/bin/hmut.new"
mv -f "$INSTALL_DIR/bin/hmut.new" "$INSTALL_DIR/bin/hmut"

if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --home-dir /var/lib/hmut --shell /usr/sbin/nologin "$SERVICE_USER"
fi
# Kimlik + durum: yalnızca servis kullanıcısı. Entegrasyon klasörü: `hmut` grubu düzenler.
install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_USER" /var/lib/hmut
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" /var/log/hmut
install -d -m 2775 -o "$SERVICE_USER" -g "$SERVICE_USER" /srv/hmut

# `hmut` komutu: her kullanıcı aynı komutu yazar. Normal komutlar servis kullanıcısıyla
# çalışır (kimlik ona ait kalır), `service` ve `update` root ile.
cat > "$BIN_LINK.new" <<'WRAP'
#!/bin/sh
BIN=/opt/hmut/bin/hmut
case "$1" in
  service|update)
    [ "$(id -u)" -eq 0 ] && exec "$BIN" "$@"
    exec sudo "$BIN" "$@" ;;
esac
[ "$(id -un)" = "hmut" ] && exec "$BIN" "$@"
exec sudo -u hmut "$BIN" "$@"
WRAP
chmod 0755 "$BIN_LINK.new" && mv -f "$BIN_LINK.new" "$BIN_LINK"

# `hmut` grubu üyeleri bağlayıcıyı servis kullanıcısı olarak şifresiz çalıştırabilir (yalnızca bu
# ikili; kimlik dosyalarını okuyamazlar). Kuralı kuran kullanıcı gruba eklenir.
if command -v visudo >/dev/null 2>&1 && [ -d /etc/sudoers.d ]; then
  printf '%%hmut ALL=(hmut) NOPASSWD: /opt/hmut/bin/hmut\n' > /etc/sudoers.d/hmut.new
  chmod 0440 /etc/sudoers.d/hmut.new
  if visudo -cf /etc/sudoers.d/hmut.new >/dev/null; then
    mv -f /etc/sudoers.d/hmut.new /etc/sudoers.d/hmut
  else
    rm -f /etc/sudoers.d/hmut.new; say "Uyarı: sudo kuralı eklenemedi."
  fi
fi
if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
  usermod -aG "$SERVICE_USER" "$SUDO_USER" && ADDED_USER="$SUDO_USER"
fi

say "Kurulum doğrulanıyor…"
"$BIN_LINK" version >/dev/null || fail "hmut çalıştırılamadı."
for drv in "ODBC Driver 18 for SQL Server" "ODBC Driver 17 for SQL Server"; do
  if odbcinst -q -d 2>/dev/null | grep -q "$drv"; then say "ODBC sürücüsü bulundu: $drv"; fi
done

say "Kurulum tamam: hmut $VERSION"
if [ -n "${ADDED_USER:-}" ]; then
  say "$ADDED_USER kullanıcısı 'hmut' grubuna eklendi; grubun geçerli olması için oturumu kapatıp açın (veya: newgrp hmut)."
fi
cat <<'NEXT'
En kolayı: hmut menu   (sıradaki adımı gösterir, numarayla seçersiniz)
Komutla ilerlemek isterseniz (bağlayıcı kendi kullanıcısıyla çalışır):
  hmut connect                 # paneldeki eşleştirme kodu
  hmut init                    # /srv/hmut/integration klasörü (şablon: --template logo_tiger)
  cd /srv/hmut/integration
  hmut db configure            # ERP bağlantısı (şifre güvenli depoda)
  hmut validate && hmut sync --dry-run && hmut approval request
Panelde "Aktarımı başlat" dedikten sonra:  hmut service install
NEXT
