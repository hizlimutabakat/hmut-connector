# Alan sözlüğü (beş veri sözleşmesi)

Her alanın iş anlamı, zorunluluğu, hassasiyeti ve örneği. Tek kaynak bu sayfadır; bağlayıcının çalışma
klasöründeki `schemas/FIELDS.md` bunun aynısıdır. Biçim sınırları (uzunluk, değer listesi):
`/api/v1/public/docs/connector-contract`.

Zorunluluk: **E** zorunlu · **B** biri yeterli · **H** isteğe bağlı.
Hassasiyet: **F** finansal · **K** kişisel olabilir · **T** teknik.

## Ortak kurallar

- **İşaret:** net = borç − alacak. Pozitif sonuç şirketin alacağıdır; her kanalda (bağlayıcı, API, Excel) aynı.
- **Yerel para:** şirketin defter parası. Açıkça gönderilir; varsayılmaz.
- **Takip para birimi:** satırda döviz tutarı varsa ve dövizi yerel paradan farklıysa cari o dövizde
  izlenir; yoksa yerel parada. Farklı para birimleri toplanmaz. Bir cariyi yalnızca yerel parada izlemek
  istiyorsanız döviz alanlarını göndermeyin.
- **Bakiye dönemi:** `kayit_tarihi` doluysa o, değilse `belge_tarihi` belirler. `vade_tarihi` bakiyeyi etkilemez.
- **Değer tarihi:** bakiye ve açık kalem görüntüsü kesin bir gün taşır (o günün sonu). Ay etiketi tarih değildir.
- **Devir:** geçmişin başladığı günden önceki bakiye `belge_turu: DEVIR` satırıyla gönderilir ve
  `devir_dahil: true` beyan edilir. Beyan `false` ise o geçmişten bakiye üretilmez.
- **İptal:** kayıt ERP'de duruyor ama geçersiz → aynı `erp_kayit_id` ile `islem: iptal`.
- **Ters kayıt:** ERP ayrı bir düzeltme satırı açtıysa o satır da normal hareket olarak gönderilir; iptal değildir.
- **Silme:** kayıt ERP'de artık yok → bağlayıcı bulur ve iptal gönderir; API kullanıyorsanız `islem: iptal` gönderin.

## transactions (cari hareket)

| Alan | Zorunlu | Hassasiyet | Anlamı | Örnek |
|---|---|---|---|---|
| `erp_kayit_id` | E | T | Hareketin ERP'deki değişmeyen kimliği. Firma/dönem arasında çakışıyorsa kimliğe firma ve dönem katılır | `F1-2026-48213` |
| `islem` | H | T | `kaydet` (varsayılan) veya `iptal` | `kaydet` |
| `cari_kod` | B | T | Carinin ERP'deki kodu | `120.01.0042` |
| `vkn` | B | K | `cari_kod` yoksa cari bununla bulunur; tek cariye ait olmalı | `1111111111` |
| `cari_unvan` | H | K | Bilgi amaçlı | `Örnek Ltd.` |
| `belge_no` | H | F | Fatura/fiş/dekont numarası. Açık kalem ve kapama bununla eşleşir | `ABC2026000012` |
| `belge_turu` | H | T | Standart tür: FATURA, IADE, TAHSILAT, ODEME, DEKONT, CEK_SENET, VIRMAN, KUR_FARKI, DEVIR, DIGER. ERP kodu kaynakta bu listeye eşlenir | `FATURA` |
| `belge_tarihi` | B | F | Belgenin üzerindeki tarih | `2026-11-05` |
| `kayit_tarihi` | B | F | Muhasebe kayıt tarihi; doluysa bakiye dönemini bu belirler | `2026-11-07` |
| `vade_tarihi` | H | F | Ödeme günü. Boşsa şirketin varsayılan vade günü kullanılır | `2026-12-05` |
| `aciklama` | H | K | Satır açıklaması | `Kasım satışları` |
| `borc` | H | F | Yerel para cinsinden borç; mutlak değer, 2 hane | `1250.00` |
| `alacak` | H | F | Yerel para cinsinden alacak; aynı satırda borçla birlikte dolu olamaz | `0` |
| `para_birimi` | H | F | `borc`/`alacak` tutarlarının (yerel) para birimi. Bağlayıcıda zorunlu | `TRY` |
| `doviz_borc` | H | F | Belge dövizi cinsinden borç | `35.00` |
| `doviz_alacak` | H | F | Belge dövizi cinsinden alacak | `0` |
| `doviz_cinsi` | H | F | Belge dövizi; döviz tutarı varsa zorunlu | `USD` |
| `kur` | H | F | Belge kuru, 6 hane | `35.714286` |
| `muhasebe_hesabi` | H | F | Muhasebe hesabı; bakiye hesap bazında ayrılır, karşı taraf tek bakiye görür | `120.01.001` |
| `kapanan_belge_no` | H | F | Tahsilat/ödemenin ERP'de kapattığı faturanın `belge_no` değeri. Verilmezse kapama en eski faturadan tahmin edilir ve "tahmini" yazılır | `ABC2026000007` |

