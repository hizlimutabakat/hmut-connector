# hmut-connector — geliştirici agent kuralları

Bu repo bağlayıcının **kendisidir** (müşteri workspace'i değil; o talimat
`src/hmut/templates/workspace/AGENT_GUIDE.md`).

- ERP'ye yazma yeteneği ekleme. Write-back ayrı scope + ayrı onay mimarisi ister (docs/ARCHITECTURE.md).
- Sunucudan gelen komut listesi sabittir (`agent.ALLOWED_COMMANDS`); SQL/shell/dosya komutu ekleme.
- ERP satır verisini diske, loga, heartbeat'e veya onay raporuna yazma. Yalnızca sayı, kimlik, hash.
- Tutarlar Decimal; float yok. Sözleşme alanları sunucuyla birebir (`contracts.py`).
- Cursor yalnızca sunucu oturumu `completed` olduktan sonra ilerler; bu kuralı gevşetme.
- Test: `pytest -q`; yeni davranışa sentetik ERP + sahte sunucu ile senaryo ekle.
- Kimlik/anahtar/müşteri verisi commit'leme; secret taraması yayın öncesi zorunlu.
