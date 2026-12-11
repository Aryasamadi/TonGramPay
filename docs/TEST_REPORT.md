# گزارش تست (شفاف و تفکیک‌شده)

**تاریخ اجرا:** 2026-12-11 · **نسخه:** 1.0.2 · **محیط:** Sandbox ساخت پروژه (Python 3.12؛ بدون PostgreSQL، بدون Docker
و بدون دسترسی شبکه به تلگرام یا TON)

## خلاصه
| دسته | تعداد | نتیجه |
|---|---|---|
| تست‌های اجراشده در این محیط | **121** | **114 موفق · 0 ناموفق · 7 رد شد** |
| رد شده‌ها | 7 | تست‌های Constraint و همزمانی PostgreSQL؛ به `TEST_DATABASE_URL` نیاز دارند و در Job `integration` اجرا می‌شوند |
| سناریوهای موتور روی PostgreSQL | 37 | **اجرا نشده در این محیط** (PostgreSQL در دسترس نبود). به‌صورت خودکار در CI از طریق `load_tests` اجرا می‌شوند |
| Ruff، Bandit، Mypy، Shellcheck، pip-audit، Docker build، Compose config | — | **اجرا نشده در این محیط** (ابزارها نصب نبودند). یک بررسی AST برای Syntax و Importهای بلااستفاده اجرا و همهٔ موارد رفع شد. اجرای واقعی در CI انجام می‌شود |
| تست زندهٔ Provider (دادهٔ واقعی Mainnet) | — | **اجرا نشده** (Sandbox دسترسی شبکه به Toncenter نداشت). Workflow `provider-integration.yml` |
| تست Widget روی Android / iOS / Desktop | — | **اجرا نشده**: نیازمند تعامل انسانی با Telegram Client؛ چک‌لیست در `MAINNET_TESTING.md` |
| تست پرداخت واقعی Mainnet | — | **اجرا نشده**: نیازمند کیف پول واقعی و تأیید مدیر؛ `mainnet-verify.yml` |

> هیچ تست شبیه‌سازی‌شده‌ای به‌جای تست واقعی معرفی نشده است. تست‌های «SIMULATED» با Provider و تلگرام جعلی و
> قطعی اجرا می‌شوند. این تست‌ها **منطق** را ثابت می‌کنند، نه سازگاری با سرویس‌های واقعی.

## پوشش الزامات خواسته‌شده
| الزام | تست‌ها |
|---|---|
| State Machine پرداخت | `StateMachineTests.*`، سناریوهای `EngineScenarios` |
| Idempotency | `test_redelivered_sent_transaction_is_idempotent`، `test_redelivered_update_processed_once`، `test_scanner_rerun_no_double_record`، `PgConstraintTests.test_msg_hash_unique_and_idempotent` |
| پرداخت‌های همزمان | `test_concurrent_payments_same_address` (۳۰ پرداخت همزمان به یک آدرس)، `test_concurrent_job_claims_are_exclusive`، `test_one_open_intent_per_link_under_race` (PG) |
| Duplicate | `test_duplicate_second_payment_not_recredited`، `test_decision_duplicate` |
| Timeout | `test_no_new_attempt_until_chain_checked`، `test_expiry_requires_chain_check`، `test_pending_report_blocks_expiry`، `test_late_payment_after_expiry_is_reviewed_not_lost` |
| Bounce | `test_bounced`، ماتریس `test_outcomes_matrix`، `test_bounce_phase_detected` |
| خطاهای Provider | `test_provider_outage_then_recovery`، `PoolTests.*`، `test_error_mapping` |
| اعتبارسنجی دادهٔ Widget | `test_widget_query_from_other_user_rejected`، `test_foreign_user_cannot_use_intent`، `WidgetTests.*`، `SignVerifyTests.*`، `WebhookTests.*` |
| msg_hash ≠ tx_hash | `test_msg_hash_is_not_tx_hash`، و در رسید `assertNotIn(mh, body)` |
| گم‌نشدن تراکنش (v1.0.1) | `DeferredMatchScenarios.*`: پرداخت دوم هنگام انتظار Widget، Widget + پرداخت خارجی (Duplicate)، دادهٔ ناقص Provider، گزارش گیرکرده، قطع Provider و Recheck |
| عدم انتساب با مبلغ و زمان | `test_same_amount_and_time_never_attributed`، `test_tracking_code_paid_to_other_recipient_not_attributed`، `test_wrong_destination_not_attributed` |
| Token رمزشده و حذف از چت | `test_admin_provider_token_encrypted_and_message_deleted`، `CryptoTests.*` |

