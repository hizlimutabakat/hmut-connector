"""HızlıMutabakat ERP Connector (`hmut`).

İlke: bağlayıcı bir kez yazılır, her ERP yalnızca yapılandırılır (SQL + YAML).
"""

__version__ = "0.1.2"
CONTRACT_VERSIONS = (
    "transactions/v1",
    "cari_cards/v1",
    "period_balances/v1",
    "open_items/v1",
)
