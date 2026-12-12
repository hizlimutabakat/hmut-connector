-- Bağımsız kontrol: Logo'nun kendi cari toplamları (GNTOTCL, TOTTYP 1 = yerel para).
-- DOĞRULAYIN: görünümün adı ve TOTTYP anlamı Logo sürümüne göre değişebilir. İleri tarihli
-- hareket varsa toplam bugünkü bakiyeden farklı olur.
SELECT
    C.CODE                                   AS cari_kod,
    'TRY'                                    AS para_birimi,
    CAST(SUM(T.DEBIT) AS DECIMAL(18,2))      AS borc,
    CAST(SUM(T.CREDIT) AS DECIMAL(18,2))     AS alacak
FROM LV_{{FIRMA}}_{{DONEM}}_GNTOTCL T
JOIN LG_{{FIRMA}}_CLCARD C ON C.LOGICALREF = T.CARDREF
WHERE T.TOTTYP = 1
GROUP BY C.CODE
