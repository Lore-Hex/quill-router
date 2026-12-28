CREATE TABLE tr_sealed_budget (
  run_id STRING(64) NOT NULL,
  authority STRING(64) NOT NULL,
  owner STRING(64) NOT NULL,
  limit_micro INT64 NOT NULL,
  per_item_maximum INT64 NOT NULL,
  held_micro INT64 NOT NULL,
  enabled BOOL NOT NULL,
  opens TIMESTAMP NOT NULL,
  expires TIMESTAMP NOT NULL,
  CONSTRAINT chk_budget_run_id CHECK (REGEXP_CONTAINS(run_id, r'^[0-9a-f]{64}$')),
  CONSTRAINT chk_budget_authority CHECK (REGEXP_CONTAINS(authority, r'^[0-9a-f]{64}$')),
  CONSTRAINT chk_budget_owner CHECK (REGEXP_CONTAINS(owner, r'^[0-9a-f]{64}$')),
  CONSTRAINT chk_budget_limit CHECK (limit_micro >= 1),
  CONSTRAINT chk_budget_per_item CHECK (per_item_maximum >= 1),
  CONSTRAINT chk_budget_held CHECK (held_micro >= 0 AND held_micro <= limit_micro),
  CONSTRAINT chk_budget_enabled CHECK (enabled IN (TRUE, FALSE)),
  CONSTRAINT chk_budget_window CHECK (opens < expires)
) PRIMARY KEY (run_id);

CREATE TABLE tr_sealed_exposure (
  owner STRING(64) NOT NULL,
  batch STRING(38) NOT NULL,
  run_id STRING(64) NOT NULL,
  authority STRING(64) NOT NULL,
  count INT64 NOT NULL,
  per_item_maximum INT64 NOT NULL,
  CONSTRAINT fk_exposure_budget FOREIGN KEY (run_id) REFERENCES tr_sealed_budget (run_id),
  CONSTRAINT chk_exposure_owner CHECK (REGEXP_CONTAINS(owner, r'^[0-9a-f]{64}$')),
  CONSTRAINT chk_exposure_batch CHECK (REGEXP_CONTAINS(batch, r'^batch_[0-9a-f]{32}$')),
  CONSTRAINT chk_exposure_run_id CHECK (REGEXP_CONTAINS(run_id, r'^[0-9a-f]{64}$')),
  CONSTRAINT chk_exposure_authority CHECK (REGEXP_CONTAINS(authority, r'^[0-9a-f]{64}$')),
  CONSTRAINT chk_exposure_bounds CHECK (
    count >= 1
    AND count <= 50000
    AND per_item_maximum >= 1
    AND per_item_maximum <= DIV(9223372036854775807, CASE WHEN count >= 1 THEN count ELSE 1 END)
  )
) PRIMARY KEY (owner, batch);
