-- 0076_fund_holdings.down.sql
-- Drops the fund holdings, the fund list, the identity map, the issuer links and every landed N-PORT
-- document. Loading them again means fetching each filing from EDGAR again
-- (`fafnir ingest holdings`). Dump first.

BEGIN;

DROP TABLE IF EXISTS core.issuer_identifier;
DROP TABLE IF EXISTS core.fund_holding;
DROP TABLE IF EXISTS core.fund_report;
DROP TABLE IF EXISTS core.fund_identity;
DROP TABLE IF EXISTS landing.nport_filing;
DROP TABLE IF EXISTS ref.holdings_fund;

COMMIT;
