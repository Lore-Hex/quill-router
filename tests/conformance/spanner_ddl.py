"""Fresh-install production GoogleSQL, generated from deployment scripts.

Regenerate: python -m tests.conformance.spanner_schema_source
Do not remove emulator-incompatible DDL; provisioning must report it.
"""

SOURCE_DIGESTS = {'ops/welcome/infra/welcome.sql': '6b359f6d2c142b4984dc8d18ced4fe75c4c5f6ac6fa4bb2590208298c7445402',
 'scripts/deploy/infra.sh': '8fa8fd928a979facb20c9f3eb737c7c408452bc9ebc747b45f3fbe98229fceb8',
 'scripts/deploy/migrate_analytics_outbox.sh': 'ae244118bf4d3266e286e663f99e4907289be8e24dea76d05f4bc0814fd4167a',
 'scripts/deploy/migrate_async_settle_admission.sh': '1fac3e0df16cfa720f4d385a4018e2b350c08a346d4951cf53ca6d8e863aeb1b',
 'scripts/deploy/migrate_async_settle_drain_health.sh': '588828c2e795532cf485fd3c771bf524a133015d57e0bdfad0d3208fc62bfb61',
 'scripts/deploy/migrate_clickhouse_node_role.sh': 'f99add3916f65e14ba3d61fb02c027553a8ba1bbb9319ca744d9ae5894006254',
 'scripts/deploy/migrate_entity_ttl.sh': 'ad4f59b3608ff39a158244b71405ed427b5e47542665afb85370afd2cbebaa9f',
 'scripts/deploy/migrate_fastpath.sh': 'c79dc0518d2a6280db0495d36e0ad42f0c8f5858bbcefa85e0a9879b1c26f910',
 'scripts/deploy/migrate_gateway_request_index.sh': '5b9a4b18007649f3108214ab2274d216b989909a5098cf38944cad7c7ad480f2',
 'scripts/deploy/migrate_generation_records.sh': '0d192b0284eb7d1e9078572d4a2caf69429acc2c58a12d27bac8db84326b065c',
 'scripts/deploy/migrate_money_primitives.sh': 'a35e4012706fa88f48be8f8d6b5abc7a3f828d36bceea59191784b58007d7e41',
 'scripts/deploy/migrate_operational_analytics_outbox.sh': 'ff4a7d8cdcfcf616065bec75a2da5927534ebde9d57e63c47c636227d78e4970',
 'scripts/deploy/migrate_operational_outbox_heartbeat.sh': '86e3386063e494e0fd1ddfeeceec5d9ada4de38af675b8715906203959f30406',
 'scripts/deploy/migrate_receipt_key_versions.sh': '37c46050906d7f5fe50bc45e732ec1ba99059b916efc659aef1bb6882d437ef6',
 'scripts/deploy/migrate_request_retention.sh': '6817965c0ae1c836553aa4e94124d13e6d3cd98bf891fa11948ed5a0d156f510',
 'scripts/deploy/migrate_speculation_shadow.sh': 'defd388fd3d507e1c8c7b1faf3059dd09df819a114ccccbb18fb6b978c1ba7e6',
 'scripts/deploy/migrate_spend_lease.sh': 'bd00812f7083a2c53f1650a7fcf808907b95c294ac32dd931acdf4f5856b8cda',
 'scripts/deploy/migrate_trust_reconciliation.sh': '7864237a2a0a187f5db14da4812e96481f105b28c4737bc2cfc83b481321140c',
 'scripts/deploy/migrate_typed_counters.sh': '63f913f5b36d604bcc83fbd833d6e37c0d8ab156244c5f35f8a0481251201223',
 'scripts/deploy/retire_generation_time_index.sh': 'ab71f4faf1c2f90d0efdc850c6712586033c48cd3a20a6a2e3ece721bf090f9e',
 'scripts/deploy/retire_settle_outbox_hot_index.sh': 'ce6bac93d3c5442eccfe88aa74eeff151033905161b2d6c87489b4ec9c08cd45'}

