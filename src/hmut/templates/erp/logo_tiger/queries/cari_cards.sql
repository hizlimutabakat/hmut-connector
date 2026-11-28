-- Logo cari kartları (firma 001). Pasif kartlar da gönderilir; hareketi olan cari tanınsın.
SELECT
    C.LOGICALREF,
    C.CODE,
    C.DEFINITION_,
    COALESCE(NULLIF(C.TAXNR, ''), NULLIF(C.TCKNO, '')) AS VKN,
    C.EMAILADDR,
    C.TELNRS1,
    C.CARDTYPE
FROM LG_001_CLCARD C
WHERE C.CODE IS NOT NULL AND C.CODE <> ''