## مشکلات یافته‌شده و رفع‌شده در طول تست
1. **Redaction:** Bot Token داخل URL حذف نمی‌شد. Regex اصلاح شد (`RedactTests`).
2. **State Machine:** پرداخت از Tonkeeper بدون باز کردن Widget (وضعیت `created`) قابل انتقال به `manual_review` نبود و
   شواهد ثبت نمی‌شد. انتقال‌های لازم اضافه شد (`test_comment_only_*`).
3. **Scanner (در بازبینی کد):** منطق `for/else` در Cursor ممکن بود `scanned_until` را زودتر از موعد جلو ببرد.
   پیش از اجرای تست‌ها بازنویسی شد و رفتار درست آن با `TimeoutScenarios` پوشش داده شد.

### یافته‌های بازبینی کد هستهٔ پرداخت (نسخهٔ 1.0.1)
هر سه مورد ابتدا روی کد 1.0.0 با سناریوی شبیه‌سازی‌شده **بازتولید** شدند و سپس رفع شدند:
4. **پرداخت دوم هنگام انتظار تأیید Widget گم می‌شد:** Scanner آن را کنار می‌گذاشت و Cursor از آن رد می‌شد. نتیجه در 1.0.0:
   سفارش «منقضی» می‌شد یا پرداخت تکراری ثبت نمی‌شد. اکنون تراکنش با یک Job ماندگار (`match_tx`) دوباره خوانده می‌شود و
   ثبت، تکراری یا بررسی دستی می‌شود؛ تا تسویهٔ آن سفارش منقضی نمی‌شود.
5. **دادهٔ ناقص Provider باعث حذف دائمی تراکنش می‌شد:** اکنون همان Job دوباره می‌خواند و اگر داده پس از
   `INCOMPLETE_DATA_REVIEW_SECONDS` همچنان ناقص بماند، شواهد ثبت و سفارش به بررسی دستی می‌رود (بدون تأیید).
6. **گزارش Widget حل‌نشدنی بی‌پایان تکرار می‌شد:** پس از `REPORT_REVIEW_AFTER_SECONDS` به بررسی دستی و هشدار مدیر می‌رود.
   Recheck مدیر پنجرهٔ زمانی تازه‌ای می‌دهد (این مورد هنگام نوشتن تست قطع Provider پیدا شد).

### رفع خطرهای طراحی (نسخهٔ 1.0.2)
7. **نهایی‌بودن:** تراکنش فقط پس از ثبت دست‌کم یک بلوک Masterchain بعدی توسط همان Indexer نهایی است؛ head نامعلوم = غیرنهایی
   (`test_finality_requires_committed_head_margin`، `test_head_is_read_first_and_failure_fails_closed`، `test_transaction_at_indexer_head_waits_for_next_block`).
8. **تأخیر Indexer:** پوشش اسکن با زمان head همان Indexer جلو می‌رود؛ با Indexer عقب‌مانده نه انقضا رخ می‌دهد و نه تلاش جدید
   (`test_lagging_indexer_blocks_new_attempt_and_expiry`، `test_unavailable_head_never_advances_coverage`).
9. **پرداخت اضافه:** هشدار مدیر با مبلغ اضافه (`test_overpaid_alerts_admin_with_excess`، `test_decision_overpaid_alerts_admin`).
10. **`assert`ها:** همه از کد اجرایی حذف و با بررسی صریح جایگزین شدند.

## جزئیات اجرای این محیط
Log کامل: [`docs/test-logs/sandbox-unittest.log`](test-logs/sandbox-unittest.log)

### TON primitives (official docs.ton.org vectors)

