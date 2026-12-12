# HızlıMutabakat ERP Entegrasyonu

Bu klasör, ERP'nizden HızlıMutabakat'a veri aktaran `hmut` bağlayıcısının ayarlarını tutar.
Bağlayıcı sürümü {{version}}.

## Kısa yol

Komutları olduğu gibi yazın; Linux'ta bağlayıcı kendi `hmut` kullanıcısıyla çalışır.

1. `hmut db configure` — ERP veritabanı bağlantısını siz girin (şifre güvenli depoda saklanır).
2. Hazır şablon varsa: `hmut templates list` → `hmut init --template <ad> --force`
   (yalnızca yeni kurulumda: `--force` mevcut ayar ve sorguların üzerine yazar).
   Yoksa bu klasörde Claude Code veya Codex'i başlatıp panelde üretilen talimatı verin.
3. `hmut validate` → `hmut sync --dry-run` → `hmut reconcile` (ERP'nin kendi bakiyesiyle
   karşılaştırma) → `hmut approval request`.
4. Panelde Ayarlar › Entegrasyonlar › ERP Bağlayıcısı → **Aktarımı başlat**.
5. `hmut service install` — arka plan servisi (yönetici yetkisi gerekir).

## Çalışan entegrasyonu yükseltme

1. Bu klasörü yedekleyin.
2. `sudo hmut update` → `hmut init --upgrade` (ayar ve sorgularınıza dokunmaz).
3. Bu klasörde Claude Code veya Codex'i başlatıp "CLAUDE.md §2a'ya göre entegrasyonu yükselt" deyin
   ya da o bölümdeki adımları kendiniz izleyin.

0.1'den geçişte aktarım, panelden yeniden onay verilene kadar durur; uygun bir saatte yapın.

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
