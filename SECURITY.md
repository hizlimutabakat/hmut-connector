# Güvenlik Politikası

## Açık bildirme

Güvenlik açıklarını **herkese açık issue olarak açmayın**. Bunun yerine GitHub'ın gizli bildirim
formunu kullanın: repo sayfasında **Security › Report a vulnerability**.

Bildirime mümkünse etkilenen sürümü (`hmut version`), işletim sistemini ve yeniden üretme
adımlarını ekleyin. Gerçek müşteri verisi, ERP şifresi veya bağlayıcı kimliği paylaşmayın.

3 iş günü içinde dönüş, 90 gün içinde düzeltme hedeflenir. Düzeltme yayımlandıktan sonra
bildirim, bildirenin tercihine göre teşekkürle birlikte duyurulur.

## Desteklenen sürümler

Yalnızca en son yayımlanmış sürüm güvenlik düzeltmesi alır. `hmut update` imzalı son sürümü kurar.

## Kapsam

Tasarım ilkeleri ve tehdit modeli: [docs/SECURITY_MODEL.md](docs/SECURITY_MODEL.md).

Kapsam dışı: müşterinin kendi DB kullanıcısına verdiği yetkiler, bağlayıcının kurulu olduğu
makineye yönetici erişimi olan saldırgan, HızlıMutabakat web uygulamasının kendisi (onun için
güvenlik bildirimini ürün içindeki destek kanalından yapın).