| تست | نتیجه در این محیط |
|---|---|
| `AddressTests.test_checksum_and_format_errors` | ✅ موفق |
| `AddressTests.test_official_address_parses_and_roundtrips` | ✅ موفق |
| `AddressTests.test_same_address_across_forms` | ✅ موفق |
| `AddressTests.test_testnet_rejected_for_users` | ✅ موفق |
| `CellTests.test_empty_cell_hash_known_vector` | ✅ موفق |
| `CellTests.test_garbage_rejected` | ✅ موفق |
| `CellTests.test_official_boc_roundtrip_byte_exact` | ✅ موفق |
| `CellTests.test_tree_roundtrip_and_crc` | ✅ موفق |
| `CommentTests.test_roundtrip` | ✅ موفق |
| `CommentTests.test_snake_and_non_comment` | ✅ موفق |
| `CommentTests.test_too_long` | ✅ موفق |
| `SignDataTests.test_malformed` | ✅ موفق |
| `SignDataTests.test_stateinit_derivation` | ✅ موفق |
| `SignDataTests.test_tampered_payload_fails` | ✅ موفق |
| `SignDataTests.test_valid_signature` | ✅ موفق |
| `SignDataTests.test_wrong_key_domain_payload_time` | ✅ موفق |
| `UnitsAndHashes.test_amounts` | ✅ موفق |
| `UnitsAndHashes.test_hash_normalization` | ✅ موفق |

### Pure rules: verifier, decisions, state machine

| تست | نتیجه در این محیط |
|---|---|
| `StateMachineTests.test_all_states_have_entry` | ✅ موفق |
| `StateMachineTests.test_decision_comment_only` | ✅ موفق |
| `StateMachineTests.test_decision_duplicate` | ✅ موفق |
| `StateMachineTests.test_decision_never_pays_without_tx` | ✅ موفق |
| `StateMachineTests.test_decision_overpaid_alerts_admin` | ✅ موفق |
| `StateMachineTests.test_requires_tx_set` | ✅ موفق |
| `StateMachineTests.test_retry_never_changes_final_state` | ✅ موفق |
| `StateMachineTests.test_terminal_states_are_final` | ✅ موفق |
| `VerifierTests.test_comment_case_whitespace_tolerated` | ✅ موفق |
| `VerifierTests.test_consistency` | ✅ موفق |
| `VerifierTests.test_finality_requires_committed_head_margin` | ✅ موفق |
| `VerifierTests.test_outcomes_matrix` | ✅ موفق |
| `VerifierTests.test_sender_checks` | ✅ موفق |

### Payment engine scenarios — SIMULATED chain, MemoryStore

| تست | نتیجه در این محیط |
|---|---|
| `EngineScenarios.test_bounced` | ✅ موفق |
| `EngineScenarios.test_concurrent_payments_same_address` | ✅ موفق |
| `EngineScenarios.test_confirmed_widget_payment` | ✅ موفق |
| `EngineScenarios.test_duplicate_second_payment_not_recredited` | ✅ موفق |
| `EngineScenarios.test_failed_sender_tx` | ✅ موفق |
| `EngineScenarios.test_foreign_user_cannot_use_intent` | ✅ موفق |
| `EngineScenarios.test_msg_hash_is_not_tx_hash` | ✅ موفق |
| `EngineScenarios.test_not_final_keeps_pending` | ✅ موفق |
| `EngineScenarios.test_open_intent_reused` | ✅ موفق |
| `EngineScenarios.test_overpaid` | ✅ موفق |
| `EngineScenarios.test_provider_outage_then_recovery` | ✅ موفق |
| `EngineScenarios.test_redelivered_sent_transaction_is_idempotent` | ✅ موفق |
| `EngineScenarios.test_self_payment_rejected` | ✅ موفق |
| `EngineScenarios.test_underpaid` | ✅ موفق |
| `EngineScenarios.test_wrong_destination_not_attributed` | ✅ موفق |
| `ScannerScenarios.test_comment_only_auto_confirm_when_enabled_is_unproven` | ✅ موفق |
| `ScannerScenarios.test_comment_only_goes_to_manual_review_by_default` | ✅ موفق |
| `ScannerScenarios.test_payment_without_comment_is_anonymous` | ✅ موفق |
| `ScannerScenarios.test_same_amount_and_time_never_attributed` | ✅ موفق |
| `ScannerScenarios.test_scanner_rerun_no_double_record` | ✅ موفق |
| `ScannerScenarios.test_scanner_then_widget_upgrades_identity` | ✅ موفق |
| `ScannerScenarios.test_tracking_code_paid_to_other_recipient_not_attributed` | ✅ موفق |
| `TimeoutScenarios.test_expiry_requires_chain_check` | ✅ موفق |
| `TimeoutScenarios.test_late_payment_after_expiry_is_reviewed_not_lost` | ✅ موفق |
| `TimeoutScenarios.test_no_new_attempt_until_chain_checked` | ✅ موفق |
| `TimeoutScenarios.test_pending_report_blocks_expiry` | ✅ موفق |

