## Ne değişti, neden?

## Kontrol

- [ ] `pytest -q`, `ruff check src tests`, `black --check src tests` geçiyor
- [ ] Yeni davranış sentetik ERP + sahte sunucuyla test edildi (gerçek veri yok)
- [ ] ERP'ye yazma, yeni sunucu komutu veya satır verisini diske/loga yazma eklenmedi
- [ ] Sözleşme (`contracts.py`) veya hata kodu (`errors.py`) değişikliği geriye uyumlu
- [ ] Kimlik, anahtar, müşteri verisi, iç sunucu adresi yok
