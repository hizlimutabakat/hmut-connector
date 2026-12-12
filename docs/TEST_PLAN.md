# Test planı

Tüm testler sentetik veriyle (`tests/conftest.py`: SQLite sentetik ERP + sözleşme taklidi sunucu).
SaaS tarafı: `hizlimutabakat/tests/test_erp_connector.py` (saf kurallar, şema) ve
`tests/integration/test_erp_connector_sql.py` (geçici PostgreSQL).

| Senaryo (talimat §20) | Test |
|---|---|
| Account pairing / invalid credential | SaaS `test_lifecycle…`, connector `test_cli_end_to_end`, `test_revoked_credential_stops_agent` |
| Tenant isolation | SaaS `test_tenant_isolation_panel_and_pairing`, reconcile toplamlarında başka kiracı |
| Database connectivity / invalid & unauthorized SQL | `test_unauthorized_sql_rejected`, `test_validate_and_query_test` (ro bağlantıda DELETE başarısız) |
| Schema validation | `test_mapping_*`, `test_config_rejects_unsafe_strategies`, sözleşme çapraz kontrolü |
| Initial full / incremental / timestamp collision | `test_initial_full_then_incremental_with_timestamp_collision` |
| Updated historical / cancelled / deleted | `test_updated_historical_record_and_cancel`, `test_deleted_record_detected_only_by_full_refresh`, `test_empty_full_refresh_never_deactivates` |
| Duplicate batch / partial failure | `test_retry_after_5xx_and_429_does_not_duplicate`, `test_partial_rejects…`, `test_high_reject_ratio…` |
| Network interruption / restart / cursor & queue recovery | `test_network_outage_keeps_run_and_resumes`, `test_server_still_processing_then_resume…` |
| API rate limiting | 429 + `Retry-After` senaryosu |
| Currency precision / balance reconciliation | `test_currency_precision_decimal`, `test_reconcile_detects_difference_with_decimal` |
| Concurrent sync prevention | `test_concurrent_sync_prevented` |
| Configuration update / manual sync command | `test_production_schedule_and_fingerprint_drift`, `test_heartbeat_reports_counts_only…`, SaaS `test_schedule_validation…`, `test_commands_…` |
| Credential revocation / rotation | SaaS `test_credential_rotation_and_revocation`, connector `test_credential_rotation_saved` |
| Eksik/reddedilen satır, kesinti, silme, toplu düşüş, duraklatma, kilit | `test_integrity.py` |
| Tam görüntü: ya hep ya hiç, boş beyan, taksit | `test_snapshots.py` |
| Üç farklı ERP yapısı → aynı standart veri; iki firma ayrı; bağımsız kontrol; servis | `test_universal.py` |
| Dosya/HTTP API kaynağı, firma/mali yıl dönemi, kaynak kimliği | `test_sources.py` |
| Yerel sözleşme = sunucu sözleşmesi | `test_contract.py` |
| Connector installation | Faz 2 (installer + temiz VM matrisi: Ubuntu, Debian, RHEL, Windows Server 2019/2022, 10/11) |

Staging'de yapılacak: gerçek SaaS backend'e karşı sentetik PostgreSQL/MSSQL ERP ile uçtan uca
(connect → dry-run → panel onayı → sync → reconcile → servis), MSSQL ODBC sürücüsü, proxy arkası.
