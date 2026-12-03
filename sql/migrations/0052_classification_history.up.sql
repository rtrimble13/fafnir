-- 0052_classification_history.up.sql
-- Point-in-time industry classification from SEC EDGAR filing headers (ADR 0028;
-- factor platform milestone M0b).
--
-- fafnir's classification was today's only. The factor model needs each company's
-- industry as it was on every date since 1999, so the SIC code the SEC assigned a
-- filer is read from the header of its filings over its whole history.
--
--   landing.edgar_filing_header
--       What was read: one row per filing header fetched, keyed by CIK and
--       accession number, with the SIC code the header gives for that CIK (NULL
--       when it gives none) and the layout it was found in. Kept so the history can
--       be rebuilt without fetching again (`fafnir ingest classification --rebuild`).
--
--   core.security_classification_history
--       Intervals: one row per security, scheme and the date a code took effect.
--       valid_from and valid_to are inclusive; valid_to NULL is open. A code's
--       interval starts on the filing date at which it first appears and ends the
--       day before the next code's. knowledge_source:
--         filed         the interval starts at a filing that shows the code;
--         carried_back  the stretch before a security's first matched filing,
--                       given the earliest code known (ADR 0028 §4). Look-ahead
--                       by construction, and marked so a reader can refuse it.
--       No two intervals of one security and scheme overlap. The rule is a
--       deferred constraint trigger, not an exclusion constraint: an exclusion
--       constraint over ranges needs the btree_gist extension, and the warehouse
--       runs none (0049 made the same choice). Deferred, so a loader may replace a
--       security's intervals inside one transaction.
--
--   ref.industry_map_version, ref.industry_map
--       SIC codes to the 49 Fama-French industries and to the model's industries,
--       versioned. A version records where its ranges came from and whether they
--       are the published definitions or a draft; it is immutable once loaded
--       (`fafnir classification map load`). This migration loads no version: the
--       published SIC ranges are read from Kenneth French's file by the operator,
--       never typed in from memory.
--
--   mart.v_classification_history (VIEW)  the intervals, without lineage columns.
--   mart.v_classification_state (VIEW)    the input state a bulk read's lineage
--                                          block reports (ADR 0025).
--   mart.v_industry_map_version (VIEW)    the map versions and their provenance.
--   mart.fn_classification_as_of(date, text)
--                                          per security, the interval in force on
--                                          the date, with the map's industries when
--                                          a map version is named. Not the
--                                          interval's end: that is known only
--                                          after the date.
--
-- Point in time. An interval is established by a filing on its valid_from date,
-- public that day; a later filing only ever closes the interval it follows on the
-- day before its own date. So the interval in force on a date D is never changed
-- by a filing dated after D, except a carried_back one, which is marked.
--
-- The mart function reads mart views and ref only, is STABLE and never SECURITY
-- DEFINER (ADR 0009's status note; 0042, 0050). The views have definer rights and
-- no security_invoker: a mart-only role has no USAGE on core or landing.
--
-- Privileges: the tables take 0001's and 0021's default privileges (fafnir_ingest
-- writes landing, core and ref; fafnir_read reads core and ref; fafnir_app reads
-- ref; fafnir_ops reads all). The mart views' grants are repeated below, as 0050
-- does. EXECUTE on the function is revoked from PUBLIC and granted to the readers.

BEGIN;

-- ---------------------------------------------------------------------------
-- landing.edgar_filing_header
-- ---------------------------------------------------------------------------
CREATE TABLE landing.edgar_filing_header (
    cik              TEXT NOT NULL,
    accession_no     TEXT NOT NULL,
    form_type        TEXT NOT NULL,
    filing_date      DATE NOT NULL,
    sic_code         TEXT,
    sic_description  TEXT,
    header_layout    TEXT NOT NULL,
    fetched_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    ingestion_run_id BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    PRIMARY KEY (cik, accession_no),
    CONSTRAINT ck_edgar_header_cik CHECK (cik ~ '^[0-9]{10}$'),
    CONSTRAINT ck_edgar_header_accession
        CHECK (accession_no ~ '^[0-9]{10}-[0-9]{2}-[0-9]{6}$'),
    CONSTRAINT ck_edgar_header_sic CHECK (sic_code IS NULL OR sic_code ~ '^[0-9]{4}$'),
    CONSTRAINT ck_edgar_header_layout
        CHECK (header_layout IN ('bracketed', 'legacy', 'none'))
);

CREATE INDEX ix_edgar_filing_header_cik_date
    ON landing.edgar_filing_header (cik, filing_date);

COMMENT ON TABLE landing.edgar_filing_header IS
    'SEC EDGAR filing headers fafnir read, one row per (cik, accession_no): the SIC '
    'code the header gives for that CIK. Kept so classification history can be '
    'rebuilt without fetching again (ADR 0028). Written by fafnir ingest '
    'classification.';
COMMENT ON COLUMN landing.edgar_filing_header.cik IS
    'The filer''s Central Index Key, ten digits, zero-padded, as the header writes it.';
COMMENT ON COLUMN landing.edgar_filing_header.accession_no IS
    'The filing''s accession number: 0000040545-94-000003.';
COMMENT ON COLUMN landing.edgar_filing_header.form_type IS
    'The form type the EDGAR index lists the filing under: 10-K, 10-Q, 8-K.';
COMMENT ON COLUMN landing.edgar_filing_header.filing_date IS
    'The filing date the EDGAR index gives: the day the filing became public.';
COMMENT ON COLUMN landing.edgar_filing_header.sic_code IS
    'The four-digit SIC code the header gives this CIK. NULL when it gives none, '
    'or gives 0000.';
COMMENT ON COLUMN landing.edgar_filing_header.sic_description IS
    'The STANDARD INDUSTRIAL CLASSIFICATION field as written, less the bracketed code.';
COMMENT ON COLUMN landing.edgar_filing_header.header_layout IS
    'bracketed: DESCRIPTION [nnnn]. legacy: the field holds the code without '
    'brackets (mid-1990s headers). none: no SIC field for this CIK, or no code in it.';
COMMENT ON COLUMN landing.edgar_filing_header.fetched_at IS 'When the header was read.';
COMMENT ON COLUMN landing.edgar_filing_header.ingestion_run_id IS
    'The load that read it (ops.ingestion_run).';

-- ---------------------------------------------------------------------------
-- core.security_classification_history
-- ---------------------------------------------------------------------------
CREATE TABLE core.security_classification_history (
    security_id      BIGINT NOT NULL REFERENCES core.security (security_id),
    scheme           TEXT NOT NULL,
    code             TEXT NOT NULL,
    valid_from       DATE NOT NULL,
    valid_to         DATE,
    knowledge_source TEXT NOT NULL,
    source           TEXT NOT NULL,
    source_ref       TEXT,
    ingestion_run_id BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    loaded_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (security_id, scheme, valid_from),
    CONSTRAINT ck_classification_scheme CHECK (scheme IN ('sic')),
    CONSTRAINT ck_classification_code CHECK (scheme <> 'sic' OR code ~ '^[0-9]{4}$'),
    CONSTRAINT ck_classification_range CHECK (valid_to IS NULL OR valid_to >= valid_from),
    CONSTRAINT ck_classification_knowledge
        CHECK (knowledge_source IN ('filed', 'carried_back')),
    CONSTRAINT ck_classification_source CHECK (source IN ('edgar'))
);

COMMENT ON TABLE core.security_classification_history IS
    'Each security''s industry classification over time. Grain: (security_id, '
    'scheme, valid_from); no two intervals of a security and scheme overlap. Built '
    'from landing.edgar_filing_header by fafnir ingest classification (ADR 0028).';
COMMENT ON COLUMN core.security_classification_history.scheme IS
    'The classification: sic (the SEC''s assigned Standard Industrial Classification).';
COMMENT ON COLUMN core.security_classification_history.code IS
    'The code in the scheme: four digits for sic.';
COMMENT ON COLUMN core.security_classification_history.valid_from IS
    'Inclusive. The filing date at which the code first appears; for a '
    'carried_back interval, the security''s first trade date.';
COMMENT ON COLUMN core.security_classification_history.valid_to IS
    'Inclusive; NULL while open. The day before the next code''s valid_from.';
COMMENT ON COLUMN core.security_classification_history.knowledge_source IS
    'filed: the interval starts at a filing showing the code. carried_back: before '
    'the security''s first matched filing, the earliest known code, carried back to '
    'its first trade date (look-ahead, marked; ADR 0028 §4).';
COMMENT ON COLUMN core.security_classification_history.source IS 'edgar.';
COMMENT ON COLUMN core.security_classification_history.source_ref IS
    'The accession number of the filing that established the interval; for a '
    'carried_back interval, the filing whose code was carried.';
COMMENT ON COLUMN core.security_classification_history.ingestion_run_id IS
    'The load that wrote the row (ops.ingestion_run).';
COMMENT ON COLUMN core.security_classification_history.loaded_at IS
    'When the row was written.';

CREATE FUNCTION core.tg_classification_no_overlap() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        SELECT 1
          FROM core.security_classification_history h
         WHERE h.security_id = NEW.security_id
           AND h.scheme = NEW.scheme
           AND h.valid_from <> NEW.valid_from
           AND daterange(h.valid_from, h.valid_to, '[]')
               && daterange(NEW.valid_from, NEW.valid_to, '[]')
    ) THEN
        RAISE EXCEPTION
            'security % has overlapping % intervals at %: an interval must end '
            'the day before the next one starts (ADR 0028)',
            NEW.security_id, NEW.scheme, NEW.valid_from
            USING ERRCODE = 'exclusion_violation';
    END IF;
    RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION core.tg_classification_no_overlap() FROM PUBLIC;

