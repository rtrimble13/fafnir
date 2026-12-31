-- 0077_short_interest.up.sql
-- FINRA's equity short interest, archived as published (factor library FL-0).
--
-- FINRA publishes the short positions its members report, twice a month, one file
-- per settlement date, and keeps a limited history online. This migration gives
-- those files a permanent home, so that the Short Interest style of FL-5 has a
-- history to read. Written by `fafnir ingest short-interest`.
--
--   landing.short_interest_file
--       One row per file FINRA published, WITH THE FILE: `content` is the bytes as
--       downloaded, gzipped. The other vendors' files stay on disk or can be fetched
--       again; these cannot once FINRA drops them, so they live in the database and
--       go wherever its dumps go. A file FINRA replaces is a second row for the same
--       settlement date; the first is never rewritten.
--   landing.short_interest
--       The rows of each file, typed. Everything here can be rebuilt from `content`.
--
--   mart.fn_short_interest_schedule(date, date)
--       The settlement dates FINRA's calendar expects, with the session each is
--       published on. The loader asks for these and the DQ check misses them: one
--       definition for both.
--   mart.v_short_interest_file (VIEW)      the files held, without their contents.
--   mart.v_short_interest_versions (VIEW)  every row of every version of a file.
--   mart.v_short_interest (VIEW)           the latest version of each settlement date.
--   mart.fn_short_interest_as_of(date)     as known on a date: published by then.
--
-- POINT IN TIME. A position is dated twice: settlement_date is the day it describes,
-- published_date the day it became public, seven sessions later. A reader cuts on
-- published_date. published_source says how it is known:
--   scheduled  the day on FINRA's schedule. FINRA shows the figures that day and
--              uploads the file up to a week after, so the day a load first sees the
--              file is not it;
--   observed   the day a load saw it: a file that came late, or one that replaces a
--              file already held.
--
-- MATCHED TO SECURITIES WHEN READ. No security_id is stored. The views resolve the
-- symbol on the settlement date against core.symbol_xref, by the rule of
-- fafnir.db.repository.AS_OF_RESOLVE_SQL, so a ticker reused by a second issuer
-- matches the one that held it then, and a repair of the ticker history (a rename, a
-- merge) corrects the match without a reload. FINRA writes no punctuation: where no
-- security held the symbol as written, a share class is tried (BRKB: BRK.B, BRK-B). A symbol fafnir does not hold (most of
-- the over-the-counter market) has a NULL security_id and is kept.

BEGIN;

-- ---------------------------------------------------------------------------
-- landing.short_interest_file
-- ---------------------------------------------------------------------------
CREATE TABLE landing.short_interest_file (
    file_id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source            TEXT NOT NULL DEFAULT 'finra',
    settlement_date   DATE NOT NULL,
    published_date    DATE NOT NULL,
    published_source  TEXT NOT NULL,
    file_name         TEXT NOT NULL,
    sha256            TEXT NOT NULL,
    bytes             BIGINT NOT NULL,
    content           BYTEA NOT NULL,
    rows              INTEGER NOT NULL,
    rows_rejected     INTEGER NOT NULL DEFAULT 0,
    columns           TEXT[] NOT NULL,
    last_modified     TIMESTAMPTZ,
    fetched_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    ingestion_run_id  BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    CONSTRAINT ux_short_interest_file UNIQUE (source, settlement_date, sha256),
    CONSTRAINT ck_short_interest_file_source CHECK (source IN ('finra')),
    CONSTRAINT ck_short_interest_file_published
        CHECK (published_date > settlement_date),
    CONSTRAINT ck_short_interest_file_published_source
        CHECK (published_source IN ('scheduled', 'observed')),
    CONSTRAINT ck_short_interest_file_sha256 CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_short_interest_file_sizes
        CHECK (bytes > 0 AND rows > 0 AND rows_rejected >= 0)
);
-- Gzipped already: do not spend time compressing it again.
ALTER TABLE landing.short_interest_file ALTER COLUMN content SET STORAGE EXTERNAL;

COMMENT ON TABLE landing.short_interest_file IS
    'FINRA''s equity short interest files, each kept as published (factor library '
    'FL-0). Grain: file_id; one row per settlement date and content. FINRA drops old '
    'files, so this is the only copy: never delete a row.';
COMMENT ON COLUMN landing.short_interest_file.settlement_date IS
    'The date the positions describe, from the file''s own rows.';
COMMENT ON COLUMN landing.short_interest_file.published_date IS
    'The day the file became public (US Eastern): what a point-in-time read cuts on.';
COMMENT ON COLUMN landing.short_interest_file.published_source IS
    'scheduled: the day on FINRA''s schedule (mart.fn_short_interest_schedule). '
    'observed: the day a load first saw a file that came late, or that replaces one '
    'already held.';
COMMENT ON COLUMN landing.short_interest_file.file_name IS
    'The file''s name at FINRA: shrt20261215.csv.';
COMMENT ON COLUMN landing.short_interest_file.sha256 IS
    'The hash of the file as downloaded, before the gzip of content.';
