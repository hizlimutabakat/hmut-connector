-- Bağımsız kontrol: Netsis cari kartındaki toplamlar.
-- DOĞRULAYIN: kolon adları sürüme göre değişebilir. Kart toplamı tüm geçmişi kapsar; hareketleri
-- sonraki bir tarihten gönderiyorsanız o tarihe kadarki bakiyeyi DEVIR satırıyla gönderin.
SELECT
    K.CARI_KOD                               AS cari_kod,
    'TRY'                                    AS para_birimi,
    CAST(K.CM_BORCT AS DECIMAL(18,2))        AS borc,
    CAST(K.CM_ALACT AS DECIMAL(18,2))        AS alacak
FROM TBLCASABIT K
WHERE K.CARI_KOD IS NOT NULL AND K.CARI_KOD <> ''