DDL = ('CREATE TABLE tr_entities (kind STRING(64) NOT NULL, id STRING(512) NOT NULL, body '
 'STRING(MAX) NOT NULL, updated_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true)) '
 'PRIMARY KEY (kind, id)',
 'CREATE TABLE tr_analytics_outbox ( shard INT64 NOT NULL, commit_ts TIMESTAMP NOT NULL '
 'OPTIONS (allow_commit_timestamp=true), event_id STRING(128) NOT NULL, payload STRING(MAX) '
 'NOT NULL, ) PRIMARY KEY (shard, commit_ts, event_id), ROW DELETION POLICY '
 '(OLDER_THAN(commit_ts, INTERVAL 7 DAY))',
 'CREATE TABLE tr_lease ( workspace_id STRING(64) NOT NULL, lease_id STRING(32) NOT NULL, '
 'region STRING(32) NOT NULL, workspace_shard INT64 NOT NULL, owner_node STRING(128) NOT NULL, '
 'owner_epoch INT64 NOT NULL, state STRING(16) NOT NULL, granted INT64 NOT NULL, allocation '
 'INT64 NOT NULL, consumed INT64 NOT NULL DEFAULT (0), shortfall_total INT64 NOT NULL DEFAULT '
 '(0), door_raised INT64 NOT NULL DEFAULT (0), returned INT64 NOT NULL DEFAULT (0), '
 'fault_usage INT64 NOT NULL DEFAULT (0), expiry TIMESTAMP NOT NULL, revoked BOOL NOT NULL '
 'DEFAULT (FALSE), revoked_at TIMESTAMP, key_status_version INT64 NOT NULL, commit_version '
 'INT64 NOT NULL DEFAULT (0), applied_seq INT64 NOT NULL DEFAULT (0), last_tick INT64 NOT NULL '
 'DEFAULT (0), audit_osum INT64 NOT NULL DEFAULT (0), holds_listed_seq INT64, audit_fault_seq '
 'INT64, gap_seq INT64, fence_time TIMESTAMP, boundary_seq INT64, boundary_publish_time '
 'TIMESTAMP, drained_by STRING(16), closed_at TIMESTAMP, close_kind STRING(16), retire_at '
 "TIMESTAMP, CONSTRAINT tr_lease_state CHECK (state IN ('open', 'draining', 'closed')), "
 "CONSTRAINT tr_lease_kinds CHECK ((close_kind IS NULL OR close_kind IN ('auditor', "
 "'operator')) AND (drained_by IS NULL OR drained_by IN ('owner', 'auditor'))), CONSTRAINT "
 "tr_lease_fence CHECK (state = 'open' OR (fence_time IS NOT NULL AND drained_by IS NOT "
 'NULL)), CONSTRAINT tr_lease_fence_after CHECK (fence_time IS NULL OR fence_time >= expiry), '
 'CONSTRAINT tr_lease_boundary CHECK ((boundary_seq IS NULL) = (boundary_publish_time IS NULL) '
 "AND (boundary_seq IS NULL OR state != 'open')), CONSTRAINT tr_lease_closed CHECK ((state = "
 "'closed') = (closed_at IS NOT NULL) AND (closed_at IS NULL) = (close_kind IS NULL)), "
 'CONSTRAINT tr_lease_room CHECK (consumed >= 0 AND consumed <= allocation), CONSTRAINT '
 'tr_lease_accounted CHECK (allocation = granted + shortfall_total + door_raised - returned '
 'AND shortfall_total >= 0 AND door_raised >= 0 AND returned >= 0 AND fault_usage >= 0), ) '
 'PRIMARY KEY (workspace_id, lease_id), ROW DELETION POLICY (OLDER_THAN(retire_at, INTERVAL 7 '
 'DAY))',
 'CREATE TABLE tr_lease_donor ( workspace_id STRING(64) NOT NULL, lease_id STRING(32) NOT '
 'NULL, credit_shard INT64 NOT NULL, allocation INT64 NOT NULL, consumed INT64 NOT NULL '
 'DEFAULT (0), CONSTRAINT tr_lease_donor_room CHECK (consumed >= 0 AND consumed <= '
 'allocation), ) PRIMARY KEY (workspace_id, lease_id, credit_shard), INTERLEAVE IN PARENT '
 'tr_lease ON DELETE CASCADE',
 'CREATE TABLE tr_lease_hold ( workspace_id STRING(64) NOT NULL, lease_id STRING(32) NOT NULL, '
 'authorization_id STRING(64) NOT NULL, estimate INT64 NOT NULL, deadline TIMESTAMP NOT NULL, '
 'listed BOOL NOT NULL DEFAULT (FALSE), snapshot_seq INT64, snapshot_hash BYTES(32), '
 'snapshot_usage BYTES(MAX), running_charge INT64, snapshot_owner_seq INT64, reap_basis '
 'BYTES(MAX), boot_binding BYTES(MAX), CONSTRAINT tr_lease_hold_snapshot CHECK ((snapshot_seq '
 'IS NULL) = (running_charge IS NULL)), ) PRIMARY KEY (workspace_id, lease_id, '
 'authorization_id), INTERLEAVE IN PARENT tr_lease ON DELETE CASCADE',
 'CREATE TABLE tr_lease_handoff ( workspace_id STRING(64) NOT NULL, lease_id STRING(32) NOT '
 'NULL, chunk_seq INT64 NOT NULL, holds BYTES(MAX) NOT NULL, ) PRIMARY KEY (workspace_id, '
 'lease_id, chunk_seq), INTERLEAVE IN PARENT tr_lease ON DELETE CASCADE',
 'CREATE TABLE tr_lease_winners ( workspace_id STRING(64) NOT NULL, lease_id STRING(32) NOT '
 'NULL, commit_version INT64 NOT NULL, pack BYTES(MAX) NOT NULL, winner_count INT64 NOT NULL, '
 'work_done_at TIMESTAMP, ) PRIMARY KEY (workspace_id, lease_id, commit_version), INTERLEAVE '
 'IN PARENT tr_lease ON DELETE CASCADE',
 'CREATE TABLE tr_lease_drain ( workspace_id STRING(64) NOT NULL, lease_id STRING(32) NOT '
 'NULL, authorization_id STRING(64) NOT NULL, record_id STRING(64) NOT NULL, kind STRING(16) '
 'NOT NULL, charge INT64 NOT NULL, estimate INT64 NOT NULL, door_raise INT64 NOT NULL DEFAULT '
 '(0), record_digest BYTES(32), money BYTES(MAX) NOT NULL, snapshot_owner_seq INT64, cause '
 'STRING(160) NOT NULL, commit_ts TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true), '
 "CONSTRAINT tr_lease_drain_kind CHECK (kind IN ('settle', 'refund', 'reap')), ) PRIMARY KEY "
 '(workspace_id, lease_id, authorization_id, record_id), INTERLEAVE IN PARENT tr_lease ON '
 'DELETE CASCADE',
 'CREATE TABLE tr_lease_record ( authorization_id STRING(64) NOT NULL, kind STRING(16) NOT '
 'NULL, workspace_id STRING(64) NOT NULL, lease_id STRING(32) NOT NULL, outcome STRING(16) NOT '
 'NULL, cost INT64, winner_digest BYTES(32), boot_binding BYTES(MAX), body BYTES(MAX) NOT '
 "NULL, CONSTRAINT tr_lease_record_kind CHECK (kind IN ('generation', 'activity', "
 "'disposition')), CONSTRAINT tr_lease_record_outcome CHECK (outcome IN ('settled', "
 "'refunded', 'reaped_snapshot', 'released')), ) PRIMARY KEY (authorization_id, kind)",
 'CREATE TABLE tr_lease_staged ( authorization_id STRING(64) NOT NULL, record_digest BYTES(32) '
 'NOT NULL, workspace_id STRING(64) NOT NULL, lease_id STRING(32) NOT NULL, body BYTES(MAX) '
 'NOT NULL, message_id STRING(128) NOT NULL, publish_time TIMESTAMP NOT NULL, ) PRIMARY KEY '
 '(authorization_id, record_digest)',
 'CREATE TABLE tr_lease_quarantine ( authorization_id STRING(64) NOT NULL, workspace_id '
 'STRING(64) NOT NULL, lease_id STRING(32) NOT NULL, reason STRING(32) NOT NULL, winner '
 'BYTES(MAX) NOT NULL, record BYTES(MAX), searched_to STRING(1024), quarantined_at TIMESTAMP '
 'NOT NULL OPTIONS (allow_commit_timestamp=true), ) PRIMARY KEY (authorization_id)',
 'CREATE TABLE tr_settle_followup ( workspace_id STRING(64) NOT NULL, key_hash STRING(64) NOT '
 'NULL, spend_window STRING(8) NOT NULL, window_start TIMESTAMP NOT NULL, generation INT64 NOT '
 'NULL, due_at TIMESTAMP, pending_since TIMESTAMP, claim_id STRING(32), claimed_until '
 'TIMESTAMP, refill_generation INT64, model STRING(200), provider STRING(100), called_at '
 'TIMESTAMP, total INT64, alerted BOOL NOT NULL DEFAULT (FALSE), expires_at TIMESTAMP AS ( '
 "IF(key_hash = '' OR due_at IS NOT NULL OR window_start >= TIMESTAMP '9999-01-01 "
 "00:00:00+00', NULL, TIMESTAMP_ADD(window_start, INTERVAL 40 DAY)) ) STORED, due_shard INT64 "
 "NOT NULL AS ( MOD(MOD(FARM_FINGERPRINT(CONCAT(workspace_id, '#', key_hash)), 16) + 16, 16) ) "
 "STORED, CONSTRAINT tr_settle_followup_kind CHECK ((key_hash = '') = (spend_window = '') AND "
 "spend_window IN ('', 'daily', 'weekly', 'monthly') AND (key_hash = '') = (total IS NULL)), ) "
 'PRIMARY KEY (workspace_id, key_hash, spend_window, window_start), ROW DELETION POLICY '
 '(OLDER_THAN(expires_at, INTERVAL 0 DAY))',
 'CREATE TABLE tr_fastpath_workspace ( workspace_id STRING(64) NOT NULL, enabled BOOL NOT '
 'NULL, changed_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true), ) PRIMARY KEY '
 '(workspace_id)',
 'CREATE TABLE tr_fastpath_member ( address STRING(256) NOT NULL, epoch INT64 NOT NULL, roles '
 'ARRAY<STRING(16)> NOT NULL, state STRING(16) NOT NULL, started_at TIMESTAMP NOT NULL OPTIONS '
 '(allow_commit_timestamp=true), heartbeat_at TIMESTAMP NOT NULL OPTIONS '
 '(allow_commit_timestamp=true), CONSTRAINT tr_fastpath_member_state CHECK (state IN '
 "('serving', 'leaving', 'withdrawn')), ) PRIMARY KEY (address)",
 'CREATE TABLE tr_fastpath_edge_decide ( workspace_id STRING(64) NOT NULL, cloud STRING(16) '
 'NOT NULL, region STRING(32) NOT NULL, decide BOOL NOT NULL, changed_at TIMESTAMP NOT NULL '
 'OPTIONS (allow_commit_timestamp=true), ) PRIMARY KEY (workspace_id, cloud, region)',
 'CREATE TABLE tr_fastpath_workspace_hold ( workspace_id STRING(64) NOT NULL, reason '
 'STRING(16) NOT NULL, detail STRING(MAX), held_at TIMESTAMP NOT NULL OPTIONS '
 '(allow_commit_timestamp=true), CONSTRAINT tr_fastpath_workspace_hold_reason CHECK (reason IN '
 "('operator', 'watch', 'backfill', 'paused', 'kill', 'pause', 'armed')), CONSTRAINT "
 "tr_fastpath_workspace_hold_rows CHECK ((workspace_id = '*') = (reason = 'kill') AND "
 "(workspace_id = '#pause') = (reason = 'pause') AND (workspace_id = '#armed') = (reason = "
 "'armed')), ) PRIMARY KEY (workspace_id)",
 'CREATE TABLE tr_fastpath_kill ( kill_at TIMESTAMP NOT NULL OPTIONS '
 '(allow_commit_timestamp=true), ) PRIMARY KEY (kill_at)',
 'CREATE TABLE tr_generation ( generation_id STRING(128) NOT NULL, workspace_id STRING(64) NOT '
 'NULL, key_hash STRING(128) NOT NULL, created_at TIMESTAMP NOT NULL, terminal_at TIMESTAMP '
 'NOT NULL, payload STRING(MAX) NOT NULL, end_shard INT64 AS '
 '(MOD(MOD(FARM_FINGERPRINT(generation_id), 16) + 16, 16)), ) PRIMARY KEY (generation_id), ROW '
 'DELETION POLICY (OLDER_THAN(terminal_at, INTERVAL 30 DAY))',
 'CREATE TABLE tr_earnings_balance ( user_id STRING(64) NOT NULL, shard INT64 NOT NULL DEFAULT '
 '(0), total_earned INT64 NOT NULL DEFAULT (0), total_transferred INT64 NOT NULL DEFAULT (0), '
 'updated_at TIMESTAMP OPTIONS (allow_commit_timestamp=true), ) PRIMARY KEY (user_id, shard)',
 'CREATE TABLE tr_credit_movement ( account_id STRING(80) NOT NULL, movement_id STRING(160) '
 'NOT NULL, kind STRING(40) NOT NULL, amount_microdollars INT64 NOT NULL, '
 'counterparty_account_id STRING(80), custom_model_id STRING(96), authorization_id STRING(64), '
 'created_at TIMESTAMP NOT NULL, ) PRIMARY KEY (account_id, movement_id), ROW DELETION POLICY '
 '(OLDER_THAN(created_at, INTERVAL 400 DAY))',
 'CREATE TABLE tr_user_lifetime_topup ( user_id STRING(64) NOT NULL, total_microdollars INT64 '
 'NOT NULL DEFAULT (0), updated_at TIMESTAMP OPTIONS (allow_commit_timestamp=true), ) PRIMARY '
 'KEY (user_id)',
 'CREATE TABLE tr_operational_analytics_outbox ( shard INT64 NOT NULL, commit_ts TIMESTAMP NOT '
 'NULL OPTIONS (allow_commit_timestamp=true), event_kind STRING(32) NOT NULL, event_id '
 'STRING(128) NOT NULL, payload STRING(MAX) NOT NULL, ) PRIMARY KEY (shard, commit_ts, '
 'event_kind, event_id), ROW DELETION POLICY (OLDER_THAN(commit_ts, INTERVAL 30 DAY))',
 'CREATE TABLE tr_operational_outbox_heartbeat ( id STRING(64) NOT NULL, body STRING(MAX) NOT '
 'NULL, updated_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true), ) PRIMARY KEY '
 '(id)',
 'CREATE TABLE tr_gateway_authorization ( authorization_id STRING(64) NOT NULL, workspace_id '
 'STRING(64) NOT NULL, key_hash STRING(64) NOT NULL, reservation_id STRING(64), model_id '
 'STRING(256) NOT NULL, provider STRING(64) NOT NULL, usage_type STRING(16) NOT NULL, '
 'estimated_microdollars INT64 NOT NULL, settled BOOL NOT NULL DEFAULT (false), created_at '
 'TIMESTAMP NOT NULL, terminal_at TIMESTAMP, payload STRING(MAX) ) PRIMARY KEY '
 '(authorization_id)',
 'CREATE TABLE tr_stage_d_policy_watermark ( plane STRING(16) NOT NULL, highest_sequence INT64 '
 'NOT NULL, updated_at TIMESTAMP ) PRIMARY KEY (plane)',
 'CREATE TABLE tr_speculation_shadow_event ( plane STRING(32) NOT NULL, producer_incarnation '
 'STRING(128) NOT NULL, sequence INT64 NOT NULL, body STRING(MAX) NOT NULL, updated_at '
 'TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true) ) PRIMARY KEY (plane, '
 'producer_incarnation, sequence)',
 'CREATE TABLE tr_speculation_shadow_success ( plane STRING(32) NOT NULL, identity STRING(128) '
 'NOT NULL, body STRING(MAX) NOT NULL, updated_at TIMESTAMP NOT NULL OPTIONS '
 '(allow_commit_timestamp=true) ) PRIMARY KEY (plane, identity)',
 'CREATE TABLE tr_speculation_shadow_scope ( plane STRING(32) NOT NULL, identity STRING(128) '
 'NOT NULL, body STRING(MAX) NOT NULL, updated_at TIMESTAMP NOT NULL OPTIONS '
 '(allow_commit_timestamp=true) ) PRIMARY KEY (plane, identity)',
 'CREATE TABLE tr_speculation_shadow_producer ( plane STRING(32) NOT NULL, identity '
 'STRING(128) NOT NULL, body STRING(MAX) NOT NULL, updated_at TIMESTAMP NOT NULL OPTIONS '
 '(allow_commit_timestamp=true) ) PRIMARY KEY (plane, identity)',
 'CREATE TABLE tr_speculation_shadow_paid ( plane STRING(32) NOT NULL, identity STRING(128) '
 'NOT NULL, body STRING(MAX) NOT NULL, updated_at TIMESTAMP NOT NULL OPTIONS '
 '(allow_commit_timestamp=true) ) PRIMARY KEY (plane, identity)',
 'CREATE TABLE tr_speculation_shadow_route ( plane STRING(32) NOT NULL, identity STRING(128) '
 'NOT NULL, body STRING(MAX) NOT NULL, updated_at TIMESTAMP NOT NULL OPTIONS '
 '(allow_commit_timestamp=true) ) PRIMARY KEY (plane, identity)',
 'CREATE TABLE tr_speculation_shadow_grant ( plane STRING(32) NOT NULL, identity STRING(128) '
 'NOT NULL, body STRING(MAX) NOT NULL, updated_at TIMESTAMP NOT NULL OPTIONS '
 '(allow_commit_timestamp=true) ) PRIMARY KEY (plane, identity)',
 'CREATE TABLE tr_speculation_shadow_exposure ( plane STRING(32) NOT NULL, identity '
 'STRING(128) NOT NULL, body STRING(MAX) NOT NULL, updated_at TIMESTAMP NOT NULL OPTIONS '
 '(allow_commit_timestamp=true) ) PRIMARY KEY (plane, identity)',
 'CREATE TABLE spend_lease_scope_arbitration ( scope_salt STRING(4) NOT NULL, '
 'idempotency_scope STRING(256) NOT NULL, registration_kind STRING(16) NOT NULL, '
 'authorization_id STRING(64), spend_lease_id STRING(64), spend_lease_gen INT64, '
 'spend_lease_allocated_micro INT64, provisional_id STRING(64), created_at TIMESTAMP NOT NULL, '
 'terminal_at TIMESTAMP, CONSTRAINT spend_lease_scope_arbitration_shape CHECK '
 "((registration_kind = 'BOUND' AND authorization_id IS NOT NULL AND spend_lease_id IS NOT "
 'NULL AND spend_lease_gen IS NOT NULL AND spend_lease_allocated_micro IS NOT NULL AND '
 "provisional_id IS NULL) OR (registration_kind = 'CLAIM' AND provisional_id IS NOT NULL AND "
 'authorization_id IS NULL AND spend_lease_id IS NULL AND spend_lease_gen IS NULL AND '
 'spend_lease_allocated_micro IS NULL AND terminal_at IS NOT NULL)), ) PRIMARY KEY '
 '(scope_salt, idempotency_scope), ROW DELETION POLICY (OLDER_THAN(terminal_at, INTERVAL 30 '
 'DAY))',
 'CREATE TABLE spend_lease_open ( lease_id STRING(64) NOT NULL, phase STRING(16) NOT NULL, gen '
 'INT64 NOT NULL, key_hash STRING(64) NOT NULL, boot_kid STRING(64) NOT NULL, cap_micro INT64 '
 'NOT NULL, skew_seconds INT64 NOT NULL, workspace_id STRING(64) NOT NULL, region STRING(32) '
 'NOT NULL, creating_authorization_id STRING(64) NOT NULL, idempotency_scope STRING(256) NOT '
 'NULL, expires_at TIMESTAMP NOT NULL, next_attempt_at TIMESTAMP, attempts INT64 NOT NULL '
 'DEFAULT (0), last_error STRING(MAX), dead BOOL NOT NULL DEFAULT (false), '
 'close_eligible_since TIMESTAMP, global_closed_at TIMESTAMP, local_closed_at TIMESTAMP, '
 'recovering_at TIMESTAMP OPTIONS (allow_commit_timestamp = true), created_at TIMESTAMP NOT '
 "NULL, CONSTRAINT spend_lease_open_phase CHECK (phase IN ('candidate', 'recovering', 'open', "
 "'done')), ) PRIMARY KEY (lease_id)",
 'CREATE TABLE tr_trust_backfill ( provider STRING(16) NOT NULL, account_id STRING(255) NOT '
 'NULL, environment STRING(32) NOT NULL, source STRING(64) NOT NULL, source_version STRING(64) '
 'NOT NULL, history_start TIMESTAMP NOT NULL, closed_through TIMESTAMP NOT NULL, '
 'consistency_delay_seconds INT64 NOT NULL, unmatched_count INT64 NOT NULL, '
 'semantic_mismatch_count INT64 NOT NULL, completed_at TIMESTAMP, CONSTRAINT '
 'tr_trust_backfill_counts CHECK ( consistency_delay_seconds >= 0 AND unmatched_count >= 0 AND '
 'semantic_mismatch_count >= 0 ), CONSTRAINT tr_trust_backfill_completion CHECK ( completed_at '
 'IS NULL OR (unmatched_count = 0 AND semantic_mismatch_count = 0) ), ) PRIMARY KEY (provider, '
 'account_id, environment, source, source_version)',
 'CREATE TABLE tr_credit_balance ( workspace_id STRING(64) NOT NULL, shard INT64 NOT NULL '
 'DEFAULT (0), total_credits INT64 NOT NULL DEFAULT (0), total_usage INT64 NOT NULL DEFAULT '
 '(0), reserved INT64 NOT NULL DEFAULT (0), trust_tier INT64 DEFAULT (0), trust_computed_at '
 'TIMESTAMP, trust_latched_at TIMESTAMP, trust_override_tier INT64, billing_pause_causes '
 'ARRAY<STRING(32)>, pause_epoch INT64 DEFAULT (0), trust_reconciled_through TIMESTAMP, '
 'in_debt BOOL DEFAULT (FALSE), source_updated_at TIMESTAMP OPTIONS '
 '(allow_commit_timestamp=true), updated_at TIMESTAMP OPTIONS (allow_commit_timestamp=true), ) '
 'PRIMARY KEY (workspace_id, shard)',
 'CREATE TABLE tr_key_limit ( key_hash STRING(64) NOT NULL, shard INT64 NOT NULL DEFAULT (0), '
 'limit_micro INT64, usage INT64 NOT NULL DEFAULT (0), byok_usage INT64 NOT NULL DEFAULT (0), '
 'reserved INT64 NOT NULL DEFAULT (0), include_byok BOOL NOT NULL DEFAULT (true), '
 'day_limit_micro INT64, week_limit_micro INT64, month_limit_micro INT64, day_usage INT64 NOT '
 'NULL DEFAULT (0), day_start TIMESTAMP, week_usage INT64 NOT NULL DEFAULT (0), week_start '
 'TIMESTAMP, month_usage INT64 NOT NULL DEFAULT (0), month_start TIMESTAMP, source_updated_at '
 'TIMESTAMP OPTIONS (allow_commit_timestamp=true), updated_at TIMESTAMP OPTIONS '
 '(allow_commit_timestamp=true), ) PRIMARY KEY (key_hash, shard)',
 'CREATE TABLE tr_reservation ( reservation_id STRING(64) NOT NULL, workspace_id STRING(64), '
 'key_hash STRING(64), ws_shard INT64, credit_shard INT64 NOT NULL DEFAULT (0), key_shard '
 'INT64, credit_reserved_micro INT64, key_reserved_micro INT64, actual_micro INT64, '
 'hold_usage_type STRING(16), settled_usage_type STRING(16), authorization_id STRING(64), '
 'settled BOOL NOT NULL DEFAULT (false), idempotency_scope STRING(256), '
 'idempotency_fingerprint STRING(64), created_at TIMESTAMP OPTIONS '
 '(allow_commit_timestamp=true), expires_at TIMESTAMP, terminal_at TIMESTAMP, open_shard INT64 '
 'AS (IF(settled, NULL, MOD(MOD(FARM_FINGERPRINT(reservation_id), 16) + 16, 16))), '
 'open_expires_at TIMESTAMP AS (IF(settled, NULL, COALESCE(expires_at, TIMESTAMP '
 "'9999-12-31T23:59:59.999999999Z'))), ) PRIMARY KEY (reservation_id)",
 'CREATE TABLE tr_trust_event ( workspace_id STRING(64) NOT NULL, event_id STRING(255) NOT '
 'NULL, kind STRING(16) NOT NULL, provider STRING(16) NOT NULL, amount_micro INT64, '
 'original_payment_ref STRING(255), adverse_ref STRING(255), occurred_at TIMESTAMP NOT NULL, '
 'recorded_at TIMESTAMP NOT NULL, payment_amount_micro INT64, currency STRING(8), '
 'credited_micro INT64, recovered_micro INT64, provider_subtype STRING(64), lifecycle_status '
 'STRING(32), cumulative_refunded INT64, recovery_target INT64, debit_status STRING(16), '
 'unrecovered_micro INT64, provider_ordering_watermark STRING(255), CONSTRAINT '
 "tr_trust_event_kind CHECK (kind IN ('payment','refund','dispute','abuse','grant')), "
 'CONSTRAINT tr_trust_event_provider CHECK (provider IN '
 "('stripe','paypal','adyen','x402','lightning','operator','system')), CONSTRAINT "
 'tr_trust_event_lifecycle CHECK (lifecycle_status IS NULL OR lifecycle_status IN '
 "('pending','succeeded','failed','reversed','won','lost','closed','terminal_by_horizon')), "
 'CONSTRAINT tr_trust_event_debit CHECK (debit_status IS NULL OR debit_status IN '
 "('debited','partial','unrecovered')), ) PRIMARY KEY (workspace_id, event_id)",
 'CREATE TABLE tr_trust_inbox ( provider STRING(16) NOT NULL, adverse_ref STRING(255) NOT '
 'NULL, payload STRING(MAX) NOT NULL, received_at TIMESTAMP NOT NULL, ) PRIMARY KEY (provider, '
 'adverse_ref)',
 'CREATE TABLE tr_owner_workspace ( owner_user_id STRING(64) NOT NULL, workspace_id STRING(64) '
 'NOT NULL, ) PRIMARY KEY (owner_user_id, workspace_id)',
 'CREATE TABLE tr_trust_override ( workspace_id STRING(64) NOT NULL, tier INT64 NOT NULL, '
 'identity_bypass BOOL NOT NULL, operator_identity STRING(255) NOT NULL, reason STRING(500) '
 'NOT NULL, set_at TIMESTAMP NOT NULL, CONSTRAINT tr_trust_override_tier CHECK (tier >= 0 AND '
 'tier <= 3), ) PRIMARY KEY (workspace_id)',
 'CREATE TABLE tr_trust_demotion_remainder ( owner_user_id STRING(64) NOT NULL, workspace_id '
 'STRING(64) NOT NULL, target_identity_ceiling INT64 NOT NULL, created_at TIMESTAMP NOT NULL, '
 'attempts INT64 NOT NULL DEFAULT (0), last_error STRING(MAX), ) PRIMARY KEY (owner_user_id, '
 'workspace_id)',
 'CREATE TABLE tr_settle_outbox ( authorization_id STRING(64) NOT NULL, intent_kind STRING(16) '
 'NOT NULL, settle_origin STRING(16) NOT NULL, reservation_id STRING(64), actual_cost_micro '
 'INT64 NOT NULL, selected_endpoint_id STRING(128), model_id STRING(128), selected_usage_type '
 "STRING(16), settle_body STRING(MAX), status STRING(24) NOT NULL DEFAULT ('pending'), "
 'attempts INT64 NOT NULL DEFAULT (0), last_error STRING(MAX), next_attempt_at TIMESTAMP, '
 'lease_owner STRING(64), leased_until TIMESTAMP, created_at TIMESTAMP, updated_at TIMESTAMP, '
 'terminal_at TIMESTAMP, auto_refill_workspace_id STRING(64), auto_refill_status STRING(24), '
 'auto_refill_attempts INT64 NOT NULL DEFAULT (0), auto_refill_last_error STRING(MAX), '
 'auto_refill_next_attempt_at TIMESTAMP, auto_refill_lease_owner STRING(64), '
 'auto_refill_leased_until TIMESTAMP, auto_refill_enqueued_at TIMESTAMP, '
 'auto_refill_updated_at TIMESTAMP, auto_refill_terminal_at TIMESTAMP, queue_shard INT64 NOT '
 "NULL AS ( MOD( MOD(FARM_FINGERPRINT(CONCAT(authorization_id, '#', intent_kind)), 16) + 16, "
 '16 ) ) STORED, ) PRIMARY KEY (authorization_id, intent_kind)',
 'ALTER TABLE tr_settle_outbox ADD COLUMN async_version INT64',
 'ALTER TABLE tr_settle_outbox ADD COLUMN workspace_id STRING(64)',
 'ALTER TABLE tr_settle_outbox ADD COLUMN snapshot_hash STRING(64)',
 'ALTER TABLE tr_settle_outbox ADD COLUMN payload_hash STRING(64)',
 "ALTER TABLE tr_settle_outbox ADD COLUMN unresolved_at TIMESTAMP AS (IF(status IN ('pending', "
 "'dead'), COALESCE(created_at, TIMESTAMP '1970-01-01T00:00:00Z'), NULL)) STORED",
 'ALTER TABLE tr_entities ADD COLUMN ephemeral_expires_at TIMESTAMP AS (CASE WHEN kind = '
 "'rate_limit' THEN SAFE.TIMESTAMP_SECONDS(SAFE_CAST(JSON_QUERY(body, '$.expires_at') AS "
 'INT64)) END) STORED',
 'ALTER TABLE tr_lease ADD COLUMN admit_floor TIMESTAMP',
 'ALTER TABLE tr_lease ADD COLUMN granted_at TIMESTAMP',
 'ALTER TABLE tr_lease_hold ADD COLUMN ceiling INT64',
 'ALTER TABLE tr_lease_drain ADD COLUMN origin STRING(32)',
 'ALTER TABLE tr_lease_drain ADD COLUMN publish_began TIMESTAMP',
 'ALTER TABLE tr_lease_drain ADD COLUMN publish_acked TIMESTAMP',
 'ALTER TABLE tr_lease_record ADD COLUMN written_at TIMESTAMP DEFAULT (CURRENT_TIMESTAMP())',
 'ALTER TABLE tr_lease_staged ADD COLUMN origins ARRAY<STRING(32)>',
 'ALTER TABLE tr_entities ADD COLUMN kid STRING(43)',
 'ALTER TABLE tr_entities ADD COLUMN att_sha256 STRING(43)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN spend_lease_id STRING(64)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN spend_lease_gen INT64',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN spend_lease_allocated_micro INT64',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN spend_lease_token STRING(MAX)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN spend_lease_status STRING(16)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN spend_lease_exp TIMESTAMP',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN idempotency_fingerprint STRING(64)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN finalization_outcome STRING(32)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN finalized_cost_microdollars INT64',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN spend_lease_admission_receipt STRING(MAX)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN spend_lease_receipt_hash STRING(64)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN started_at TIMESTAMP',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN heartbeat_seq INT64',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN heartbeat_at TIMESTAMP',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN heartbeat_hash STRING(64)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN selected_endpoint_id STRING(128)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN delivered_usage STRING(MAX)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN pricing_snapshot STRING(MAX)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN stage_d_boot_kid STRING(128)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN invocation_nonce STRING(64)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN gateway_request_id STRING(37)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN lease_id STRING(32)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN zero_reap_at TIMESTAMP OPTIONS '
 '(allow_commit_timestamp=true)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN finalized_generation_id STRING(128)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN lease_mark STRING(16)',
 'ALTER TABLE tr_gateway_authorization ADD COLUMN settle_origins ARRAY<STRING(32)>',
 'ALTER TABLE tr_lease ALTER COLUMN granted_at SET DEFAULT (CURRENT_TIMESTAMP())',
 'CREATE NULL_FILTERED INDEX tr_settle_outbox_workspace_status ON tr_settle_outbox '
 '(workspace_id, status) STORING (actual_cost_micro)',
 'CREATE NULL_FILTERED INDEX tr_settle_outbox_unresolved ON tr_settle_outbox (unresolved_at) '
 'STORING (actual_cost_micro, status)',
 'CREATE INDEX tr_lease_by_state ON tr_lease (state)',
 'CREATE INDEX tr_lease_by_owner ON tr_lease (owner_node, state)',
 'CREATE UNIQUE INDEX tr_lease_by_id ON tr_lease (lease_id)',
 'CREATE INDEX tr_lease_by_retirement ON tr_lease (state, retire_at)',
 'CREATE INDEX tr_lease_winners_by_work ON tr_lease_winners (work_done_at)',
 'CREATE INDEX tr_lease_drain_by_commit ON tr_lease_drain (workspace_id, lease_id, commit_ts, '
 'record_id) STORING (kind, charge, estimate, door_raise, record_digest, money, '
 'snapshot_owner_seq, cause), INTERLEAVE IN tr_lease',
 'CREATE INDEX tr_lease_staged_by_lease ON tr_lease_staged (workspace_id, lease_id)',
 'CREATE NULL_FILTERED INDEX tr_settle_followup_by_due ON tr_settle_followup (due_shard, '
 'due_at) STORING (claimed_until)',
 'CREATE NULL_FILTERED INDEX tr_gateway_authorization_by_trace_id ON tr_gateway_authorization '
 '(gateway_request_id)',
 'CREATE INDEX tr_generation_by_end ON tr_generation(end_shard, terminal_at DESC)',
 'CREATE INDEX tr_credit_movement_by_time ON tr_credit_movement (account_id, created_at DESC)',
 'CREATE NULL_FILTERED INDEX tr_receipt_key_versions ON tr_entities (kid, att_sha256)',
 'CREATE NULL_FILTERED INDEX tr_gateway_authorization_by_lease ON tr_gateway_authorization '
 '(lease_id, settled) STORING (created_at)',
 'CREATE NULL_FILTERED INDEX tr_gateway_authorization_by_zero_reap ON tr_gateway_authorization '
 '(zero_reap_at)',
 'CREATE NULL_FILTERED INDEX tr_gateway_authorization_by_mark ON tr_gateway_authorization '
 '(lease_mark, settled)',
 'CREATE NULL_FILTERED INDEX spend_lease_scope_arbitration_by_authorization ON '
 'spend_lease_scope_arbitration (authorization_id)',
 'CREATE NULL_FILTERED INDEX spend_lease_open_due ON spend_lease_open (next_attempt_at)',
 'CREATE UNIQUE NULL_FILTERED INDEX tr_reservation_by_idemp ON tr_reservation '
 '(idempotency_scope)',
 'CREATE INDEX tr_reservation_by_expiry ON tr_reservation (settled, expires_at)',
 'CREATE NULL_FILTERED INDEX tr_reservation_by_authorization ON tr_reservation '
 '(authorization_id)',
 'CREATE NULL_FILTERED INDEX tr_reservation_by_terminal ON tr_reservation (settled, '
 'terminal_at) STORING (hold_usage_type, actual_micro, credit_reserved_micro)',
 'CREATE NULL_FILTERED INDEX tr_reservation_open_by_expiry ON tr_reservation (open_shard, '
 'open_expires_at)',
 'CREATE UNIQUE NULL_FILTERED INDEX tr_trust_event_adverse_dedup ON tr_trust_event (provider, '
 'adverse_ref, kind)',
 'CREATE UNIQUE NULL_FILTERED INDEX tr_trust_event_payment_dedup ON tr_trust_event (provider, '
 'original_payment_ref, kind)',
 'CREATE NULL_FILTERED INDEX tr_settle_outbox_due_v2 ON tr_settle_outbox (queue_shard, '
 'next_attempt_at)',
 'CREATE NULL_FILTERED INDEX tr_settle_outbox_auto_refill_due ON tr_settle_outbox '
 '(queue_shard, auto_refill_next_attempt_at)',
 'ALTER TABLE tr_entities ADD ROW DELETION POLICY (OLDER_THAN(ephemeral_expires_at, INTERVAL 1 '
 'DAY))',
 'ALTER TABLE tr_lease_record ADD ROW DELETION POLICY (OLDER_THAN(written_at, INTERVAL 30 '
 'DAY))',
 'ALTER TABLE tr_gateway_authorization ADD ROW DELETION POLICY (OLDER_THAN(terminal_at, '
 'INTERVAL 30 DAY))',
 'ALTER TABLE tr_reservation ADD ROW DELETION POLICY (OLDER_THAN(terminal_at, INTERVAL 30 '
 'DAY))',
 'ALTER TABLE tr_settle_outbox ADD ROW DELETION POLICY (OLDER_THAN(terminal_at, INTERVAL 30 '
 'DAY))',
 'ALTER TABLE tr_speculation_shadow_event ADD ROW DELETION POLICY (OLDER_THAN(updated_at, '
 'INTERVAL 7 DAY))',
 'ALTER TABLE tr_speculation_shadow_success ADD ROW DELETION POLICY (OLDER_THAN(updated_at, '
 'INTERVAL 7 DAY))',
 'CREATE VIEW tr_workspace_directory_source SQL SECURITY DEFINER AS\n'
 '    SELECT e.id AS id,\n'
 "      JSON_QUERY(e.body, '$.id') AS workspace_id,\n"
 "      JSON_QUERY(e.body, '$.name') AS name,\n"
 "      JSON_QUERY(e.body, '$.deleted') AS deleted,\n"
 "      JSON_QUERY(e.body, '$.owner_user_id') AS owner_user_id,\n"
 "      JSON_QUERY(e.body, '$.federated_home') AS federated_home,\n"
 "      JSON_QUERY(e.body, '$.created_at') AS created_at\n"
 '    FROM tr_entities AS e\n'
 "    WHERE e.kind = 'workspace'",
 'CREATE VIEW tr_welcome_queue SQL SECURITY DEFINER AS\n'
 "SELECT q.id, JSON_VALUE(q.body,'$.workspace_id') AS workspace_id, "
 "JSON_VALUE(q.body,'$.stage') AS stage\n"
 "FROM tr_entities AS q WHERE q.kind='activation_reminder'",
 'CREATE VIEW tr_welcome_workspace SQL SECURITY DEFINER AS\n'
 "SELECT w.id, JSON_VALUE(w.body,'$.owner_user_id') AS owner_user_id,\n"
 " JSON_VALUE(w.body,'$.deleted') AS deleted, JSON_VALUE(w.body,'$.federated_home') AS "
 'federated_home\n'
 "FROM tr_entities AS w WHERE w.kind='workspace'",
 'CREATE VIEW tr_welcome_user SQL SECURITY DEFINER AS\n'
 "SELECT u.id, JSON_VALUE(u.body,'$.email') AS email,\n"
 " JSON_VALUE(u.body,'$.created_at') AS created_at,\n"
 " JSON_VALUE(u.body,'$.email_verified') AS email_verified,\n"
 " JSON_VALUE(u.body,'$.disabled') AS disabled,\n"
 " JSON_VALUE(u.body,'$.suspended') AS suspended,\n"
 " JSON_VALUE(u.body,'$.account_closed_at') AS account_closed_at\n"
 'FROM tr_entities AS u\n'
 "WHERE u.kind='user' AND JSON_VALUE(u.body,'$.email_verified')='true'\n"
 " AND SAFE_CAST(JSON_VALUE(u.body,'$.created_at') AS TIMESTAMP)\n"
 '     >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 33 DAY)\n'
 ' AND EXISTS (SELECT 1 FROM tr_entities AS r\n'
 "             WHERE r.kind='email_user' AND r.id=LOWER(TRIM(JSON_VALUE(u.body,'$.email')))\n"
 "               AND JSON_VALUE(r.body,'$.user_id')=u.id)\n"
 ' AND NOT EXISTS (SELECT 1 FROM tr_entities AS b\n'
 "                 WHERE b.kind='email_block' AND "
 "b.id=LOWER(TRIM(JSON_VALUE(u.body,'$.email'))))",
 'CREATE VIEW tr_welcome_acquisition_attribution SQL SECURITY DEFINER AS\n'
 "SELECT a.id, JSON_VALUE(a.body,'$.signup_at') AS signup_at,\n"
 " JSON_VALUE(a.body,'$.milestones.first_successful_api_call') AS first_successful_api_call,\n"
 " JSON_VALUE(a.body,'$.first_purchase_at') AS first_purchase_at,\n"
 " JSON_VALUE(a.body,'$.milestones.retained_api_usage_7d') AS retained_api_usage_7d,\n"
 " JSON_VALUE(a.body,'$.purchase_count') AS purchase_count\n"
 "FROM tr_entities AS a WHERE a.kind='acquisition_attribution'\n"
 " AND SAFE_CAST(JSON_VALUE(a.body,'$.signup_at') AS TIMESTAMP)\n"
 '     >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 33 DAY)')
