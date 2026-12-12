# hmut-connector — agent kuralları

> **Bir şirketin ERP'sini HızlıMutabakat'a bağlamak için mi buradasın?** O zaman bu reponun
> geliştiricisi değilsin: kodu değiştirme, kaynaktan çalıştırma. **[INSTALL_WITH_AI.md](INSTALL_WITH_AI.md)**
> dosyasını izle. Aşağıdaki kurallar yalnızca bağlayıcının kendisini geliştirenler içindir.

## Geliştirici kuralları

Bu repo bağlayıcının **kendisidir** (müşteri çalışma klasörü değil; o talimat
`src/hmut/templates/workspace/AGENT_GUIDE.md`).

- ERP'ye yazma yeteneği ekleme. Write-back ayrı scope + ayrı onay mimarisi ister (docs/ARCHITECTURE.md).
- Sunucudan gelen komut listesi sabittir (`agent.ALLOWED_COMMANDS`); SQL/shell/dosya komutu ekleme.
- ERP satır verisini diske, loga, heartbeat'e veya onay raporuna yazma. Yalnızca sayı, kimlik, hash.
- Tutarlar Decimal; float yok. Sözleşme alanları sunucuyla birebir (`contracts.py`).
- Cursor yalnızca sunucu oturumu `completed` olduktan **ve eksik satır kalmadıktan** sonra ilerler;
  bu kuralı gevşetme. Kabul edilmeyen satırın hash'i yazılmaz.
- Bu kodda da tek müşteriye veya ERP'ye özel dal açma. ERP farkı SQL + `connector.yaml` ile çözülür;
  yetmiyorsa herkesin kullanabileceği yapılandırma seçeneği ekle. HızlıMutabakat tarafına özel
  kural önerme.
- Sunucu sözleşmesi değişince `src/hmut/templates/contract/connector-contract.json` yenilenir;
  `tests/test_contract.py` farkı gösterir.
- Test: `pytest -q`; yeni davranışa sentetik ERP + sahte sunucu ile senaryo ekle.
- Kimlik/anahtar/müşteri verisi commit'leme. Bu repo herkese açıktır: iç sunucu yolu, iç plan
  numarası veya altyapı ayrıntısı da yazma. Her PR'da secret taraması çalışır.
