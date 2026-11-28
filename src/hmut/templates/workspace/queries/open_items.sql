-- Açık (kapanmamış) alacak ve borç kalemleri. Her çalışmada TAM liste gönderilir.
-- YON: 'A' alacak (vade zorunlu), 'B' borç. KALAN > 0 olmalı.
SELECT
    C.KOD                               AS CARI_KOD,
    K.YON                               AS YON,
    K.BELGE_NO                          AS BELGE_NO,
    K.BELGE_TARIHI                      AS BELGE_TARIHI,
    K.VADE                              AS VADE,
    CAST(K.KALAN AS DECIMAL(18,2))      AS KALAN,
    K.DOVIZ                             AS DOVIZ
FROM ACIK_KALEM K
JOIN CARI_KART C ON C.ID = K.CARI_ID
WHERE K.KALAN > 0
