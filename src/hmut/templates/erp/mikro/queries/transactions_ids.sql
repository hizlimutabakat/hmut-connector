-- Silme tespiti: Mikro'da bugün var olan tüm cari hareketlerin kimliği.
SELECT CAST(H.cha_Guid AS VARCHAR(36)) AS hareket_id
FROM CARI_HESAP_HAREKETLERI H
WHERE H.cha_cari_cins = 0
