-- Mikro cari hareketleri (yalnızca cari hesaplar: cha_cari_cins = 0).
SELECT
    CAST(H.cha_Guid AS VARCHAR(36)) AS hareket_id,
    H.cha_lastup_date,
    H.cha_iptal,
    H.cha_kod,
    COALESCE(NULLIF(H.cha_belge_no, ''), CONCAT(H.cha_evrakno_seri, H.cha_evrakno_sira)) AS belge_no,
    CAST(H.cha_tarihi AS DATE) AS cha_tarihi,
    CAST(H.cha_vade AS DATE) AS vade,
    H.cha_aciklama,
    CAST(CASE WHEN H.cha_tip = 0 THEN H.cha_meblag ELSE 0 END AS DECIMAL(18,2)) AS borc,
    CAST(CASE WHEN H.cha_tip = 1 THEN H.cha_meblag ELSE 0 END AS DECIMAL(18,2)) AS alacak,
    H.cha_d_cins,
    CAST(CASE WHEN H.cha_d_cins <> 0 AND H.cha_d_kur > 0 THEN H.cha_d_kur END AS DECIMAL(18,6)) AS kur
FROM CARI_HESAP_HAREKETLERI H
WHERE H.cha_cari_cins = 0
  AND (H.cha_lastup_date > :cursor_ts
       OR (H.cha_lastup_date = :cursor_ts AND CAST(H.cha_Guid AS VARCHAR(36)) > :cursor_id))
