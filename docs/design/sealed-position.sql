CREATE TABLE tr_sealed_position (
  owner_lookup_hash STRING(64) NOT NULL,
  batch_id STRING(38) NOT NULL,
  item_index INT64 NOT NULL,
  item_count INT64 NOT NULL,
  position_ref STRING(64) NOT NULL,
  workspace_id STRING(256) NOT NULL,
  key_hash STRING(256) NOT NULL,
  ledger_authority STRING(64) NOT NULL,
  restricted BOOL NOT NULL,
  allow_from TIMESTAMP NOT NULL,
  allow_until TIMESTAMP NOT NULL,
  close_from TIMESTAMP NOT NULL,
  assignment_until TIMESTAMP NOT NULL,
  position_state STRING(8) NOT NULL,
  decision_at TIMESTAMP,
  request_until TIMESTAMP,
  claim_generation INT64,
  closed_generation INT64,
  authorization_id STRING(256),
  reservation_id STRING(256),
  CONSTRAINT tr_sealed_bounds CHECK (
    item_index >= 0 AND item_index < item_count AND item_count <= 50000
    AND allow_from < allow_until AND allow_until < close_from
    AND close_from < assignment_until
  ),
  CONSTRAINT tr_sealed_closed_generation CHECK (
    closed_generation IS NULL OR (position_state = 'closed' AND closed_generation > 0)
  ),
  CONSTRAINT tr_sealed_decision CHECK (
    (position_state = 'ready' AND decision_at IS NULL AND request_until IS NULL
      AND claim_generation IS NULL AND authorization_id IS NULL AND reservation_id IS NULL)
    OR (position_state = 'booked'
      AND decision_at IS NOT NULL AND request_until IS NOT NULL
      AND allow_from <= decision_at AND decision_at < request_until AND request_until <= allow_until
      AND claim_generation IS NOT NULL AND claim_generation > 0
      AND authorization_id IS NOT NULL AND authorization_id != ''
      AND reservation_id IS NOT NULL AND reservation_id != '')
    OR (position_state = 'closed'
      AND decision_at IS NOT NULL AND request_until IS NOT NULL
      AND close_from <= decision_at AND decision_at < request_until AND request_until <= assignment_until
      AND claim_generation IS NULL AND authorization_id IS NULL AND reservation_id IS NULL)
  )
) PRIMARY KEY (owner_lookup_hash, batch_id, item_index);

CREATE UNIQUE INDEX tr_sealed_position_by_ref ON tr_sealed_position (position_ref);