COMMENT ON COLUMN landing.short_interest_file.bytes IS
    'The size of the file as downloaded, before the gzip of content.';
COMMENT ON COLUMN landing.short_interest_file.content IS
    'The file as downloaded, gzipped. Its rows are parsed from this copy.';
COMMENT ON COLUMN landing.short_interest_file.rows IS
    'Rows stored in landing.short_interest.';
COMMENT ON COLUMN landing.short_interest_file.rows_rejected IS
    'Rows that could not be read; they stay in content.';
COMMENT ON COLUMN landing.short_interest_file.columns IS
    'The header as found, for drift checks.';
COMMENT ON COLUMN landing.short_interest_file.last_modified IS
    'The Last-Modified FINRA''s server gave: when it last uploaded the file, days '
    'after the publication, or years where it uploaded old files again (2023-07-27). '
    'Evidence, not the published_date.';

-- ---------------------------------------------------------------------------
-- landing.short_interest
-- ---------------------------------------------------------------------------
CREATE TABLE landing.short_interest (
    file_id                 BIGINT NOT NULL
                            REFERENCES landing.short_interest_file (file_id),
    line_no                 INTEGER NOT NULL,
    symbol                  TEXT NOT NULL,
    issue_name              TEXT,
    exchange_code           TEXT,
    market_class            TEXT,
    short_position          BIGINT NOT NULL,
    previous_short_position BIGINT,
    average_daily_volume    BIGINT,
    days_to_cover           NUMERIC,
    is_split                BOOLEAN NOT NULL,
    is_revised              BOOLEAN NOT NULL,
    PRIMARY KEY (file_id, line_no),
    CONSTRAINT ck_short_interest_positions
        CHECK (short_position >= 0 AND previous_short_position >= 0
               AND average_daily_volume >= 0 AND days_to_cover >= 0)
);

CREATE INDEX ix_short_interest_symbol ON landing.short_interest (symbol, file_id);

-- A share class by FINRA's spelling, for the match in mart.v_short_interest_versions.
CREATE INDEX ix_symbol_xref_share_class
    ON core.symbol_xref (translate(symbol, '.-', ''))
    WHERE symbol ~ '^[A-Z]+[.-][A-Z]$';

COMMENT ON TABLE landing.short_interest IS
    'The rows of FINRA''s short interest files, typed. Grain: (file_id, line_no). '
    'Rebuilt from landing.short_interest_file.content if ever needed.';
COMMENT ON COLUMN landing.short_interest.line_no IS
    'The line in the file, the header being line 1.';
COMMENT ON COLUMN landing.short_interest.symbol IS
    'The symbol as FINRA writes it (symbolCode).';
COMMENT ON COLUMN landing.short_interest.exchange_code IS
    'issuerServicesGroupExchangeCode, as published.';
COMMENT ON COLUMN landing.short_interest.market_class IS
    'marketClassCode, as published: NYSE, NNM and SC (Nasdaq), AMEX, ARCA, BZX, IEX, '
    'TXSE, OTC, OTCBB.';
COMMENT ON COLUMN landing.short_interest.short_position IS
    'Shares held short on the settlement date (currentShortPositionQuantity).';
COMMENT ON COLUMN landing.short_interest.previous_short_position IS
    'The previous cycle''s position as this file states it: adjusted when is_split '
    'or is_revised, so it can differ from what the previous file said.';
COMMENT ON COLUMN landing.short_interest.average_daily_volume IS
    'FINRA''s average daily share volume over the cycle.';
COMMENT ON COLUMN landing.short_interest.days_to_cover IS
    'short_position / average_daily_volume as FINRA publishes it: 1 for less than a '
    'day, and 999.99 at most, which is also what it writes for no volume.';
COMMENT ON COLUMN landing.short_interest.is_split IS
    'stockSplitFlag: the issue split within the cycle.';
COMMENT ON COLUMN landing.short_interest.is_revised IS
    'revisionFlag: the previous cycle''s position was revised.';

-- ---------------------------------------------------------------------------
-- The schedule
-- ---------------------------------------------------------------------------
CREATE FUNCTION mart.fn_short_interest_schedule(p_from date, p_to date)
RETURNS TABLE (settlement_date date, expected_date date)
LANGUAGE sql STABLE PARALLEL SAFE
AS $$
    WITH sessions AS (
        SELECT c.trade_date,
               lead(c.trade_date, 7) OVER (ORDER BY c.trade_date) AS expected_date
          FROM ref.trading_calendar c
         WHERE c.exchange_code = 'NYSE' AND c.is_open
           -- Whole months at the start; room for the publication at the end.
           AND c.trade_date BETWEEN date_trunc('month', p_from)::date AND p_to + 45
    ),
    settled AS (
        SELECT max(trade_date) FILTER (WHERE extract(day FROM trade_date) <= 15) AS mid,
               max(trade_date) AS month_end
          FROM sessions
         GROUP BY date_trunc('month', trade_date)
    )
    SELECT s.trade_date, s.expected_date
      FROM sessions s
      JOIN settled m ON s.trade_date IN (m.mid, m.month_end)
     WHERE s.trade_date BETWEEN p_from AND p_to
     ORDER BY s.trade_date
