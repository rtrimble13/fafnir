-- 0062_indicator_serving.up.sql
-- What serving the indicator reads needs (EI-6: `duk macro`, the HTTP API and MCP;
-- ADR 0033 §6, ADR 0034 §4; refs #341, #342).
--
--   mart.v_indicator_release_calendar   the release calendar as a reader sees it:
--                                       one row per release and date, with the
--                                       series the release publishes. `duk macro
--                                       calendar` and the MCP tool read it; the
--                                       read tiers have no USAGE on core, so
--                                       core.indicator_release_date was unread.
--   mart.v_indicator_licence            each series' licence and note, and how
--                                       it is served: a derived series as its
--                                       most restrictive input (ADR 0034 §4),
--                                       computed in one place for duk, the API
--                                       and MCP.
--   ops.api_key.serves_third_party      whether the key is the owner's own and is
--                                       served third_party indicator series
--                                       (ADR 0034 §4). Every key issued before is
--                                       false: it is withheld them, never served
--                                       them by default. No default after this
--                                       migration: `fafnir api key create` states
--                                       it on every insert.
--
-- The column is added with a constant default, which PostgreSQL records in the
-- catalogue without rewriting a row, then the default is dropped (0060's pattern).
-- ops.api_key keeps its grants: fafnir_ops stays revoked (0046), and the role the
-- API serves as reads the table, so it reads the new column. No existing view
-- or function is replaced, and nothing in the Treasury objects, the vintage tables
-- or the read functions changes.

BEGIN;

-- ---------------------------------------------------------------------------
-- The release calendar
-- ---------------------------------------------------------------------------
CREATE VIEW mart.v_indicator_release_calendar AS
SELECT d.release_date, r.source, r.source_release_id, r.name AS release_name,
       r.press_release, d.kind, d.kind_source,
       ARRAY(SELECT s.code
               FROM core.indicator_series s
              WHERE s.release_id = r.release_id
              ORDER BY s.code COLLATE "C") AS codes,
       d.landing_id, d.ingestion_run_id, d.loaded_at
  FROM core.indicator_release_date d
  JOIN core.indicator_release r USING (release_id);

COMMENT ON VIEW mart.v_indicator_release_calendar IS
    'Release dates (core.indicator_release_date) with their release '
    '(core.indicator_release) and the registry''s series that release publishes '
    'now (codes, sorted). Grain: (source, source_release_id, release_date). FRED '
    'lists scheduled future dates too, and a date is a schedule, not a guarantee '
    'that data is available on it. kind is regular, annual or benchmark where a '
    'reviewed file says so, else NULL. Read in an explicit range (ADR 0033 §6).';

GRANT SELECT ON mart.v_indicator_release_calendar TO fafnir_read, fafnir_app, fafnir_ops;

-- ---------------------------------------------------------------------------
-- Each series' licence as served
-- ---------------------------------------------------------------------------
-- A derived series is served as its most restrictive input (ADR 0034 §4): its
-- indicator inputs ('indicator:CODE'), followed to the stored series they reach,
-- and, for a composite, every series that is a member of it (composite) or was
-- ever classified (record of use) into its panel: the wider set, so that a
-- change of membership over time never serves a restricted member's value. A
-- Treasury input ('treasury:CODE') is a U.S. government work: public.
CREATE VIEW mart.v_indicator_licence AS
WITH RECURSIVE reach (code, reached) AS (
    SELECT s.code, s.code
      FROM core.indicator_series s
    UNION
    SELECT r.code, i.code
      FROM reach r
      JOIN core.indicator_series p ON p.code = r.reached
     CROSS JOIN LATERAL (
            SELECT substr(x, length('indicator:') + 1) AS code
              FROM unnest(p.inputs) AS x
             WHERE x LIKE 'indicator:%'
            UNION
            SELECT m.code
              FROM core.indicator_series m
             WHERE p.composite_of IS NOT NULL
               AND m.composite = p.composite_of
            UNION
            SELECT m.code
              FROM core.indicator_classification c
              JOIN core.indicator_series m ON m.indicator_id = c.indicator_id
             WHERE p.composite_of IS NOT NULL
               AND c.is_record_of_use
               AND c.panel = p.composite_of
           ) AS i
)
SELECT s.code, s.licence, s.licence_note,
       CASE WHEN bool_or(t.licence = 'third_party') THEN 'third_party'
            ELSE 'public' END AS served_as,
       COALESCE(array_agg(DISTINCT t.code COLLATE "C")
                    FILTER (WHERE t.licence = 'third_party' AND t.code <> s.code),
                '{}') AS third_party_inputs
  FROM core.indicator_series s
  JOIN reach r ON r.code = s.code
  JOIN core.indicator_series t ON t.code = r.reached
 GROUP BY s.code, s.licence, s.licence_note;

COMMENT ON VIEW mart.v_indicator_licence IS
    'Each series'' licence (ADR 0034 §4) and how it is served. Grain: code. '
    'licence and licence_note are the registry''s; served_as is third_party when '
    'the series is third_party or reaches a third_party series through its '
    'derivation''s inputs or, for a composite, a member or any series ever '
    'classified into its panel (named in '
    'third_party_inputs), else public. The HTTP API serves a third_party one to a '
    'key with serves_third_party only, and MCP only when its server is started with '
    '--third-party; otherwise it is withheld and reported as withheld (EI-6).';

GRANT SELECT ON mart.v_indicator_licence TO fafnir_read, fafnir_app, fafnir_ops;

-- ---------------------------------------------------------------------------
-- Which keys are the owner's own
-- ---------------------------------------------------------------------------
ALTER TABLE ops.api_key ADD COLUMN serves_third_party BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE ops.api_key ALTER COLUMN serves_third_party DROP DEFAULT;

COMMENT ON COLUMN ops.api_key.serves_third_party IS
    'Whether the key is the owner''s own, and so is served third_party indicator '
    'series and series derived from one (ADR 0034 §4). false: such a series is '
    'withheld from the key''s reads and reported as withheld. Set when the key is '
    'issued (`fafnir api key create --third-party`) and never changed: a key that '
    'should change is revoked and another issued. Keys issued before migration 0062 '
    'are false. No default: every insert states it.';

COMMIT;
