# Veri modeli

Canonical model = sunucunun public sözleşmeleri (yerel kopya `src/hmut/contracts.py`, JSON Schema
`hmut init` ile `schemas/`'a yazılır).

## transactions/v1 (cari hareket)

`erp_kayit_id` (zorunlu, şirket içinde benzersiz; firma/dönem tekrarında `template` ile bileşik),
`islem` (kaydet|iptal), `cari_kod`|`vkn`, `belge_no`, `belge_turu`, `belge_tarihi`|`kayit_tarihi`,
`vade_tarihi`, `aciklama`, `borc`, `alacak` (yerel para, ≥0, 2 hane), `para_birimi` (yerel),
`doviz_borc`, `doviz_alacak`, `doviz_cinsi`, `kur` (6 hane), `muhasebe_hesabi`, `kapanan_belge_no`.
Kurallar: aynı satırda hem borç hem alacak dolu olamaz; döviz tutarı varsa döviz cinsi zorunlu.
İşaret kuralı sunucuyla aynı: net = borç − alacak.

`para_birimi` varsayılmaz; eşleştirmede zorunludur. `belge_turu` standart türler: FATURA, IADE,
TAHSILAT, ODEME, DEKONT, CEK_SENET, VIRMAN, KUR_FARKI, DEVIR, DIGER.

## period_balances/v1 ve open_items/v1 (Bakiye + Açık Kalem modu)

Değer tarihi görüntünün kendisindedir (bugünün ayı: bugün, önceki aylar: ay sonu). Açık kalem
mantığı ERP'ye özgüdür; hangi kalemin açık sayılacağına sorgu karar verir. Aynı belgenin
taksitleri `kalem_id` ile ayrılır.

## balance_differences (bağlayıcı üretir, eşleştirilmez)

Günlük bakiye kontrolünde ERP'nin kendi bakiyesiyle tutmayan hesaplar: `cari_kod`, `tur`,
`para_birimi`, `erp_bakiye`, `bakiye` (borç − alacak). Tutan hesaplar yalnızca sayı olarak gider.
Fark çıkarsa hareketler bir kez daha aktarılır ve yalnızca iki turda da farklı olanlar listelenir.

## cari_cards/v1

`cari_kod`|`vkn`, `cari_unvan`, `email`, `phone`, `muhasebe_hesabi`, `ulke`, `cari_tipi`
(musteri|tedarikci|her_ikisi).

## Talimattaki alanların karşılığı

| İstenen | Karşılık |
|---|---|
| External unique ID / şirket / dönem çakışması | `erp_kayit_id` sunucuda şirket kapsamında benzersiz; dönem/firma `template` ile kimliğe katılır; şirket kimlikten gelir (istemci seçemez) |
| Fiscal period | `belge_tarihi`/`kayit_tarihi`; dönem bakiyesi sunucuda türetilir |
| Transaction/local currency, local debit/credit, exchange rate | `doviz_*`, `borc/alacak` (yerel), `para_birimi`, `kur` |
| Record status / deleted / cancelled | `islem: iptal`; silinen kayıt `hash`/`deletion_check` ile iptal, `full` oturumla pasif |
| Updated timestamp | Yalnızca cursor (kaynak kolon); sunucuya gönderilmez |
| Faturalar, tahsilat/ödeme, sipariş, irsaliye | Faz 4: önce SaaS modül sözleşmesi, sonra şema |

## Sürümleme

Sözleşme adı `<entity>/v<N>`; heartbeat `supported_contracts` bildirir. Kırıcı değişiklik yeni
sürümle; eski sürüm kullanımdan kaldırma takvimiyle korunur.

## Yerel durum (state.sqlite)

`cursors`, `hashes` (kayıt kimliği + SHA-256, değer yok), `runs` (sayaçlar), `dead_letters`
(kimlik + hata nedeni, değer yok), `locks`, `command_results`, `kv`. 30 gün saklama.
