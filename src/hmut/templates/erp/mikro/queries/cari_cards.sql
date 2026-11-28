-- Mikro cari kartları
SELECT cari_kod, cari_unvan1, cari_vdaire_no, cari_EMail, cari_CepTel
FROM CARI_HESAPLAR
WHERE cari_kod IS NOT NULL AND cari_kod <> ''
