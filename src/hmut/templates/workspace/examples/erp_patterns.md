# Sık ERP kalıpları (sentetik, doğrulanmamış rehber)

- **Firma/dönem tabloları** (ör. `LG_001_01_CLFLINE`): aynı kayıt numarası farklı dönemde
  tekrar edebilir. tablo adını `LG_{{FIRMA}}_{{DONEM}}_CLFLINE` yazıp değerleri `source.periods`
  altında verin ve kimliği `'{{FIRMA}}-{{DONEM}}-' + CAST(LOGICALREF AS VARCHAR(20))` yapın.
- **Yıl devri**: yeni yılın açılış fişi önceki yılın hareketleriyle birlikte gönderilirse bakiye iki
  kez sayılır. Açılış fişini yalnızca gönderilen ilk dönemde alın.
- **İşaretli tutar + yön kolonu** (ör. `SIGN` 0=borç, 1=alacak): SQL'de
  `CASE WHEN SIGN = 0 THEN AMOUNT ELSE 0 END AS BORC` üretin.
- **Float tutarlar**: `CAST(AMOUNT AS DECIMAL(18,2))`.
- **İptal bayrağı** (ör. `CANCELLED = 1`): kaydı dışlamayın, `islem: iptal` gönderin.
- **Değişiklik zamanı** (ör. `CAPIDATE` + `CAPIHOUR` ayrı): tek DATETIME'a birleştirin ve
  index'li olup olmadığını `hmut db inspect` ile kontrol edin; değilse `hash` + `rolling_window`.