$$;

COMMENT ON FUNCTION mart.fn_short_interest_schedule(date, date) IS
    'The settlement dates FINRA collects short interest for, in a range: the last '
    'session on or before the 15th and the last of the month. expected_date is the '
    'seventh session after, when FINRA publishes the file. NULL where the trading '
    'calendar ends first.';

-- ---------------------------------------------------------------------------
-- The mart read seam (ADR 0009). Definer rights; never security_invoker.
-- ---------------------------------------------------------------------------
CREATE VIEW mart.v_short_interest_file AS
SELECT file_id, source, settlement_date, published_date, published_source,
       file_name, sha256, bytes, rows, rows_rejected, columns, last_modified,
       fetched_at, ingestion_run_id
  FROM landing.short_interest_file;

COMMENT ON VIEW mart.v_short_interest_file IS
    'The FINRA short interest files held, without their contents. Grain: file_id.';

CREATE VIEW mart.v_short_interest_versions AS
SELECT f.settlement_date,
       f.published_date,
       f.published_source,
       coalesce(
           (SELECT x.security_id
              FROM core.symbol_xref x
             WHERE x.symbol = i.symbol
                AND x.valid_from <= f.settlement_date
                AND (x.valid_to IS NULL OR x.valid_to >= f.settlement_date)
                AND (x.valid_from > DATE '1900-01-01'
                     OR EXISTS (SELECT 1 FROM core.daily_price p
                                 WHERE p.security_id = x.security_id
                                   AND p.trade_date <= f.settlement_date))
             ORDER BY x.valid_from DESC, x.is_primary DESC, x.security_id
             LIMIT 1),
           -- FINRA's BRKB is BRK.B or BRK-B.
           (SELECT x.security_id
              FROM core.symbol_xref x
             WHERE x.symbol ~ '^[A-Z]+[.-][A-Z]$'
                AND translate(x.symbol, '.-', '') = i.symbol
                AND x.valid_from <= f.settlement_date
                AND (x.valid_to IS NULL OR x.valid_to >= f.settlement_date)
                AND (x.valid_from > DATE '1900-01-01'
                     OR EXISTS (SELECT 1 FROM core.daily_price p
                                 WHERE p.security_id = x.security_id
                                   AND p.trade_date <= f.settlement_date))
             ORDER BY x.valid_from DESC, x.is_primary DESC, x.security_id
             LIMIT 1)
       ) AS security_id,
       i.symbol,
       i.issue_name,
       i.exchange_code,
       i.market_class,
       i.short_position,
       i.previous_short_position,
       i.average_daily_volume,
       i.days_to_cover,
       i.is_split,
       i.is_revised,
       f.file_id,
       i.line_no,
       f.ingestion_run_id
  FROM landing.short_interest_file f
  JOIN landing.short_interest i USING (file_id);

COMMENT ON VIEW mart.v_short_interest_versions IS
    'FINRA short interest, every row of every version of a file. Grain: (file_id, '
    'line_no). security_id is the security that held the symbol on the settlement '
    'date, NULL when fafnir holds none. Known from published_date, not from '
    'settlement_date.';

CREATE VIEW mart.v_short_interest AS
SELECT v.*
  FROM mart.v_short_interest_versions v
 WHERE v.file_id = (SELECT l.file_id
                      FROM landing.short_interest_file l
                     WHERE l.settlement_date = v.settlement_date
                     ORDER BY l.published_date DESC, l.file_id DESC
                     LIMIT 1);

COMMENT ON VIEW mart.v_short_interest IS
    'FINRA short interest, the latest version of each settlement date. Today''s '
    'knowledge: for what was known on a date use mart.fn_short_interest_as_of.';

CREATE FUNCTION mart.fn_short_interest_as_of(p_as_of date)
RETURNS SETOF mart.v_short_interest_versions
LANGUAGE sql STABLE PARALLEL SAFE
AS $$
    WITH known AS (
        SELECT DISTINCT ON (f.settlement_date) f.file_id
          FROM mart.v_short_interest_file f
         WHERE f.published_date <= p_as_of
         ORDER BY f.settlement_date, f.published_date DESC, f.file_id DESC
    )
    SELECT v.*
      FROM mart.v_short_interest_versions v
     WHERE v.file_id IN (SELECT k.file_id FROM known k)
$$;

COMMENT ON FUNCTION mart.fn_short_interest_as_of(date) IS
    'FINRA short interest as known on a date: for each settlement date the latest '
    'version published on or before it, and no file first published after it.';

GRANT SELECT ON mart.v_short_interest_file, mart.v_short_interest_versions,
                mart.v_short_interest
    TO fafnir_read, fafnir_app, fafnir_ops;
REVOKE ALL ON FUNCTION mart.fn_short_interest_schedule(date, date) FROM PUBLIC;
REVOKE ALL ON FUNCTION mart.fn_short_interest_as_of(date) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mart.fn_short_interest_schedule(date, date)
    TO fafnir_read, fafnir_app, fafnir_ops;
GRANT EXECUTE ON FUNCTION mart.fn_short_interest_as_of(date)
    TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