## period_balances (dönem bakiyesi)

| Alan | Zorunlu | Hassasiyet | Anlamı | Örnek |
|---|---|---|---|---|
| `cari_kod` | B | T | Carinin ERP'deki kodu | `120.01.0042` |
| `vkn` | B | K | `cari_kod` yoksa kullanılır | `1111111111` |
| `cari_unvan` | H | K | Bilgi amaçlı | `Örnek Ltd.` |
| `tutar` | E | F | Değer tarihindeki işaretli net bakiye (borç − alacak). Sıfır gönderilebilir | `-4200.00` |
| `para_birimi` | E | F | Tutarın para birimi | `USD` |
| `muhasebe_hesabi` | H | F | Aynı cari + para birimi + hesap bir kez | `320.01.001` |

## open_items (açık kalem)

| Alan | Zorunlu | Hassasiyet | Anlamı | Örnek |
|---|---|---|---|---|
| `yon` | E | F | `alacak` (size borçlu) veya `borc` (siz borçlusunuz) | `alacak` |
| `cari_kod` | B | T | Carinin ERP'deki kodu | `120.01.0042` |
| `vkn` | B | K | `cari_kod` yoksa kullanılır | `1111111111` |
| `cari_unvan` | H | K | Bilgi amaçlı | `Örnek Ltd.` |
| `email` | H | K | Cari kartında adres yoksa bilgi amaçlı | `muhasebe@example.com` |
| `belge_no` | E | F | Açık belgenin numarası | `ABC2026000012` |
| `kalem_id` | H | T | Kalemin ERP'deki değişmeyen kimliği. Aynı faturanın birden çok taksidi varsa gönderin | `ABC2026000012/2` |
| `belge_tarihi` | H | F | Belge tarihi | `2026-11-05` |
| `vade_tarihi` | H | F | Ödeme günü; `alacak` yönünde zorunlu | `2026-12-05` |
| `tutar` | E | F | **Kalan** açık tutar, mutlak değer. Hangi kalemin açık olduğuna ERP/sorgu karar verir | `800.00` |
| `para_birimi` | E | F | Tutarın para birimi | `TRY` |
| `muhasebe_hesabi` | H | F | Muhasebe hesabı | `120.01.001` |
| `aciklama` | H | K | Kalem açıklaması | `2. taksit` |

## cari_cards (cari kart)

| Alan | Zorunlu | Hassasiyet | Anlamı | Örnek |
|---|---|---|---|---|
| `cari_kod` | B | T | Carinin ERP'deki kodu | `120.01.0042` |
| `vkn` | B | K | VKN/TCKN | `1111111111` |
| `cari_unvan` | H | K | Ünvan | `Örnek Ltd.` |
| `email` | H | K | Mutabakat ve hatırlatma adresi | `muhasebe@example.com` |
| `phone` | H | K | Telefon | `+90 212 000 00 00` |
| `muhasebe_hesabi` | H | F | Varsayılan muhasebe hesabı | `120.01.001` |
| `ulke` | H | T | Ülke | `TR` |
| `cari_tipi` | H | T | `musteri`, `tedarikci` veya `her_ikisi` | `musteri` |

## balance_differences (ERP bakiyesiyle tutmayan hesap)

Yalnızca **farklı** çıkan hesaplar gönderilir; tutan hesapların ERP bakiyesi gönderilmez. Her liste bir
öncekinin yerine geçer, boş liste "hepsi tutuyor" demektir. Karşı tarafa hiçbir yerde gösterilmez.

| Alan | Zorunlu | Hassasiyet | Anlamı | Örnek |
|---|---|---|---|---|
| `cari_kod` | E | T | Carinin ERP'deki kodu | `120.01.0042` |
| `tur` | E | T | Neyin karşılaştırıldığı: `yerel` (tüm hareketlerin yerel para karşılığı), `doviz` (döviz bakiyesi), `takip` (izlenen para birimi), `bakiye` (dönem bakiyesi), `acik_alacak`, `acik_borc` | `takip` |
| `para_birimi` | E | F | Bakiyelerin para birimi | `USD` |
| `erp_bakiye` | E | F | ERP'nin kendi bakiyesi (borç − alacak; pozitif = alacağınız) | `1250.00` |
| `bakiye` | E | F | Gönderilen veriden hesaplanan bakiye (aynı işaret) | `1200.00` |
