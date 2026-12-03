-- 0051_classification_history.down.sql
-- Drops the classification history, the industry map and the landed EDGAR headers
-- with their mart seam. Every header read goes with them: rebuilding means
-- fetching again (`fafnir ingest classification --backfill`, several nights), and
-- a map version must be loaded again from its file. Dump first.

BEGIN;

DROP FUNCTION IF EXISTS mart.fn_classification_as_of(date, text);
DROP VIEW IF EXISTS mart.v_industry_map_version;
DROP VIEW IF EXISTS mart.v_classification_state;
DROP VIEW IF EXISTS mart.v_classification_history;
DROP TABLE IF EXISTS ref.industry_map;
DROP TABLE IF EXISTS ref.industry_map_version;
DROP TABLE IF EXISTS core.security_classification_history;
DROP FUNCTION IF EXISTS core.tg_classification_no_overlap();
DROP TABLE IF EXISTS landing.edgar_filing_header;

DELETE FROM ops.load_watermark WHERE source = 'edgar';

COMMIT;
