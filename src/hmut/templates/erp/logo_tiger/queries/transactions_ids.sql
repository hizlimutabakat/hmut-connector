-- Silme tespiti: Logo'da bugün var olan tüm cari hareketlerin kimliği.
SELECT '{{FIRMA}}-{{DONEM}}-' + CAST(L.LOGICALREF AS VARCHAR(20)) AS KAYIT_ID
FROM LG_{{FIRMA}}_{{DONEM}}_CLFLINE L
