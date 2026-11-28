-- Dönem sonu net bakiyeleri (cari × para birimi). İşaret: borç − alacak (pozitif = şirket alacaklı).
-- :period_end bağlayıcı tarafından bind edilir (bugünün ayı için bugün, önceki aylar için ay sonu).
SELECT
    C.KOD                                                   AS CARI_KOD,
    C.UNVAN                                                 AS UNVAN,
    'TRY'                                                   AS DOVIZ,
    CAST(SUM(H.BORC) - SUM(H.ALACAK) AS DECIMAL(18,2))      AS BAKIYE
FROM CARI_HAREKET H
JOIN CARI_KART C ON C.ID = H.CARI_ID
WHERE H.TARIH <= :period_end AND H.IPTAL = 0
GROUP BY C.KOD, C.UNVAN
