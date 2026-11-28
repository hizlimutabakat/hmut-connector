-- Cari kartlar. Açık kolon listesi; SELECT * kullanmayın.
-- Kolon adları connector.yaml > entities.cari_cards.mapping ile eşleşmeli.
SELECT
    C.KOD        AS CARI_KOD,
    C.UNVAN      AS UNVAN,
    C.VERGI_NO   AS VKN,
    C.EMAIL      AS EMAIL,
    C.TELEFON    AS TELEFON,
    C.TIP        AS TIP
FROM CARI_KART C
