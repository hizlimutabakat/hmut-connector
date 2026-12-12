-- Bağımsız bakiye kontrolü: ERP'nin KENDİ bakiyesi (cari × para birimi).
-- Aktarım sorgusundan kopyalamayın; ERP'nin bakiye/mizan tablosundan veya görünümünden okuyun.
-- Kolonlar: cari_kod, para_birimi ve bakiye (borç − alacak; pozitif = cari size borçlu)
-- ya da borc + alacak. İsteğe bağlı: tur (yerel | doviz | takip), satir (hareket sayısı).
-- :period_end kullanılabilir (bu güne kadarki bakiye).
-- connector.yaml > transactions.balances_check_query ile etkinleşir.
SELECT
    B.CARI_KOD                               AS cari_kod,
    B.PARA_BIRIMI                            AS para_birimi,
    CAST(B.BORC_TOPLAM AS DECIMAL(18,2))     AS borc,
    CAST(B.ALACAK_TOPLAM AS DECIMAL(18,2))   AS alacak
FROM CARI_BAKIYE B