-- Deferred to commit: a loader replaces a security's intervals in one
-- transaction, and only the state it commits is judged.
CREATE CONSTRAINT TRIGGER tg_classification_no_overlap
    AFTER INSERT OR UPDATE ON core.security_classification_history
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION core.tg_classification_no_overlap();

-- ---------------------------------------------------------------------------
-- ref.industry_map_version, ref.industry_map
-- ---------------------------------------------------------------------------
CREATE TABLE ref.industry_map_version (
    map_version      TEXT PRIMARY KEY,
    scheme           TEXT NOT NULL,
    provenance       TEXT NOT NULL,
    source_file      TEXT NOT NULL,
    source_sha256    TEXT NOT NULL,
    description      TEXT NOT NULL DEFAULT '',
    codes            INTEGER NOT NULL,
    loaded_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    ingestion_run_id BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    CONSTRAINT ck_industry_map_version_scheme CHECK (scheme IN ('sic')),
    CONSTRAINT ck_industry_map_version_provenance
        CHECK (provenance IN ('published', 'grouped', 'draft')),
    CONSTRAINT ck_industry_map_version_sha CHECK (source_sha256 ~ '^[0-9a-f]{64}$')
);

COMMENT ON TABLE ref.industry_map_version IS
    'One row per version of the industry map: where it came from and what it is. '
    'Grain: map_version. Immutable once loaded (fafnir classification map load).';