### v1.0.1 regression scenarios (review findings) — SIMULATED chain, MemoryStore

| تست | نتیجه در این محیط |
|---|---|
| `DeferredMatchScenarios.test_external_payment_while_widget_report_pending_is_not_lost` | ✅ موفق |
| `DeferredMatchScenarios.test_incomplete_provider_data_is_reread_not_dropped` | ✅ موفق |
| `DeferredMatchScenarios.test_persistently_incomplete_data_goes_to_review_with_evidence` | ✅ موفق |
| `DeferredMatchScenarios.test_provider_outage_escalates_but_never_credits` | ✅ موفق |
| `DeferredMatchScenarios.test_scanner_first_widget_payment_stays_attested` | ✅ موفق |
| `DeferredMatchScenarios.test_stuck_widget_report_escalates_to_manual_review` | ✅ موفق |
| `DeferredMatchScenarios.test_widget_and_external_payment_records_duplicate` | ✅ موفق |

### v1.0.2 finality and indexer-lag scenarios — SIMULATED indexer, MemoryStore

| تست | نتیجه در این محیط |
|---|---|
| `IndexerLagAndFinalityScenarios.test_lagging_indexer_blocks_new_attempt_and_expiry` | ✅ موفق |
| `IndexerLagAndFinalityScenarios.test_overpaid_alerts_admin_with_excess` | ✅ موفق |
| `IndexerLagAndFinalityScenarios.test_transaction_at_indexer_head_waits_for_next_block` | ✅ موفق |
| `IndexerLagAndFinalityScenarios.test_unavailable_head_never_advances_coverage` | ✅ موفق |

### Security, configuration, backup format

| تست | نتیجه در این محیط |
|---|---|
| `BackupFormatTests.test_roundtrip` | ✅ موفق |
| `BackupFormatTests.test_short_passphrase` | ✅ موفق |
| `BackupFormatTests.test_wrong_passphrase_tamper_truncate` | ✅ موفق |
| `ConfigTests.test_rejections` | ✅ موفق |
| `ConfigTests.test_valid` | ✅ موفق |
| `ConfigTests.test_webhook_ok` | ✅ موفق |
| `CryptoTests.test_bad_master_key` | ✅ موفق |
| `CryptoTests.test_mask` | ✅ موفق |
| `CryptoTests.test_rotation_old_keys` | ✅ موفق |
| `CryptoTests.test_roundtrip_and_context_binding` | ✅ موفق |
| `CryptoTests.test_tamper_and_wrong_key` | ✅ موفق |
| `RateLimitTests.test_bucket` | ✅ موفق |
| `RedactTests.test_bot_token_and_registered_secret` | ✅ موفق |
| `RedactTests.test_header_patterns` | ✅ موفق |
| `RedactTests.test_logging_filter` | ✅ موفق |

### Providers (HTTP mocked) and widgets

