# HızlıMutabakat ERP Entegrasyonu

Bu klasör, ERP'nizden HızlıMutabakat'a veri aktaran `hmut` bağlayıcısının ayarlarını tutar.
Bağlayıcı sürümü {{version}}.

## Kısa yol

Komutları olduğu gibi yazın; Linux'ta bağlayıcı kendi `hmut` kullanıcısıyla çalışır.

1. `hmut db configure` — ERP veritabanı bağlantısını siz girin (şifre güvenli depoda saklanır).
2. Hazır şablon varsa: `hmut templates list` → `hmut init --template <ad> --force`.
   Yoksa bu klasörde Claude Code veya Codex'i başlatıp panelde üretilen talimatı verin.
3. `hmut validate` → `hmut sync --dry-run` → `hmut reconcile` (ERP'nin kendi bakiyesiyle
   karşılaştırma) → `hmut approval request`.
4. Panelde Ayarlar › Entegrasyonlar › ERP Bağlayıcısı → **Aktarımı başlat**.
5. `hmut service install` — arka plan servisi (yönetici yetkisi gerekir).

## Güvenlik

- Bağlayıcı ERP'nize yalnızca okuma yapar; mümkünse yalnızca SELECT yetkili ayrı bir kullanıcı
  kullanın (`examples/readonly_user.sql`).
- Bu klasörde şifre veya anahtar bulunmaz; klasörü sürüm kontrolüne koyabilirsiniz.
- Onaydan sonra sorgu veya eşleştirme değişirse aktarım durur ve panelden yeniden onay ister.

## Aynı sunucuda ikinci firma

Her firmanın kimliği, ayarı ve servisi ayrıdır. Bütün komutların sonuna aynı adı ekleyin:

```
hmut connect --instance firma2
hmut init --instance firma2
hmut service install --instance firma2
```
