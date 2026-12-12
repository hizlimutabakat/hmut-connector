# Güvenlik modeli

| Tehdit | Önlem (kodda) |
|---|---|
| AI agent / kullanıcı yazma SQL'i çalıştırır | sqlglot ile dialect-aware ayrıştırma: tek SELECT, CTE içi DML, `SELECT INTO`, kilit, yan etkili fonksiyon reddi · salt okunur oturum (PG `default_transaction_read_only`, MySQL `READ ONLY`, SQLite `mode=ro`+`query_only`, MSSQL `ApplicationIntent=ReadOnly`) · her bağlantı rollback · yazma yetkili DB kullanıcısı tespiti ve üretim engeli |
| AI agent üretimi kendisi başlatır | Onay yalnızca panelde (şirket yöneticisi); sunucu onaysız gerçek yazmayı reddeder |
| Onaydan sonra SQL/eşleştirme sessizce değişir | Parmak izi her heartbeat'te; uyuşmazlıkta sunucu yazmayı reddeder, yerel zamanlayıcı durur |
| Cross-tenant yazma | Tenant/şirket kimlikten (sunucu); istekteki `company_id` uyuşmazsa ret; izolasyon testleri |
| Bulut hesabından müşteri makinesine komut | Sabit komut listesi; SQL/shell/dosya yok; tekrar eden komut iki kez çalışmaz |
| Onaylı ayarla başka veritabanından veri | Parmak izi kaynak sunucu/veritabanını kapsar; her veri isteğinde başlık olarak gider |
| Dosya/API kaynağı | Dosya yalnızca tanımlı klasörden; API yalnızca GET ve HTTPS (yerel `http` açık izin ister), yönlendirme izlenmez; jeton güvenli depoda |
| Kimlik sızıntısı | Kimlik yalnızca bir kez döner; OS keyring veya Fernet şifreli 0600 dosya; yaml/log/JSON çıktısında yok; döndürme + iptal; yerel durumda iz bırakmaz (0.1 kalıntısı ilk açılışta silinir) |
| Eşleştirme kodu tahmini | 10 karakter (~50 bit), 15 dk, tek kullanım, IP başına saatlik sınır, yalnızca hash saklanır |
| Finansal veri sızıntısı | ERP satırı diske/loga/heartbeat'e yazılmaz; `query test` istatistik döner, örnek maskeli; reconcile varsayılan özet. ERP bakiyesi yalnızca **tutmayan** hesaplar için gönderilir (cari kodu, tür, para birimi, iki bakiye; onay raporunda en büyük 20 fark ünvanıyla); liste diske, loga ve heartbeat'e yazılmaz |
| Yarım veriyle silme | Silme yalnızca kontrol toplamı tutan `full` oturumda; boş tam yenileme gönderilmez; sunucu toplu düşüş koruması |
| MITM | Yalnızca HTTPS, doğrulama kapatılamaz; kurumsal CA için `HMUT_CA_BUNDLE` |
| Tedarik zinciri | (Faz 2) imzalı sürüm, SHA256SUMS + imza, SBOM, bağımlılık ve secret taraması |

Sınırlar: keyring olmayan Linux'ta şifreleme anahtarı dosyada (0600); makinede root olan
saldırgana karşı koruma sağlamaz. ERP DB kullanıcısının yetkileri müşterinin sorumluluğundadır;
bağlayıcı yalnızca uyarır ve üretimi engeller.