COMMENT ON COLUMN ref.industry_map_version.provenance IS
    'published: the Fama-French 49 definitions read from Kenneth French''s file, '
    'model_industry equal to the FF49 name. grouped: a published map with the '
    'model''s industries proposed by fu (M4). draft: anything else; never for a '
    'model run.';
COMMENT ON COLUMN ref.industry_map_version.source_file IS
    'The file the version was loaded from, as named to the loader.';
COMMENT ON COLUMN ref.industry_map_version.source_sha256 IS
    'sha256 of that file''s bytes: the same file twice is the same version.';
COMMENT ON COLUMN ref.industry_map_version.codes IS 'How many codes the version maps.';

CREATE TABLE ref.industry_map (
    map_version    TEXT NOT NULL REFERENCES ref.industry_map_version (map_version),
    scheme         TEXT NOT NULL,
    code           TEXT NOT NULL,
    ff49_code      SMALLINT NOT NULL,
    ff49_name      TEXT NOT NULL,
    model_industry TEXT NOT NULL,
    PRIMARY KEY (map_version, scheme, code),
    CONSTRAINT ck_industry_map_scheme CHECK (scheme IN ('sic')),
    CONSTRAINT ck_industry_map_code CHECK (scheme <> 'sic' OR code ~ '^[0-9]{4}$'),
    CONSTRAINT ck_industry_map_ff49 CHECK (ff49_code BETWEEN 1 AND 49)
);

