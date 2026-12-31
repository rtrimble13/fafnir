-- 0079_hand_loaded_funds.down.sql
-- Drops the list of manual funds and every fund mix. The mixes reload only from the
-- operator's files. The securities, prices and distributions `fafnir fund` wrote are
-- ordinary rows of core.security, core.daily_price and core.corporate_action, and stay.

BEGIN;

DROP VIEW IF EXISTS mart.v_fund_mix_state;
DROP VIEW IF EXISTS mart.v_fund_mix;
DROP TABLE IF EXISTS core.fund_mix_weight;
DROP TABLE IF EXISTS core.fund_mix;
DROP TABLE IF EXISTS ref.manual_fund;

COMMIT;
