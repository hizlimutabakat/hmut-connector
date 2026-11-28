# Katkı

- Python 3.12, `pip install -e .[dev]`, `pytest -q`, `black src tests`, `ruff check src tests`.
- Testler yalnızca sentetik veri kullanır (`tests/conftest.py`: sentetik ERP + sahte sunucu).
  Gerçek müşteri verisi, bağlantı dizesi veya anahtar commit'lemeyin.
- Yeni ERP şablonu: `src/hmut/templates/erp/<ad>/` (template.yaml, connector.yaml, queries/).
  `status: verified` yalnızca izinli bir kurulumda `hmut reconcile` farksız çıktıktan sonra.
- Sözleşme değişikliği (`contracts.py`) yeni sürümle gelir; eski sürüm kırılmaz.
- Hata kodları (`errors.py`) kalıcıdır: anlamı değişmez, yalnızca eklenir.
- Bu repo herkese açıktır: issue ve PR'larda gerçek veri, kimlik veya iç sunucu adresi paylaşmayın.
- Davranış kuralları: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md). Güvenlik: [SECURITY.md](SECURITY.md).
