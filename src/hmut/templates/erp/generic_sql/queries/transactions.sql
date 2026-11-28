-- Cari hareketler (timestamp stratejisi): bileşik cursor ZORUNLU.
-- :cursor_ts ve :cursor_id bağlayıcı tarafından bind edilir; değer gömmeyin.
SELECT
    H.ID                                   AS HAREKET_ID,
    H.DEGISIKLIK_ZAMANI                    AS DEGISIKLIK_ZAMANI,
    H.IPTAL                                AS IPTAL,
    C.KOD                                  AS CARI_KOD,
    H.BELGE_NO                             AS BELGE_NO,
    H.BELGE_TURU                           AS BELGE_TURU,
    H.TARIH                                AS TARIH,
    H.VADE                                 AS VADE,
    H.ACIKLAMA                             AS ACIKLAMA,
    CAST(H.BORC AS DECIMAL(18,2))          AS BORC,
    CAST(H.ALACAK AS DECIMAL(18,2))        AS ALACAK,
    H.DOVIZ                                AS DOVIZ,
    CAST(H.DOVIZ_BORC AS DECIMAL(18,2))    AS DOVIZ_BORC,
    CAST(H.DOVIZ_ALACAK AS DECIMAL(18,2))  AS DOVIZ_ALACAK,
    CAST(H.KUR AS DECIMAL(18,6))           AS KUR
FROM CARI_HAREKET H
JOIN CARI_KART C ON C.ID = H.CARI_ID
WHERE H.DEGISIKLIK_ZAMANI > :cursor_ts
   OR (H.DEGISIKLIK_ZAMANI = :cursor_ts AND H.ID > :cursor_id)
ORDER BY H.DEGISIKLIK_ZAMANI, H.ID
