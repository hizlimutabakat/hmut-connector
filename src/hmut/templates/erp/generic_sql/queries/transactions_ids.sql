-- Silme tespiti: ERP'de bugün var olan TÜM hareketlerin yalnızca kimliği (tarih filtresi yok).
-- Daha önce gönderilip bu listede olmayan hareket HızlıMutabakat'ta iptal edilir.
-- connector.yaml > transactions.deletion_check ile etkinleşir.
SELECT H.ID AS HAREKET_ID
FROM CARI_HAREKET H