| تست | نتیجه در این محیط |
|---|---|
| `PoolTests.test_all_down_raises_and_circuit_opens` | ✅ موفق |
| `PoolTests.test_failover_to_fallback` | ✅ موفق |
| `PoolTests.test_finality_capable_filter` | ✅ موفق |
| `ToncenterHttpTests.test_error_mapping` | ✅ موفق |
| `ToncenterHttpTests.test_get_public_key` | ✅ موفق |
| `ToncenterHttpTests.test_head_is_read_first_and_failure_fails_closed` | ✅ موفق |
| `ToncenterHttpTests.test_requests_and_auth_header` | ✅ موفق |
| `ToncenterParseTests.test_bounce_phase_detected` | ✅ موفق |
| `ToncenterParseTests.test_missing_fields_fail_closed` | ✅ موفق |
| `ToncenterParseTests.test_numeric_finality_enforced_only_when_calibrated` | ✅ موفق |
| `ToncenterParseTests.test_parse` | ✅ موفق |
| `WidgetTests.test_answer_and_chat_data_limits` | ✅ موفق |
| `WidgetTests.test_profile_rules` | ✅ موفق |
| `WidgetTests.test_size_limits` | ✅ موفق |

### Bot flows with a fake Telegram API

| تست | نتیجه در این محیط |
|---|---|
| `AdminTests.test_admin_approve_requires_matched_tx` | ✅ موفق |
| `AdminTests.test_admin_provider_token_encrypted_and_message_deleted` | ✅ موفق |
| `AdminTests.test_admin_search_and_export` | ✅ موفق |
| `AdminTests.test_non_admin_denied_and_audited` | ✅ موفق |
| `PaymentFlowTests.test_full_widget_payment_with_receipts` | ✅ موفق |
| `PaymentFlowTests.test_invalid_amount_and_address` | ✅ موفق |
| `PaymentFlowTests.test_manual_wallet_is_unverified_and_never_proven` | ✅ موفق |
| `PaymentFlowTests.test_recipient_blocked_bot_is_recorded` | ✅ موفق |
| `PaymentFlowTests.test_redelivered_update_processed_once` | ✅ موفق |
| `PaymentFlowTests.test_widget_query_from_other_user_rejected` | ✅ موفق |
| `SignVerifyTests.test_missing_state_init_rejected` | ✅ موفق |
| `SignVerifyTests.test_other_users_challenge_rejected` | ✅ موفق |
| `SignVerifyTests.test_replay_rejected` | ✅ موفق |
| `SignVerifyTests.test_valid_signature_verifies_wallet` | ✅ موفق |
| `SignVerifyTests.test_wrong_domain_rejected` | ✅ موفق |
| `SignVerifyTests.test_wrong_key_in_query_rejected` | ✅ موفق |
| `WebhookTests.test_secret_and_failure_codes` | ✅ موفق |

### PostgreSQL integration (CI only)

| تست | نتیجه در این محیط |
|---|---|
| `PgConstraintTests.test_audit_log_is_append_only` | ⏭ رد شد (نیازمند PostgreSQL؛ در CI اجرا می‌شود) |
| `PgConstraintTests.test_concurrent_job_claims_are_exclusive` | ⏭ رد شد (نیازمند PostgreSQL؛ در CI اجرا می‌شود) |
| `PgConstraintTests.test_confirmed_without_tx_violates_check` | ⏭ رد شد (نیازمند PostgreSQL؛ در CI اجرا می‌شود) |
| `PgConstraintTests.test_enqueue_dedup` | ⏭ رد شد (نیازمند PostgreSQL؛ در CI اجرا می‌شود) |
| `PgConstraintTests.test_migrations_idempotent` | ⏭ رد شد (نیازمند PostgreSQL؛ در CI اجرا می‌شود) |
| `PgConstraintTests.test_msg_hash_unique_and_idempotent` | ⏭ رد شد (نیازمند PostgreSQL؛ در CI اجرا می‌شود) |
| `PgConstraintTests.test_one_open_intent_per_link_under_race` | ⏭ رد شد (نیازمند PostgreSQL؛ در CI اجرا می‌شود) |

## تست‌های دستی (پس از اجرا توسط شما تکمیل شود)
| # | سناریو (MAINNET_TESTING.md) | دستگاه | نسخهٔ تلگرام | تاریخ | tx_hash | نتیجه |
|---|---|---|---|---|---|---|
| 3-4 | پرداخت Widget | | | | | ⏳ انجام‌نشده |
| 10 | signData | | | | | ⏳ انجام‌نشده |
