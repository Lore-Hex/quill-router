ALTER TABLE tr_reservation ADD COLUMN sealed_commitment STRING(64);
ALTER TABLE tr_reservation ADD COLUMN sealed_started BOOL;
ALTER TABLE tr_reservation ADD COLUMN sealed_run STRING(64);
ALTER TABLE tr_reservation ADD COLUMN sealed_ref STRING(64);
ALTER TABLE tr_reservation ADD COLUMN sealed_cap INT64;
ALTER TABLE tr_reservation ADD COLUMN sealed_review_micro INT64;
ALTER TABLE tr_reservation ADD CONSTRAINT tr_sealed_ceiling CHECK (
    (SUBSTR(reservation_id, 1, 4) != 'sbc-' AND sealed_run IS NULL AND sealed_ref IS NULL
        AND sealed_cap IS NULL AND sealed_review_micro IS NULL AND sealed_started IS NULL AND sealed_commitment IS NULL)
    OR
    (SUBSTR(reservation_id, 1, 4) = 'sbc-' AND sealed_run IS NOT NULL
        AND (sealed_started IS NULL OR sealed_started=TRUE)
        AND sealed_commitment IS NOT NULL AND LENGTH(sealed_commitment)=64 AND sealed_ref IS NOT NULL AND sealed_cap IS NOT NULL AND sealed_cap > 0
        AND idempotency_scope IS NOT NULL AND idempotency_scope = CONCAT('tr-sealed-v1:', sealed_ref)
        AND hold_usage_type IS NOT NULL AND hold_usage_type = 'Credits'
        AND ((settled = FALSE AND actual_micro IS NULL
              AND (sealed_review_micro IS NULL OR sealed_review_micro > sealed_cap))
             OR (settled = TRUE AND sealed_review_micro IS NULL
                 AND settled_usage_type IS NOT NULL AND settled_usage_type = 'Credits'
                 AND (actual_micro=0 OR (sealed_started IS NOT NULL AND sealed_started=TRUE))
                 AND actual_micro IS NOT NULL AND actual_micro BETWEEN 0 AND sealed_cap)))
);
