CREATE VIEW tr_welcome_queue SQL SECURITY DEFINER AS
SELECT q.id, JSON_VALUE(q.body,'$.workspace_id') AS workspace_id, JSON_VALUE(q.body,'$.stage') AS stage
FROM tr_entities AS q WHERE q.kind='activation_reminder';

CREATE VIEW tr_welcome_workspace SQL SECURITY DEFINER AS
SELECT w.id, JSON_VALUE(w.body,'$.owner_user_id') AS owner_user_id,
 JSON_VALUE(w.body,'$.deleted') AS deleted, JSON_VALUE(w.body,'$.federated_home') AS federated_home
FROM tr_entities AS w WHERE w.kind='workspace';

CREATE VIEW tr_welcome_user SQL SECURITY DEFINER AS
SELECT u.id, JSON_VALUE(u.body,'$.email') AS email,
 JSON_VALUE(u.body,'$.created_at') AS created_at,
 JSON_VALUE(u.body,'$.email_verified') AS email_verified,
 JSON_VALUE(u.body,'$.disabled') AS disabled,
 JSON_VALUE(u.body,'$.suspended') AS suspended,
 JSON_VALUE(u.body,'$.account_closed_at') AS account_closed_at
FROM tr_entities AS u
WHERE u.kind='user' AND JSON_VALUE(u.body,'$.email_verified')='true'
 AND SAFE_CAST(JSON_VALUE(u.body,'$.created_at') AS TIMESTAMP)
     >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 33 DAY)
 AND EXISTS (SELECT 1 FROM tr_entities AS r
             WHERE r.kind='email_user' AND r.id=LOWER(TRIM(JSON_VALUE(u.body,'$.email')))
               AND JSON_VALUE(r.body,'$.user_id')=u.id)
 AND NOT EXISTS (SELECT 1 FROM tr_entities AS b
                 WHERE b.kind='email_block' AND b.id=LOWER(TRIM(JSON_VALUE(u.body,'$.email'))));

CREATE VIEW tr_welcome_acquisition_attribution SQL SECURITY DEFINER AS
SELECT a.id, JSON_VALUE(a.body,'$.signup_at') AS signup_at,
 JSON_VALUE(a.body,'$.milestones.first_successful_api_call') AS first_successful_api_call,
 JSON_VALUE(a.body,'$.first_purchase_at') AS first_purchase_at,
 JSON_VALUE(a.body,'$.milestones.retained_api_usage_7d') AS retained_api_usage_7d,
 JSON_VALUE(a.body,'$.purchase_count') AS purchase_count
FROM tr_entities AS a WHERE a.kind='acquisition_attribution'
 AND SAFE_CAST(JSON_VALUE(a.body,'$.signup_at') AS TIMESTAMP)
     >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 33 DAY);

GRANT SELECT ON VIEW tr_welcome_queue, tr_welcome_workspace, tr_welcome_user, tr_welcome_acquisition_attribution TO ROLE tr_welcome_reader;
