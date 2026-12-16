-- 0070_split_and_spin_factor_on_one_date.down.sql
-- Reverse of 0070: one split row per ex-date again.
--
-- Refuses while any ex-date holds both a share split and a spin factor: the old key
-- cannot be restored over them, and which of the two to drop is an operator's
-- decision (the pair is usually a reverse split and a spin-off: deleting either
-- mis-adjusts the series). Find them, and remove the operator's half of each with
-- `fafnir override revoke`:
--
--   SELECT security_id, ex_date, array_agg(corporate_action_id)
--     FROM core.corporate_action WHERE action_type = 'split'
--    GROUP BY security_id, ex_date HAVING count(*) > 1;
--
-- Removing the pairs also leaves no key with two active adds, which 0025's index
-- needs.

BEGIN;

DO $$
DECLARE
    n_pairs bigint;
BEGIN
    SELECT count(*) INTO n_pairs FROM (
        SELECT 1 FROM core.corporate_action
         GROUP BY security_id, action_type, ex_date HAVING count(*) > 1
    ) p;
    IF n_pairs > 0 THEN
        RAISE EXCEPTION
            'cannot roll back 0070: % ex-date(s) hold a share split and a spin '
            'factor. Remove one row of each first (see this file''s header).', n_pairs;
    END IF;
END
$$;

DROP INDEX ops.ux_operator_override_active;

CREATE UNIQUE INDEX ux_operator_override_active
    ON ops.operator_override
       (security_id, target, COALESCE(action_type, ''), key_date, operation)
    WHERE revoked_at IS NULL;

ALTER TABLE core.corporate_action DROP CONSTRAINT ux_corporate_action_key;

ALTER TABLE core.corporate_action
    ADD CONSTRAINT corporate_action_security_id_action_type_ex_date_key
        UNIQUE (security_id, action_type, ex_date);

COMMENT ON TABLE core.corporate_action IS
    'Split and cash-dividend events. Grain: (security_id, action_type, ex_date). '
    'Feeds core.adjustment_factor.';

COMMIT;
