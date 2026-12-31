-- 0076_fund_holdings.up.sql
-- Store what a fund held, as it reported it to the SEC on Form N-PORT (ADR 0045,
-- VM-B4's first part).
--
--   ref.holdings_fund
--       The funds whose holdings are loaded, one row per security, with why each is
--       there. A fund that files no N-PORT (a commodity pool, a grantor trust) is
--       listed with the reason, so its absence is stated.
--   landing.nport_filing
--       Every N-PORT filing header read: which fund (series) it is for, the period,
--       and when the SEC accepted it. For a fund that is followed, the filing's
--       document too, compressed, so the holdings can be rebuilt without a fetch.
--   core.fund_identity
--       The dated link from a fund's security_id to its SEC series and class IDs. A
--       CIK names the trust, not the fund.
--   core.fund_report, core.fund_holding
--       One report per filing, and one row per position in it. Point in time by
--       accepted_at. A position that matches no fafnir security is kept, with
--       security_id NULL.
--   core.issuer_identifier
--       Which issuer (CIK) an LEI, or a CUSIP's first six characters, belongs to, as
--       the holdings and the security master show it. With it a position names its
--       issuer whether or not it is a security fafnir holds: a company's share
--       classes and its bonds add up.
--
-- Nothing here changes a row or an object that exists. Every table starts empty.
-- No mart view is added: a mart view is a grant (ADR 0009), and the read follows the
-- one-quarter trial (ADR 0045 §8).
--
-- Privileges: the default privileges of each schema (0001, 0021): fafnir_ingest
-- writes, fafnir_read reads core and ref, fafnir_ops reads all, and fafnir_app
-- reaches ref alone.

BEGIN;

-- ---------------------------------------------------------------------------
-- ref.holdings_fund
-- ---------------------------------------------------------------------------
CREATE TABLE ref.holdings_fund (
    security_id  BIGINT PRIMARY KEY REFERENCES core.security (security_id),
    purpose      TEXT NOT NULL,
    files_nport  BOOLEAN NOT NULL DEFAULT TRUE,
    note         TEXT,
    added_by     TEXT NOT NULL,
    added_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_holdings_fund_purpose
        CHECK (purpose IN ('asset_class_proxy', 'index_tracker', 'other')),
    CONSTRAINT ck_holdings_fund_by CHECK (btrim(added_by) <> ''),
    -- A fund that is not loaded says why.
    CONSTRAINT ck_holdings_fund_exception
        CHECK (files_nport OR btrim(coalesce(note, '')) <> '')
);

COMMENT ON TABLE ref.holdings_fund IS
    'The funds whose holdings fafnir loads (ADR 0045). Grain: security_id. Written '
    'by fafnir holdings funds add|remove.';
COMMENT ON COLUMN ref.holdings_fund.purpose IS
    'asset_class_proxy: the fund stands for an asset class. index_tracker: a fund '
    'that tracks a widely followed index. other: neither.';
COMMENT ON COLUMN ref.holdings_fund.files_nport IS
    'FALSE for a fund that does not file Form N-PORT (a commodity pool, a grantor '
    'trust): listed as an exception with its reason in note, and never looked for.';
COMMENT ON COLUMN ref.holdings_fund.note IS
    'Free text; the reason, for a fund with files_nport FALSE.';
COMMENT ON COLUMN ref.holdings_fund.added_by IS 'Who added it.';

-- ---------------------------------------------------------------------------
-- landing.nport_filing
-- ---------------------------------------------------------------------------
CREATE TABLE landing.nport_filing (
    accession_no     TEXT PRIMARY KEY,
    cik              TEXT NOT NULL,
    form_type        TEXT NOT NULL,
    filing_date      DATE NOT NULL,
    path             TEXT NOT NULL,
    accepted_at      TIMESTAMPTZ NOT NULL,
    period_end       DATE,
    series_id        TEXT,
    series_name      TEXT,
    classes          JSONB NOT NULL DEFAULT '[]'::jsonb,
    document_gz      BYTEA,
    document_bytes   INTEGER,
    document_sha256  TEXT,
    fetched_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    ingestion_run_id BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    CONSTRAINT ck_nport_filing_accession
        CHECK (accession_no ~ '^[0-9]{10}-[0-9]{2}-[0-9]{6}$'),
    CONSTRAINT ck_nport_filing_cik CHECK (cik ~ '^[0-9]{10}$'),
    CONSTRAINT ck_nport_filing_form CHECK (form_type IN ('NPORT-P', 'NPORT-P/A')),
    CONSTRAINT ck_nport_filing_series
        CHECK (series_id IS NULL OR series_id ~ '^S[0-9]{9}$'),
    CONSTRAINT ck_nport_filing_document
        CHECK (num_nonnulls(document_gz, document_bytes, document_sha256) IN (0, 3)),
    CONSTRAINT ck_nport_filing_sha
        CHECK (document_sha256 IS NULL OR document_sha256 ~ '^[0-9a-f]{64}$')
);

CREATE INDEX ix_nport_filing_cik_date ON landing.nport_filing (cik, filing_date);

COMMENT ON TABLE landing.nport_filing IS
    'The Form N-PORT filings fafnir read, one row per accession_no: every filing of '
    'a followed fund''s trust by its header, and for a followed fund the document '
    'itself (ADR 0045). Written by fafnir ingest holdings.';
COMMENT ON COLUMN landing.nport_filing.cik IS
    'The filer''s CIK, ten digits: the trust, which may hold hundreds of funds.';
COMMENT ON COLUMN landing.nport_filing.accepted_at IS
    'When the SEC accepted the filing (the header''s ACCEPTANCE-DATETIME, US '
    'Eastern): the moment the holdings became known.';
COMMENT ON COLUMN landing.nport_filing.period_end IS
    'The header''s CONFORMED PERIOD OF REPORT. The report''s own as-of date is '
    'core.fund_report.report_date.';
COMMENT ON COLUMN landing.nport_filing.series_id IS
    'The SEC series ID of the fund the filing is for: S000002848. NULL for a filer '
    'with no series (a unit investment trust such as SPY), which its CIK names.';
COMMENT ON COLUMN landing.nport_filing.classes IS
    'The share classes the header lists: [{"class_id", "name", "ticker"}].';
COMMENT ON COLUMN landing.nport_filing.document_gz IS
    'The filing''s primary_doc.xml, gzip-compressed. NULL for a fund not followed.';
COMMENT ON COLUMN landing.nport_filing.document_bytes IS
    'The document''s size before compression.';
COMMENT ON COLUMN landing.nport_filing.document_sha256 IS
    'sha256 of the document before compression.';

-- ---------------------------------------------------------------------------
-- core.fund_identity
-- ---------------------------------------------------------------------------
CREATE TABLE core.fund_identity (
    security_id      BIGINT NOT NULL REFERENCES core.security (security_id),
    valid_from       DATE NOT NULL,
    valid_to         DATE,
    fund_key         TEXT NOT NULL,
    cik              TEXT NOT NULL,
    series_id        TEXT,
    class_id         TEXT,
    match_method     TEXT NOT NULL,
    source_ref       TEXT NOT NULL,
    ingestion_run_id BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    loaded_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (security_id, valid_from),
    CONSTRAINT ck_fund_identity_range CHECK (valid_to IS NULL OR valid_to >= valid_from),
    CONSTRAINT ck_fund_identity_method CHECK (match_method IN ('class_ticker', 'cik')),
    CONSTRAINT ck_fund_identity_key
        CHECK (fund_key = coalesce(series_id, 'cik:' || cik))
);

CREATE UNIQUE INDEX ux_fund_identity_open
    ON core.fund_identity (security_id) WHERE valid_to IS NULL;
CREATE INDEX ix_fund_identity_key ON core.fund_identity (fund_key);

COMMENT ON TABLE core.fund_identity IS
    'Which SEC fund a security is, over time (ADR 0045 §3). Grain: (security_id, '
    'valid_from). Built from the headers in landing.nport_filing: never guessed from '
    'a name.';
COMMENT ON COLUMN core.fund_identity.valid_from IS
    'Inclusive. The filing date of the first filing that states the link.';
COMMENT ON COLUMN core.fund_identity.valid_to IS
    'Inclusive; NULL while open. The day before a filing that states another link.';
COMMENT ON COLUMN core.fund_identity.fund_key IS
    'What core.fund_report is keyed by: the series ID, or cik:<CIK> for a filer with '
    'no series.';
COMMENT ON COLUMN core.fund_identity.class_id IS
    'The share class the security is: C000007808. A report covers the whole series, '
    'every class of it.';
COMMENT ON COLUMN core.fund_identity.match_method IS
    'class_ticker: the header lists a class with the ticker the security traded '
    'under on the filing date, under the security''s CIK. cik: the filer has no '
    'series, and one followed fund has its CIK.';
COMMENT ON COLUMN core.fund_identity.source_ref IS
    'The accession number of the filing that first states the link.';

-- ---------------------------------------------------------------------------
-- core.fund_report
-- ---------------------------------------------------------------------------
CREATE TABLE core.fund_report (
    accession_no      TEXT PRIMARY KEY,
    fund_key          TEXT NOT NULL,
    cik               TEXT NOT NULL,
    series_id         TEXT,
    series_name       TEXT,
    report_date       DATE NOT NULL,
    fiscal_year_end   DATE,
    is_amendment      BOOLEAN NOT NULL,
    filing_date       DATE NOT NULL,
    accepted_at       TIMESTAMPTZ NOT NULL,
    total_assets      NUMERIC,
    total_liabilities NUMERIC,
    net_assets        NUMERIC,
    positions         INTEGER NOT NULL,
    source            TEXT NOT NULL DEFAULT 'nport',
    ingestion_run_id  BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    loaded_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_fund_report_source CHECK (source IN ('nport')),
    CONSTRAINT ck_fund_report_key
        CHECK (fund_key = coalesce(series_id, 'cik:' || cik))
);

CREATE INDEX ix_fund_report_fund
    ON core.fund_report (fund_key, report_date, accepted_at);

COMMENT ON TABLE core.fund_report IS
    'One portfolio report of a fund, as filed (ADR 0045). Grain: accession_no. An '
    'amendment is another row: as of a time, the report of a fund and report_date is '
    'the one accepted last before it.';
COMMENT ON COLUMN core.fund_report.fund_key IS
    'The fund: its series ID, or cik:<CIK>. core.fund_identity links it to a '
    'security.';
COMMENT ON COLUMN core.fund_report.report_date IS
    'The date the holdings are as of (repPdDate).';
COMMENT ON COLUMN core.fund_report.fiscal_year_end IS
    'The fund''s fiscal year end (repPdEnd).';
COMMENT ON COLUMN core.fund_report.accepted_at IS
    'When the SEC accepted the filing. A reader as of a time uses only reports '
    'accepted by then; about 60 days after report_date.';
COMMENT ON COLUMN core.fund_report.net_assets IS
    'Of the whole series, every share class, in US dollars.';
COMMENT ON COLUMN core.fund_report.positions IS 'Its rows in core.fund_holding.';

-- ---------------------------------------------------------------------------
-- core.fund_holding
-- ---------------------------------------------------------------------------
CREATE TABLE core.fund_holding (
    accession_no     TEXT NOT NULL
                     REFERENCES core.fund_report (accession_no) ON DELETE CASCADE,
    line_no          INTEGER NOT NULL,
    security_id      BIGINT REFERENCES core.security (security_id),
    resolution       TEXT NOT NULL,
    name             TEXT,
    title            TEXT,
    lei              TEXT,
    cusip            TEXT,
    isin             TEXT,
    ticker           TEXT,
    other_id         TEXT,
    balance          NUMERIC,
    units            TEXT,
    currency         TEXT,
    exchange_rate    NUMERIC,
    value_usd        NUMERIC,
    weight_pct       NUMERIC,
    payoff_profile   TEXT,
    asset_category   TEXT,
    issuer_category  TEXT,
    country          TEXT,
    is_restricted    BOOLEAN,
    fair_value_level TEXT,
    maturity_date    DATE,
    coupon_kind      TEXT,
    coupon_rate      NUMERIC,
    issuer_cik       TEXT,
    issuer_method    TEXT,
    issuer_key       TEXT GENERATED ALWAYS AS (
        CASE WHEN asset_category IN ('DCO', 'DCR', 'DE', 'DFE', 'DIR', 'DO') THEN NULL
             ELSE coalesce('cik:' || issuer_cik, 'lei:' || lei,
                           'cusip6:' || left(cusip, 6), 'isin:' || isin) END
    ) STORED,
    PRIMARY KEY (accession_no, line_no),
    CONSTRAINT ck_fund_holding_resolution
        CHECK (resolution IN ('cusip', 'isin', 'vendor_cusip', 'ambiguous', 'none')),
    CONSTRAINT ck_fund_holding_resolved
        CHECK ((security_id IS NULL) = (resolution IN ('ambiguous', 'none'))),
    CONSTRAINT ck_fund_holding_issuer
        CHECK ((issuer_cik IS NULL) = (issuer_method IS NULL)),
    CONSTRAINT ck_fund_holding_issuer_method
        CHECK (issuer_method IN ('security', 'lei', 'cusip6'))
);

CREATE INDEX ix_fund_holding_security
    ON core.fund_holding (security_id) WHERE security_id IS NOT NULL;

CREATE INDEX ix_fund_holding_issuer
    ON core.fund_holding (issuer_cik) WHERE issuer_cik IS NOT NULL;

COMMENT ON TABLE core.fund_holding IS
    'One position of a fund''s report, as filed (ADR 0045). Grain: (accession_no, '
    'line_no). A report may hold several lines of one security.';
COMMENT ON COLUMN core.fund_holding.line_no IS
    'The position''s place in the filing, from 1.';
COMMENT ON COLUMN core.fund_holding.security_id IS
    'The fafnir security it is, by CUSIP or ISIN. NULL when none or more than one '
    'matches: the position is kept and counted, never guessed.';
COMMENT ON COLUMN core.fund_holding.resolution IS
    'What matched: cusip or isin (core.security''s own), vendor_cusip (a CUSIP '
    'Sharadar lists for it, former ones included). ambiguous: several securities '
    'match and trading dates do not settle it. none: no match.';
COMMENT ON COLUMN core.fund_holding.cusip IS
    'Nine characters as filed; NULL when the filing gives none, or zeros or N/A.';
COMMENT ON COLUMN core.fund_holding.other_id IS
    'The identifier a filing gives where a position has no ticker or ISIN, as '
    'description=value.';
COMMENT ON COLUMN core.fund_holding.balance IS 'The amount held, in units.';
COMMENT ON COLUMN core.fund_holding.units IS
    'NS number of shares, PA principal amount, NC number of contracts, or the '
    'filing''s own description.';
COMMENT ON COLUMN core.fund_holding.exchange_rate IS
    'The rate the filing gives for a position not in US dollars.';
COMMENT ON COLUMN core.fund_holding.value_usd IS 'In US dollars.';
COMMENT ON COLUMN core.fund_holding.weight_pct IS
    'Percent of the fund''s net assets, as filed: 7.05 is 7.05%.';
COMMENT ON COLUMN core.fund_holding.payoff_profile IS 'Long or Short; NULL where the filing says N/A.';
COMMENT ON COLUMN core.fund_holding.asset_category IS
    'EC common equity, EP preferred, DBT debt, STIV short-term vehicle, RA '
    'repurchase agreement, ABS-MBS and others, D* derivatives, or the filing''s own '
    'description.';
COMMENT ON COLUMN core.fund_holding.country IS
    'The issuer''s country of investment, two letters.';
COMMENT ON COLUMN core.fund_holding.coupon_rate IS 'Percent a year, as filed.';
COMMENT ON COLUMN core.fund_holding.lei IS
    'The issuer''s Legal Entity Identifier as filed, twenty characters; NULL when '
    'the filing gives none, which it does for some large companies too.';
COMMENT ON COLUMN core.fund_holding.issuer_cik IS
    'The issuer''s CIK, ten digits: what a directly held stock''s CIK '
    '(mart.v_security_cik) is added up with. NULL when nothing links the position '
    'to a CIK. As known at the last load, not dated.';
COMMENT ON COLUMN core.fund_holding.issuer_method IS
    'How issuer_cik is known. security: the CIK of security_id. lei, cusip6: through '
    'core.issuer_identifier.';
COMMENT ON COLUMN core.fund_holding.issuer_key IS
    'What to group a report''s positions by to add them up per issuer: the CIK, else '
    'the LEI, else the CUSIP''s first six characters, else the ISIN, each prefixed '
    'with its kind. NULL for a derivative, whose identifiers are the contract''s.';

-- ---------------------------------------------------------------------------
-- core.issuer_identifier
-- ---------------------------------------------------------------------------
CREATE TABLE core.issuer_identifier (
    scheme           TEXT NOT NULL,
    identifier       TEXT NOT NULL,
    cik              TEXT NOT NULL,
    agreeing         INTEGER NOT NULL,
    observed         INTEGER NOT NULL,
    ingestion_run_id BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    loaded_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (scheme, identifier),
    CONSTRAINT ck_issuer_identifier_scheme CHECK (scheme IN ('lei', 'cusip6')),
    CONSTRAINT ck_issuer_identifier_cik CHECK (cik ~ '^[0-9]{10}$'),
    CONSTRAINT ck_issuer_identifier_counts CHECK (agreeing BETWEEN 1 AND observed)
);

COMMENT ON TABLE core.issuer_identifier IS
    'The issuer (CIK) an identifier belongs to (ADR 0045 §5). Grain: (scheme, '
    'identifier). Derived whole at each holdings load; an identifier the evidence '
    'gives to more than one issuer is left out.';
COMMENT ON COLUMN core.issuer_identifier.scheme IS
    'lei: from the positions that resolved to a security. cusip6: a CUSIP''s first '
    'six characters, from core.security.';
COMMENT ON COLUMN core.issuer_identifier.agreeing IS
    'How many observations give this CIK, of observed: positions for lei, '
    'securities for cusip6.';

COMMIT;