COMMENT ON TABLE ref.industry_map IS
    'A classification code to the Fama-French 49 industries and the model''s '
    'industries, per map version. Grain: (map_version, scheme, code). A code the '
    'version does not hold is unmapped (classification_unmapped).';
COMMENT ON COLUMN ref.industry_map.ff49_code IS 'The Fama-French industry number, 1 to 49.';
COMMENT ON COLUMN ref.industry_map.ff49_name IS 'Its short name in French''s file: Agric, Food.';
COMMENT ON COLUMN ref.industry_map.model_industry IS
    'The model''s industry. The FF49 short name in a published version; fu''s '
    'grouping in a grouped one.';

-- ---------------------------------------------------------------------------
-- The mart read seam (ADR 0009). Definer rights; never security_invoker.
-- ---------------------------------------------------------------------------
CREATE VIEW mart.v_classification_history AS
SELECT h.security_id, h.scheme, h.code, h.valid_from, h.valid_to,
       h.knowledge_source, h.source_ref
  FROM core.security_classification_history h;

COMMENT ON VIEW mart.v_classification_history IS
    'Each security''s classification intervals (ADR 0028). Grain: (security_id, '
    'scheme, valid_from). valid_from and valid_to inclusive; valid_to NULL is open.';

CREATE VIEW mart.v_classification_state AS
SELECT 'core.security_classification_history'::text AS relation,
       count(*)                AS intervals,
       count(DISTINCT security_id) AS securities,
       max(ingestion_run_id)   AS max_ingestion_run_id,
       max(loaded_at)          AS latest_loaded_at
  FROM core.security_classification_history;

COMMENT ON VIEW mart.v_classification_state IS
    'What identifies the state of the classification history: the fact table, its '
    'size, the highest ingestion_run_id and the latest load. One row. The lineage '
    'block of a bulk read reports it (ADR 0025).';

CREATE VIEW mart.v_industry_map_version AS
SELECT map_version, scheme, provenance, source_file, source_sha256, description,
       codes, loaded_at
  FROM ref.industry_map_version;

COMMENT ON VIEW mart.v_industry_map_version IS
    'The industry map versions and where each came from. Grain: map_version.';

CREATE FUNCTION mart.fn_classification_as_of(p_as_of date, p_map_version text DEFAULT NULL)
RETURNS TABLE (
    security_id      bigint,
    sic_code         text,
    ff49_code        smallint,
    ff49_name        text,
    model_industry   text,
    valid_from       date,
    knowledge_source text,
    source_ref       text
)
LANGUAGE sql STABLE PARALLEL SAFE
AS $$
    SELECT h.security_id, h.code, m.ff49_code, m.ff49_name, m.model_industry,
           h.valid_from, h.knowledge_source, h.source_ref
      FROM mart.v_classification_history h
      LEFT JOIN ref.industry_map m
        ON m.map_version = p_map_version AND m.scheme = h.scheme AND m.code = h.code
     WHERE h.scheme = 'sic'
       AND h.valid_from <= p_as_of
       AND (h.valid_to IS NULL OR h.valid_to >= p_as_of)
     ORDER BY h.security_id
$$;

COMMENT ON FUNCTION mart.fn_classification_as_of(date, text) IS
    'Per security, the SIC interval in force on the date (ADR 0028), and with a map '
    'version named its Fama-French and model industries (NULL where the version '
    'does not map the code, or none is named). A security with no interval covering '
    'the date is absent. knowledge_source carried_back marks a code known only from '
    'a later filing. valid_to is not returned: when the interval ends is known '
    'only after the date, and an as-of answer must not carry it.';

GRANT SELECT ON mart.v_classification_history, mart.v_classification_state,
                mart.v_industry_map_version
    TO fafnir_read, fafnir_app, fafnir_ops;
REVOKE ALL ON FUNCTION mart.fn_classification_as_of(date, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mart.fn_classification_as_of(date, text)
    TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
