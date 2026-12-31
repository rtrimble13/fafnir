-- 0078_tips.down.sql
-- Drops the TIPS tables and their mart seam. The issues, auctions and reference CPI
-- reload with `fafnir ingest tips` and the estimates with `fafnir ingest tips-estimates`
-- (as one version); the prices only from the saved files.

BEGIN;

DROP VIEW IF EXISTS mart.v_tips_state;
DROP VIEW IF EXISTS mart.v_tips_price_estimate;
DROP VIEW IF EXISTS mart.v_tips_price;
DROP VIEW IF EXISTS mart.v_tips_reference_cpi;
DROP VIEW IF EXISTS mart.v_tips_auction;
DROP VIEW IF EXISTS mart.v_tips_security;
DROP FUNCTION IF EXISTS mart.fn_tips_index_ratio(numeric, numeric);
DROP TABLE IF EXISTS core.tips_price_estimate;
DROP TABLE IF EXISTS core.tips_real_curve;
DROP TABLE IF EXISTS core.tips_price;
DROP TABLE IF EXISTS core.tips_reference_cpi;
DROP TABLE IF EXISTS core.tips_auction;
DROP TABLE IF EXISTS core.tips_security;
DELETE FROM ops.load_watermark
 WHERE (source, endpoint) IN (('fiscaldata', 'tips'), ('fedcurve', 'tips-estimates'));

COMMIT;
