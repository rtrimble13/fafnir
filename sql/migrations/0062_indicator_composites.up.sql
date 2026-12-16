-- 0062_indicator_composites.up.sql
-- The composites cb_style_v1 (ADR 0033 §5; milestone EI-13 of
-- doc/plans/indicators-roadmap.md, rtrimble13/fafnir#347). R-IDs EI-R1, EI-R3, EI-R4.
--
-- A composite (EI_LEADING, EI_COINCIDENT, EI_LAGGING) is computed by
-- `fafnir indicators composite update` (fafnir.indicators.composite) as of every
-- date on which a member gained a vintage, and its values are stored as
-- change-only rows of core.indicator_vintage: vintage_source 'derived',
-- realtime_start the as-of date, available_on the day before it (the latest member
-- availability in the set read), derivation_version the method's version
-- (cb_style_v1 is 1). This migration adds what the vintage table cannot hold, and
-- lets the reads serve the stored rows:
--
--   core.indicator_composite_computation  one row per composite and as-of date
--                                         computed, whether or not it stored a row:
--                                         the method version, the members, the base,
--                                         and the high-water marks of what it read
--   core.indicator_composite_read         per computation and input, what was read:
--                                         vintages in the set, observations, the
--                                         highest vintage id, the latest
--                                         availability, winners dated by a lag rule
--   core.indicator_composite_value        per stored composite row: its computation,
--                                         members present of the total, and why a
--                                         month has no value
--   core.fn_indicator_purge               replaced: a composite's rows go with it,
--                                         and a member a stored composite read is
--                                         refused
--   mart.v_indicator_composite_*          the three tables, for the read tiers
--   mart.fn_indicator_composite_version   cb_style_v1 -> 1
--   mart.fn_indicator_composite_value     one month of a composite as known
--   mart.fn_indicator_value, _obs_dates, _last_obs, _vintages, _panel_members and
--   mart.v_indicator_latest               replaced: composites are served
--   mart.v_indicator_series               replaced: a composite's method version
--
-- Lineage: what a computation read (EI-R4)
-- ----------------------------------------
-- A composite's value for one month depends on every member vintage read as of
-- its date (the expanding window and the rebase reach back to the start), so a
-- list of vintage ids per stored row would repeat the member history row by row:
-- about 10^9 ids for the full history. A computation instead records the set as a
-- rule that names it exactly: every vintage of its inputs with available_on before
-- as_of and vintage_id at most vintage_high_water (and every Treasury rate of an
-- input with vintage_date before as_of and loaded_at at most
-- treasury_loaded_through). The vintage table is append-only, so that set never
-- changes; core.indicator_composite_read records its size per input as the check
-- that it did not, and `composite rebuild --verify` recomputes from it.
--
-- Append-only, as every indicator table: UPDATE and DELETE are refused by
-- core.tg_indicator_append_only, except within the operator's purge of the
-- composite.

BEGIN;

-- ---------------------------------------------------------------------------
-- core.indicator_composite_computation
-- ---------------------------------------------------------------------------
CREATE TABLE core.indicator_composite_computation (
    computation_id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    indicator_id             BIGINT NOT NULL
                             REFERENCES core.indicator_series (indicator_id),
    derivation_version       INTEGER NOT NULL
                             CONSTRAINT ck_indicator_composite_computation_version
                                 CHECK (derivation_version > 0),
    as_of                    DATE NOT NULL,
    vintage_high_water       BIGINT NOT NULL,
    treasury_loaded_through  TIMESTAMPTZ,
    members                  TEXT[] NOT NULL
                             CONSTRAINT ck_indicator_composite_computation_members
                                 CHECK (cardinality(members) > 0),
    base                     TEXT NOT NULL
                             CONSTRAINT ck_indicator_composite_computation_base
                                 CHECK (base IN ('base_year', 'first_month', 'none')),
    base_month               DATE,
    rows_stored              INTEGER NOT NULL
                             CONSTRAINT ck_indicator_composite_computation_rows
                                 CHECK (rows_stored >= 0),
    ingestion_run_id         BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    computed_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ux_indicator_composite_computation
        UNIQUE (indicator_id, derivation_version, as_of),
    CONSTRAINT ck_indicator_composite_computation_base_month
        CHECK ((base = 'none') = (base_month IS NULL))
);

-- `composite rebuild --verify` finds the first computation that could read a
-- vintage by its id (or a Treasury rate by its load time): the marks rise with
-- as_of. One index probe per vintage, about a million of them.
CREATE INDEX ix_indicator_composite_computation_high_water
    ON core.indicator_composite_computation
       (indicator_id, derivation_version, vintage_high_water, as_of);
CREATE INDEX ix_indicator_composite_computation_treasury
    ON core.indicator_composite_computation
       (indicator_id, derivation_version, treasury_loaded_through, as_of)
    WHERE treasury_loaded_through IS NOT NULL;

COMMENT ON TABLE core.indicator_composite_computation IS
    'One composite computed as of one date (ADR 0033 §5, EI-13). Grain: '
    '(indicator_id, derivation_version, as_of). Written by `fafnir indicators '
    'composite update` for every date on which a member gained a vintage, whether or '
    'not the composite changed (rows_stored 0). The set it read is every vintage of '
    'its inputs with available_on < as_of and vintage_id <= vintage_high_water (and '
    'every Treasury rate with vintage_date < as_of and loaded_at <= '
    'treasury_loaded_through): exact, because the vintage table is append-only. '
    'Append-only.';
COMMENT ON COLUMN core.indicator_composite_computation.computation_id IS
    'The computation''s id, in the order written.';
COMMENT ON COLUMN core.indicator_composite_computation.indicator_id IS 'The composite.';
COMMENT ON COLUMN core.indicator_composite_computation.derivation_version IS
    'The method''s version (cb_style_v1 is 1); its rows carry the same.';
COMMENT ON COLUMN core.indicator_composite_computation.as_of IS
    'The date the composite is computed as of: every value read was available '
    'before it. The realtime_start of every row it stored.';
COMMENT ON COLUMN core.indicator_composite_computation.vintage_high_water IS
    'The highest vintage_id the computation could read: a vintage loaded after it '
    '(a higher id) is read from the next computation on, never into this one, so a '
    'late load never rewrites a stored as-of value.';
COMMENT ON COLUMN core.indicator_composite_computation.treasury_loaded_through IS
    'For a composite with a Treasury input (T10YFF''s DGS10), the latest loaded_at of '
    'the Treasury rates it could read. NULL with none.';
COMMENT ON COLUMN core.indicator_composite_computation.members IS
    'The members, in byte order: a change of membership is a change of method, so '
    'the update refuses to continue a history whose members differ.';
COMMENT ON COLUMN core.indicator_composite_computation.base IS
    'What the levels are relative to: base_year (100 at the base year''s average, '
    'once every month of it is computed), first_month (100 in the month before the '
    'first computed change, until then), none (nothing computed yet).';
COMMENT ON COLUMN core.indicator_composite_computation.base_month IS
    'The first month of the base year (base_year) or the month the chain starts '
    'from (first_month). NULL with base none.';
COMMENT ON COLUMN core.indicator_composite_computation.rows_stored IS
    'How many vintage rows it stored: the months whose value, members present or '
    'null reason changed. 0 when nothing changed.';
COMMENT ON COLUMN core.indicator_composite_computation.ingestion_run_id IS
    'The `composite update` run that wrote it (ops.ingestion_run).';
COMMENT ON COLUMN core.indicator_composite_computation.computed_at IS
    'When it was written.';

CREATE TRIGGER tg_indicator_composite_computation_append_only
    BEFORE UPDATE OR DELETE ON core.indicator_composite_computation
    FOR EACH ROW EXECUTE FUNCTION core.tg_indicator_append_only();

-- ---------------------------------------------------------------------------
-- core.indicator_composite_read
-- ---------------------------------------------------------------------------
CREATE TABLE core.indicator_composite_read (
    computation_id     BIGINT NOT NULL
                       REFERENCES core.indicator_composite_computation (computation_id),
    indicator_id       BIGINT NOT NULL
                       REFERENCES core.indicator_series (indicator_id),
    input              TEXT NOT NULL
                       CONSTRAINT ck_indicator_composite_read_input
                           CHECK (input ~ '^(indicator|treasury):[A-Z][A-Z0-9_]*$'),
    vintages_read      INTEGER NOT NULL
                       CONSTRAINT ck_indicator_composite_read_vintages
                           CHECK (vintages_read >= 0),
    observations       INTEGER NOT NULL
                       CONSTRAINT ck_indicator_composite_read_observations
                           CHECK (observations >= 0 AND observations <= vintages_read),
    max_vintage_id     BIGINT,
    last_available_on  DATE,
    dated_by_rule      INTEGER NOT NULL
                       CONSTRAINT ck_indicator_composite_read_dated
                           CHECK (dated_by_rule >= 0 AND dated_by_rule <= observations),
    dated_until        DATE,
    CONSTRAINT ck_indicator_composite_read_dated_until
        CHECK ((dated_by_rule = 0) = (dated_until IS NULL)
               AND (dated_until IS NULL OR last_available_on IS NOT NULL)),
    PRIMARY KEY (computation_id, input)
);

COMMENT ON TABLE core.indicator_composite_read IS
    'What one composite computation read from one input (EI-R4). Grain: '
    '(computation_id, input). The set is named by the computation''s rule; these '
    'counts are the check that it is the set rebuilt from the vintage table now.';
COMMENT ON COLUMN core.indicator_composite_read.computation_id IS 'The computation.';
COMMENT ON COLUMN core.indicator_composite_read.indicator_id IS
    'The composite (the computation''s), for the purge.';
COMMENT ON COLUMN core.indicator_composite_read.input IS
    'indicator:CODE (a stored member, or a stored input of a derived member) or '
    'treasury:SERIES (a Treasury leg of a derived member).';
COMMENT ON COLUMN core.indicator_composite_read.vintages_read IS
    'Vintages of the input in the set read (every one, not only the winners).';
COMMENT ON COLUMN core.indicator_composite_read.observations IS
    'Observations they cover: one winning vintage each.';
COMMENT ON COLUMN core.indicator_composite_read.max_vintage_id IS
    'The highest vintage_id read; NULL for a Treasury input.';
COMMENT ON COLUMN core.indicator_composite_read.last_available_on IS
    'The latest availability read (a Treasury rate''s vintage_date).';
COMMENT ON COLUMN core.indicator_composite_read.dated_by_rule IS
    'Winners that were lag_rule rows not yet ordinary as of the date (as_of on or '
    'before their realtime_start): values the dated mode serves and a strict read '
    'would not (ADR 0032 §4).';
COMMENT ON COLUMN core.indicator_composite_read.dated_until IS
    'The latest realtime_start among those dated winners (NULL when there are '
    'none): a strict read of the composite as of a date on or before it, served by '
    'this computation, is a gap; after it the same values are ordinary.';

CREATE TRIGGER tg_indicator_composite_read_append_only
    BEFORE UPDATE OR DELETE ON core.indicator_composite_read
    FOR EACH ROW EXECUTE FUNCTION core.tg_indicator_append_only();

-- ---------------------------------------------------------------------------
-- core.indicator_composite_value
-- ---------------------------------------------------------------------------
CREATE TABLE core.indicator_composite_value (
    vintage_id       BIGINT PRIMARY KEY
                     REFERENCES core.indicator_vintage (vintage_id),
    indicator_id     BIGINT NOT NULL
                     REFERENCES core.indicator_series (indicator_id),
    computation_id   BIGINT NOT NULL
                     REFERENCES core.indicator_composite_computation (computation_id),
    members_present  SMALLINT NOT NULL
                     CONSTRAINT ck_indicator_composite_value_present
                         CHECK (members_present >= 0),
    members_total    SMALLINT NOT NULL
                     CONSTRAINT ck_indicator_composite_value_total
                         CHECK (members_total > 0),
    null_reason      TEXT
                     CONSTRAINT ck_indicator_composite_value_null_reason
                         CHECK (null_reason IN ('members_below_share', 'after_gap')),
    CONSTRAINT ck_indicator_composite_value_count
        CHECK (members_present <= members_total)
);

CREATE INDEX ix_indicator_composite_value_computation
    ON core.indicator_composite_value (computation_id);

COMMENT ON TABLE core.indicator_composite_value IS
    'Per stored composite row (core.indicator_vintage, vintage_source derived): the '
    'computation that wrote it, how many members had a value that month (ADR 0033 '
    '§5: the count is a column), and why a month has none. Grain: vintage_id.';
COMMENT ON COLUMN core.indicator_composite_value.vintage_id IS
    'The composite''s row in core.indicator_vintage.';
COMMENT ON COLUMN core.indicator_composite_value.indicator_id IS 'The composite.';
COMMENT ON COLUMN core.indicator_composite_value.computation_id IS
    'The computation that wrote it; its as_of is the row''s realtime_start.';
COMMENT ON COLUMN core.indicator_composite_value.members_present IS
    'Members with a standardised change that month, as known at the date.';
COMMENT ON COLUMN core.indicator_composite_value.members_total IS
    'The composite''s members.';
COMMENT ON COLUMN core.indicator_composite_value.null_reason IS
    'Why the month has no value (value_text "."): members_below_share (fewer than '
    'min_member_share of the members present) or after_gap (the index cannot be '
    'linked across an earlier month it could not compute). NULL when it has one.';

-- A value row belongs to its computation: the same composite, method version and
-- date, and a derived row.
CREATE FUNCTION core.tg_indicator_composite_value_check() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    c  record;
    v  record;
BEGIN
    SELECT * INTO c FROM core.indicator_composite_computation
     WHERE computation_id = NEW.computation_id;
    SELECT * INTO v FROM core.indicator_vintage WHERE vintage_id = NEW.vintage_id;
    IF c.indicator_id IS DISTINCT FROM NEW.indicator_id
       OR v.indicator_id IS DISTINCT FROM NEW.indicator_id
       OR v.vintage_source IS DISTINCT FROM 'derived'
       OR v.derivation_version IS DISTINCT FROM c.derivation_version
       OR v.realtime_start IS DISTINCT FROM c.as_of
       OR (v.value IS NULL) IS DISTINCT FROM (NEW.null_reason IS NOT NULL) THEN
        RAISE EXCEPTION
            'composite value % does not belong to computation %: the composite, '
            'method version and date must agree, and a month has a null reason '
            'exactly when it has no value', NEW.vintage_id, NEW.computation_id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER tg_indicator_composite_value_check
    BEFORE INSERT ON core.indicator_composite_value
    FOR EACH ROW EXECUTE FUNCTION core.tg_indicator_composite_value_check();

CREATE TRIGGER tg_indicator_composite_value_append_only
    BEFORE UPDATE OR DELETE ON core.indicator_composite_value
    FOR EACH ROW EXECUTE FUNCTION core.tg_indicator_append_only();

-- The read's input names its composite's computation.
CREATE FUNCTION core.tg_indicator_composite_read_check() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM core.indicator_composite_computation c
                    WHERE c.computation_id = NEW.computation_id
                      AND c.indicator_id = NEW.indicator_id) THEN
        RAISE EXCEPTION
            'composite read %: its composite is not its computation''s',
            NEW.computation_id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER tg_indicator_composite_read_check
    BEFORE INSERT ON core.indicator_composite_read
    FOR EACH ROW EXECUTE FUNCTION core.tg_indicator_composite_read_check();

-- ---------------------------------------------------------------------------
-- The purge: a composite's rows go with it; a member a stored composite read
-- stays until the composite goes (ADR 0031 §3)
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION core.fn_indicator_purge(
    p_code text, p_actor text, p_reason text, p_authorisation text DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    v_id       BIGINT;
    v_state    TEXT;
    v_users    TEXT;
    v_vintage  BIGINT;
    v_landing  BIGINT;
    v_class    BIGINT;
    v_life     BIGINT;
    v_cvalue   BIGINT;
    v_cread    BIGINT;
    v_ccomp    BIGINT;
    v_counts   JSONB;
BEGIN
    SELECT indicator_id INTO v_id FROM core.indicator_series WHERE code = p_code;
    IF v_id IS NULL THEN
        RAISE EXCEPTION 'no indicator series %', p_code
            USING ERRCODE = 'no_data_found';
    END IF;
    SELECT state INTO v_state FROM core.indicator_lifecycle
     WHERE indicator_id = v_id ORDER BY effective_from DESC LIMIT 1;
    IF v_state IS DISTINCT FROM 'retired' THEN
        RAISE EXCEPTION
            'indicator % is %, not retired: retire it first (ADR 0031 §3)',
            p_code, coalesce(v_state, 'without a lifecycle')
            USING ERRCODE = 'restrict_violation';
    END IF;
    SELECT string_agg(code, ', ' ORDER BY code) INTO v_users
      FROM core.indicator_series
     WHERE ('indicator:' || p_code) = ANY (inputs);
    IF v_users IS NOT NULL THEN
        RAISE EXCEPTION
            'indicator % is an input of %: purge or re-derive those first', p_code, v_users
            USING ERRCODE = 'restrict_violation';
    END IF;
    -- A stored composite's computations name what they read by rule; purging a
    -- member (or a stored input of one) would leave them unrebuildable.
    SELECT string_agg(DISTINCT s.code, ', ' ORDER BY s.code) INTO v_users
      FROM core.indicator_composite_read r
      JOIN core.indicator_series s ON s.indicator_id = r.indicator_id
     WHERE r.input = 'indicator:' || p_code;
    IF v_users IS NOT NULL THEN
        RAISE EXCEPTION
            'indicator % was read by the stored composite %: purge the composite '
            'first', p_code, v_users
            USING ERRCODE = 'restrict_violation';
    END IF;

    PERFORM set_config('fafnir.indicator_purge', v_id::text, true);
    DELETE FROM core.indicator_composite_value WHERE indicator_id = v_id;
    GET DIAGNOSTICS v_cvalue = ROW_COUNT;
    DELETE FROM core.indicator_composite_read WHERE indicator_id = v_id;
    GET DIAGNOSTICS v_cread = ROW_COUNT;
    DELETE FROM core.indicator_composite_computation WHERE indicator_id = v_id;
    GET DIAGNOSTICS v_ccomp = ROW_COUNT;
    DELETE FROM core.indicator_vintage WHERE indicator_id = v_id;
    GET DIAGNOSTICS v_vintage = ROW_COUNT;
    DELETE FROM landing.economic_payload WHERE indicator_id = v_id;
    GET DIAGNOSTICS v_landing = ROW_COUNT;
    DELETE FROM core.indicator_classification WHERE indicator_id = v_id;
    GET DIAGNOSTICS v_class = ROW_COUNT;
    DELETE FROM core.indicator_lifecycle WHERE indicator_id = v_id;
    GET DIAGNOSTICS v_life = ROW_COUNT;
    DELETE FROM core.indicator_series WHERE indicator_id = v_id;
    PERFORM set_config('fafnir.indicator_purge', '', true);

    v_counts := jsonb_build_object(
        'core.indicator_vintage', v_vintage,
        'landing.economic_payload', v_landing,
        'core.indicator_classification', v_class,
        'core.indicator_lifecycle', v_life,
        'core.indicator_series', 1);
    IF v_ccomp > 0 THEN
        v_counts := v_counts || jsonb_build_object(
            'core.indicator_composite_value', v_cvalue,
            'core.indicator_composite_read', v_cread,
            'core.indicator_composite_computation', v_ccomp);
    END IF;
    INSERT INTO core.indicator_event
        (actor, authorisation, command, action, code, indicator_id, change, reason)
    VALUES
        (p_actor, p_authorisation, 'purge', 'purge', p_code, v_id,
         jsonb_build_object('deleted', v_counts), p_reason);
    RETURN v_counts;
END
$$;

COMMENT ON FUNCTION core.fn_indicator_purge(text, text, text, text) IS
    'The operator''s purge of one retired indicator series (ADR 0031 §3): deletes '
    'its vintages, landed documents, classification and lifecycle records, a '
    'composite''s computations, reads and values (0062), and its registry row, '
    'writes a purge event, and returns the rows deleted per table. Refuses a series '
    'another names as an input, or that a stored composite read. The only path that '
    'deletes from the append-only tables. Called by `fafnir indicators purge`, which '
    'first requires a logical dump taken after the series'' last write. EXECUTE: '
    'fafnir_ingest only; never an agent''s role.';

REVOKE ALL ON FUNCTION core.tg_indicator_composite_value_check() FROM PUBLIC;
REVOKE ALL ON FUNCTION core.tg_indicator_composite_read_check() FROM PUBLIC;

-- ---------------------------------------------------------------------------
-- mart: the composite tables, for the read tiers
-- ---------------------------------------------------------------------------
CREATE VIEW mart.v_indicator_composite_computation AS
SELECT c.computation_id, s.code, c.derivation_version, c.as_of,
       c.vintage_high_water, c.treasury_loaded_through, c.members, c.base,
       c.base_month, c.rows_stored, c.ingestion_run_id, c.computed_at,
       (SELECT max(r.dated_until) FROM core.indicator_composite_read r
         WHERE r.computation_id = c.computation_id) AS dated_until
  FROM core.indicator_composite_computation c
  JOIN core.indicator_series s USING (indicator_id);

COMMENT ON VIEW mart.v_indicator_composite_computation IS
    'Every composite computation (core.indicator_composite_computation), with its '
    'code, and the latest realtime_start of a winner it read that a lag rule dated '
    '(dated_until; NULL: none). A read as of a date that this computation serves is '
    'in the dated mode while the date is on or before dated_until. Grain: '
    'computation_id.';

CREATE VIEW mart.v_indicator_composite_read AS
SELECT r.computation_id, s.code, c.as_of, r.input, r.vintages_read, r.observations,
       r.max_vintage_id, r.last_available_on, r.dated_by_rule, r.dated_until
  FROM core.indicator_composite_read r
  JOIN core.indicator_composite_computation c USING (computation_id)
  JOIN core.indicator_series s ON s.indicator_id = r.indicator_id;

COMMENT ON VIEW mart.v_indicator_composite_read IS
    'What each composite computation read, per input '
    '(core.indicator_composite_read): the lineage of a stored composite value '
    '(EI-R4). Grain: (computation_id, input).';

CREATE VIEW mart.v_indicator_composite_value AS
SELECT v.vintage_id, s.code, v.obs_date, v.period_end, v.realtime_start,
       v.available_on, v.value_text, v.value, v.derivation_version,
       x.members_present, x.members_total, x.null_reason, x.computation_id
  FROM core.indicator_composite_value x
  JOIN core.indicator_vintage v USING (vintage_id)
  JOIN core.indicator_series s ON s.indicator_id = x.indicator_id;

COMMENT ON VIEW mart.v_indicator_composite_value IS
    'Every stored composite row with its members present, null reason and '
    'computation. Grain: vintage_id. Not a read in itself: a composite is read as '
    'of a date or latest like any series (mart.fn_indicator_as_of).';

-- ---------------------------------------------------------------------------
-- mart: serving the composites
-- ---------------------------------------------------------------------------
-- The registry as a reader sees it, now with a composite's method version: the
-- registry keeps it NULL (the method's name carries it, 0057), and every read
-- labels a composite's rows with the version they were computed by. The one
-- table from method name to version, mirrored by
-- fafnir.indicators.composite.DERIVATIONS (a test holds them equal).
CREATE OR REPLACE VIEW mart.v_indicator_series AS
SELECT s.indicator_id, s.code, s.source, s.source_code, s.title, s.units,
       s.frequency, s.seasonal_adjustment, s.geography, s.tier, s.licence,
       s.release_time_et, s.lag_rule_days, s.derivation,
       CASE WHEN s.composite_of IS NULL THEN s.derivation_version
            ELSE CASE s.derivation WHEN 'cb_style_v1' THEN 1 END
       END AS derivation_version,
       s.inputs, s.composite_of
  FROM core.indicator_series s;

COMMENT ON VIEW mart.v_indicator_series IS
    'The indicator registry as a reader sees it (core.indicator_series). Grain: '
    'code. Licence is the series'' (ADR 0034): a third_party series is served to the '
    'owner''s own keys only, which the API enforces (EI-6, #342). A composite''s '
    'derivation_version is its method''s (cb_style_v1 is 1; 0062), NULL for a method '
    'this database does not know.';

CREATE FUNCTION mart.fn_indicator_composite_version(p_code text) RETURNS integer
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT s.derivation_version
      FROM mart.v_indicator_series s
     WHERE s.code = p_code AND s.composite_of IS NOT NULL
$$;

COMMENT ON FUNCTION mart.fn_indicator_composite_version(text) IS
    'A composite''s method version (cb_style_v1 is 1): the derivation_version of '
    'the rows its reads serve. NULL for a series that is not a composite or a '
    'method this database does not know.';

-- One month of a composite as known before p_before (NULL: latest). The
-- composite is stored in the dated mode: a read as of p_before is served by the
-- latest computation dated on or before it (the rows are change-only, so the
-- month's row may be older), and when that computation read a winner a lag rule
-- still dated on p_before (p_before <= its dated_until) the value is dated, and
-- a strict read is a gap (ADR 0032 §4).
CREATE FUNCTION mart.fn_indicator_composite_value(
    p_code text, p_obs date, p_before date, p_strict boolean
) RETURNS mart.indicator_value
LANGUAGE plpgsql STABLE PARALLEL SAFE AS $$
DECLARE
    r      record;
    v_out  mart.indicator_value;
    v_ver  integer := mart.fn_indicator_composite_version(p_code);
    v_end  date;
    v_until date;
BEGIN
    SELECT x.* INTO r
      FROM mart.v_indicator_composite_value x
     WHERE x.code = p_code AND x.obs_date = p_obs AND x.derivation_version = v_ver
       AND (p_before IS NULL OR x.available_on < p_before)
     ORDER BY x.available_on DESC, x.realtime_start DESC, x.vintage_id DESC
     LIMIT 1;
    IF r.vintage_id IS NULL THEN
        RETURN NULL;
    END IF;
    SELECT min(w.realtime_start) INTO v_end
      FROM mart.v_indicator_composite_value w
     WHERE w.code = p_code AND w.obs_date = p_obs AND w.derivation_version = v_ver
       AND w.realtime_start > r.realtime_start
       AND (p_before IS NULL OR w.available_on < p_before);
    IF p_before IS NOT NULL THEN
        SELECT c.dated_until INTO v_until
          FROM mart.v_indicator_composite_computation c
         WHERE c.code = p_code AND c.derivation_version = v_ver
           AND c.as_of <= p_before
         ORDER BY c.as_of DESC
         LIMIT 1;
    END IF;
    IF p_before IS NOT NULL AND p_strict AND p_before <= v_until THEN
        v_out := ROW(r.obs_date, r.period_end, NULL::numeric, NULL::text, 'derived',
                     r.realtime_start, NULL::date, NULL::date, NULL::timestamptz,
                     false, true, false, NULL::text, ARRAY[r.vintage_id],
                     '{}'::bigint[], '{}'::bigint[], '{}'::text[], '{}'::text[]);
        RETURN v_out;
    END IF;
    v_out := ROW(r.obs_date, r.period_end, r.value, r.value_text, 'derived',
                 r.realtime_start, v_end, r.available_on, NULL::timestamptz,
                 coalesce(p_before <= v_until, false), false, false, NULL::text,
                 ARRAY[r.vintage_id], '{}'::bigint[], '{}'::bigint[], '{}'::text[],
                 '{}'::text[]);
    RETURN v_out;
END
$$;

COMMENT ON FUNCTION mart.fn_indicator_composite_value(text, date, date, boolean) IS
    'A building block: one month of a composite, its stored row of the current '
    'method version with the latest available_on before p_before (NULL: latest). '
    'vintage_ids names the composite row; its computation''s lineage is in '
    'mart.v_indicator_composite_read. A read served by a computation that read a '
    'winner a lag rule still dates on p_before is dated_by_rule, and a strict gap '
    'under strict.';

CREATE OR REPLACE FUNCTION mart.fn_indicator_value(
    p_kind text, p_code text, p_obs date, p_before date, p_strict boolean
) RETURNS mart.indicator_value
LANGUAGE plpgsql STABLE PARALLEL SAFE AS $$
DECLARE
    s      record;
    d      record;
    a      mart.indicator_value;
    b      mart.indicator_value;
    v      mart.indicator_value;
BEGIN
    IF p_kind = 'treasury' THEN
        RETURN mart.fn_indicator_treasury_value(p_code, p_obs, p_before);
    END IF;
    SELECT x.source, x.composite_of INTO s
      FROM mart.v_indicator_series x WHERE x.code = p_code;
    IF s.composite_of IS NOT NULL THEN
        RETURN mart.fn_indicator_composite_value(p_code, p_obs, p_before, p_strict);
    END IF;
    IF s.source IS DISTINCT FROM 'derived' THEN
        IF mart.fn_indicator_is_label(p_code, p_before) THEN
            v := mart.fn_indicator_stored_value(p_code, p_obs, p_before, false);
            RETURN mart.fn_indicator_label_value(p_code, v, p_before, p_strict);
        END IF;
        RETURN mart.fn_indicator_stored_value(p_code, p_obs, p_before, p_strict);
    END IF;

    d := mart.fn_indicator_derivation(p_code);
    a := mart.fn_indicator_value(d.a_kind, d.a_code, p_obs, p_before, p_strict);
    IF a.obs_date IS NULL THEN
        RETURN NULL;
    END IF;
    b := mart.fn_indicator_value(d.b_kind, d.b_code, p_obs, p_before, p_strict);
    IF b.obs_date IS NULL THEN
        RETURN NULL;
    END IF;
    v.obs_date := p_obs;
    v.period_end := greatest(a.period_end, b.period_end);
    v.vintage_source := 'derived';
    v.strict_gap := a.strict_gap OR b.strict_gap;
    v.dated_by_rule := a.dated_by_rule OR b.dated_by_rule;
    v.hindsight := a.hindsight OR b.hindsight;
    IF NOT v.strict_gap AND a.value IS NOT NULL AND b.value IS NOT NULL THEN
        IF d.op = '/' AND b.value = 0 THEN
            RAISE EXCEPTION '% on %: its divisor % is zero', p_code, p_obs, d.b_code
                USING ERRCODE = 'division_by_zero';
        END IF;
        v.value := CASE d.op WHEN '-' THEN a.value - b.value ELSE a.value / b.value END;
        v.value_text := v.value::text;
    END IF;
    -- Known once both legs are: the later availability, the later realtime start,
    -- and current until either leg's next vintage.
    IF NOT v.strict_gap THEN
        v.available_on := greatest(a.available_on, b.available_on);
        v.realtime_start := greatest(a.realtime_start, b.realtime_start);
        v.realtime_end := least(a.realtime_end, b.realtime_end);
    END IF;
    v.vintage_ids := a.vintage_ids || b.vintage_ids;
    v.landing_ids := a.landing_ids || b.landing_ids;
    v.ingestion_run_ids := a.ingestion_run_ids || b.ingestion_run_ids;
    v.treasury_inputs := a.treasury_inputs || b.treasury_inputs;
    v.nber_turns := a.nber_turns || b.nber_turns;
    RETURN v;
END
$$;

COMMENT ON FUNCTION mart.fn_indicator_value(text, text, date, date, boolean) IS
    'A building block of the indicator reads: one observation of a series (kind '
    'indicator or treasury) as known before p_before (NULL: latest), strict or not. '
    'A derived spread or ratio is computed from its legs as known at the same date: '
    'available_on and realtime_start are the later of the legs'', realtime_end the '
    'earlier. A composite is its stored row (mart.fn_indicator_composite_value, '
    '0062). NULL when the observation is not known.';

CREATE OR REPLACE FUNCTION mart.fn_indicator_obs_dates(
    p_kind text, p_code text, p_before date, p_start date, p_end date
) RETURNS SETOF date
LANGUAGE plpgsql STABLE PARALLEL SAFE AS $$
DECLARE
    s  record;
    d  record;
BEGIN
    IF p_kind = 'treasury' THEN
        RETURN QUERY
            SELECT DISTINCT t.obs_date
              FROM mart.v_treasury_rate_vintage t
             WHERE t.series_code = p_code
               AND (p_before IS NULL OR t.vintage_date < p_before)
               AND (p_start IS NULL OR t.obs_date >= p_start)
               AND (p_end IS NULL OR t.obs_date <= p_end);
        RETURN;
    END IF;
    SELECT x.source, x.composite_of INTO s
      FROM mart.v_indicator_series x WHERE x.code = p_code;
    IF s.composite_of IS NOT NULL THEN
        RETURN QUERY
            SELECT DISTINCT v.obs_date
              FROM mart.v_indicator_vintage v
             WHERE v.code = p_code
               AND v.derivation_version = mart.fn_indicator_composite_version(p_code)
               AND (p_before IS NULL OR v.available_on < p_before)
               AND (p_start IS NULL OR v.obs_date >= p_start)
               AND (p_end IS NULL OR v.obs_date <= p_end);
        RETURN;
    END IF;
    IF s.source IS DISTINCT FROM 'derived' THEN
        RETURN QUERY
            SELECT DISTINCT v.obs_date
              FROM mart.v_indicator_vintage v
             WHERE v.code = p_code AND v.derivation_version IS NULL
               AND (p_before IS NULL OR v.available_on < p_before)
               AND (p_start IS NULL OR v.obs_date >= p_start)
               AND (p_end IS NULL OR v.obs_date <= p_end);
        RETURN;
    END IF;
    d := mart.fn_indicator_derivation(p_code);
    RETURN QUERY
        SELECT x FROM mart.fn_indicator_obs_dates(d.a_kind, d.a_code, p_before,
                                                  p_start, p_end) x
        INTERSECT
        SELECT y FROM mart.fn_indicator_obs_dates(d.b_kind, d.b_code, p_before,
                                                  p_start, p_end) y;
END
$$;

COMMENT ON FUNCTION mart.fn_indicator_obs_dates(text, text, date, date, date) IS
    'A building block: the observation dates of a series known before p_before '
    '(NULL: any), within [p_start, p_end] (NULL: open). A derived series has an '
    'observation where both legs do; a composite, where a row of its current method '
    'version is known (0062).';

CREATE OR REPLACE FUNCTION mart.fn_indicator_last_obs(
    p_kind text, p_code text, p_before date, p_on date
) RETURNS date
LANGUAGE plpgsql STABLE PARALLEL SAFE AS $$
DECLARE
    s   record;
    d   record;
    x   date;
    y   date;
BEGIN
    IF p_kind = 'treasury' THEN
        SELECT t.obs_date INTO x
          FROM mart.v_treasury_rate_vintage t
         WHERE t.series_code = p_code AND t.obs_date <= p_on
           AND (p_before IS NULL OR t.vintage_date < p_before)
         ORDER BY t.obs_date DESC
         LIMIT 1;
        RETURN x;
    END IF;
    SELECT z.source, z.composite_of INTO s
      FROM mart.v_indicator_series z WHERE z.code = p_code;
    IF s.composite_of IS NOT NULL THEN
        SELECT v.obs_date INTO x
          FROM mart.v_indicator_vintage v
         WHERE v.code = p_code AND v.obs_date <= p_on
           AND v.derivation_version = mart.fn_indicator_composite_version(p_code)
           AND (p_before IS NULL OR v.available_on < p_before)
         ORDER BY v.obs_date DESC
         LIMIT 1;
        RETURN x;
    END IF;
    IF s.source IS DISTINCT FROM 'derived' THEN
        SELECT v.obs_date INTO x
          FROM mart.v_indicator_vintage v
         WHERE v.code = p_code AND v.obs_date <= p_on AND v.derivation_version IS NULL
           AND (p_before IS NULL OR v.available_on < p_before)
         ORDER BY v.obs_date DESC
         LIMIT 1;
        RETURN x;
    END IF;
    d := mart.fn_indicator_derivation(p_code);
    x := mart.fn_indicator_last_obs(d.a_kind, d.a_code, p_before, p_on);
    y := mart.fn_indicator_last_obs(d.b_kind, d.b_code, p_before, p_on);
    WHILE x IS NOT NULL AND y IS NOT NULL AND x <> y LOOP
        IF x > y THEN
            x := mart.fn_indicator_last_obs(d.a_kind, d.a_code, p_before, y);
        ELSE
            y := mart.fn_indicator_last_obs(d.b_kind, d.b_code, p_before, x);
        END IF;
    END LOOP;
    IF x IS NULL OR y IS NULL THEN
        RETURN NULL;
    END IF;
    RETURN x;
END
$$;

COMMENT ON FUNCTION mart.fn_indicator_last_obs(text, text, date, date) IS
    'A building block: the latest observation date of a series on or before p_on '
    'that is known before p_before (NULL: any). For a derived series, the latest '
    'date both legs hold; for a composite, its latest month known (0062).';

CREATE OR REPLACE VIEW mart.v_indicator_latest AS
SELECT s.code, x.obs_date, x.period_end, x.value, x.value_text, x.vintage_source,
       x.realtime_start, x.realtime_end, x.available_on, x.available_at,
       x.hindsight, x.label_basis, s.derivation_version, x.vintage_ids,
       x.landing_ids, x.ingestion_run_ids, x.treasury_inputs,
       'latest (revised)'::text AS read_basis
  FROM mart.v_indicator_series s
 CROSS JOIN LATERAL mart.fn_indicator_obs_dates('indicator', s.code, NULL, NULL,
                                                NULL) o
 CROSS JOIN LATERAL mart.fn_indicator_value('indicator', s.code, o, NULL, false) x;

COMMENT ON VIEW mart.v_indicator_latest IS
    'Every observation of every series at its latest vintage: the revised history, '
    'labelled ''latest (revised)'' in read_basis. A label read here is hindsight. A '
    'composite is its latest stored row (0062). Filter on code: a derived series is '
    'computed on read. Grain: (code, obs_date). For what was known on a date use '
    'mart.fn_indicator_as_of.';

CREATE OR REPLACE FUNCTION mart.fn_indicator_vintages(
    p_codes text[], p_as_of date, p_latest boolean, p_start date, p_end date
)
RETURNS TABLE (
    code              text,
    obs_date          date,
    period_end        date,
    realtime_start    date,
    realtime_end      date,
    value             numeric,
    value_text        text,
    vintage_source    text,
    available_on      date,
    available_at      timestamptz,
    dated_by_rule     boolean,
    release_date_id   bigint,
    vintage_id        bigint,
    landing_id        bigint,
    ingestion_run_id  bigint
)
LANGUAGE plpgsql STABLE PARALLEL SAFE AS $$
DECLARE
    v_codes    text[];
    v_derived  text;
BEGIN
    v_codes := mart.fn_indicator_read_codes(p_codes, p_as_of, p_latest,
                                            CASE WHEN p_as_of IS NULL THEN NULL
                                                 ELSE 'dated' END);
    SELECT string_agg(s.code, ', ' ORDER BY s.code COLLATE "C") INTO v_derived
      FROM mart.v_indicator_series s
     WHERE s.code = ANY (v_codes) AND s.source = 'derived' AND s.composite_of IS NULL;
    IF v_derived IS NOT NULL THEN
        RAISE EXCEPTION
            '% is derived and stores no vintages of its own: read its inputs'' '
            'vintages', v_derived
            USING ERRCODE = 'feature_not_supported';
    END IF;
    RETURN QUERY
        WITH k AS (
            SELECT s.code AS k_code,
                   CASE WHEN s.composite_of IS NOT NULL
                        THEN mart.fn_indicator_composite_version(s.code) END AS k_ver
              FROM mart.v_indicator_series s
             WHERE s.code = ANY (v_codes)
        )
        SELECT v.code, v.obs_date, v.period_end, v.realtime_start,
               (SELECT min(w.realtime_start)
                  FROM mart.v_indicator_vintage w
                 WHERE w.code = v.code AND w.obs_date = v.obs_date
                   AND w.derivation_version IS NOT DISTINCT FROM k.k_ver
                   AND w.realtime_start > v.realtime_start
                   AND (p_as_of IS NULL OR w.available_on < p_as_of)),
               v.value, v.value_text, v.vintage_source, v.available_on,
               v.available_at,
               (p_as_of IS NOT NULL AND v.vintage_source = 'lag_rule'
                AND p_as_of <= v.realtime_start),
               v.release_date_id, v.vintage_id, v.landing_id, v.ingestion_run_id
          FROM mart.v_indicator_vintage v
          JOIN k ON k.k_code = v.code
         WHERE v.derivation_version IS NOT DISTINCT FROM k.k_ver
           AND (p_as_of IS NULL OR v.available_on < p_as_of)
           AND (p_start IS NULL OR v.obs_date >= p_start)
           AND (p_end IS NULL OR v.obs_date <= p_end)
         ORDER BY v.code COLLATE "C", v.obs_date, v.realtime_start, v.available_on,
                  v.vintage_id;
END
$$;

COMMENT ON FUNCTION mart.fn_indicator_vintages(text[], date, boolean, date, date) IS
    'The revision history of the named stored series: every vintage of the '
    'observations in [p_start, p_end] known as of p_as_of (available_on < p_as_of), '
    'or every vintage (p_latest). realtime_end is the next vintage known then. A '
    'lag_rule row read before its realtime_start is flagged dated_by_rule. A '
    'composite''s history is its rows of the current method version (0062).';

CREATE OR REPLACE FUNCTION mart.fn_indicator_panel_members(
    p_panel text, p_as_of date, p_latest boolean
) RETURNS TABLE (code text)
LANGUAGE plpgsql STABLE PARALLEL SAFE AS $$
BEGIN
    IF (p_as_of IS NULL) = (coalesce(p_latest, false) = false) THEN
        RAISE EXCEPTION
            'a panel is read as of a date or latest, and says which: give as_of, or '
            'latest = true, and not both'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF p_panel = 'label' THEN
        RAISE EXCEPTION
            'a label is never a feature: a panel read leaves the labels out, and a '
            'label is read only by naming it (ADR 0031 §4)'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF p_panel IS NULL
       OR p_panel NOT IN ('leading', 'coincident', 'lagging', 'none', 'composites') THEN
        RAISE EXCEPTION
            'panel is leading, coincident, lagging, none or composites, not %',
            coalesce(p_panel, 'none given')
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF p_panel = 'composites' THEN
        RETURN QUERY
            SELECT s.code
              FROM mart.v_indicator_series s
             WHERE s.composite_of IS NOT NULL
               AND (SELECT l.state
                      FROM mart.v_indicator_lifecycle l
                     WHERE l.code = s.code
                       AND (p_as_of IS NULL OR l.effective_from <= p_as_of)
                     ORDER BY l.effective_from DESC
                     LIMIT 1) = 'active'
             ORDER BY s.code COLLATE "C";
        RETURN;
    END IF;
    RETURN QUERY
        SELECT s.code
          FROM mart.v_indicator_series s
         WHERE s.composite_of IS NULL
           AND (SELECT c.panel
                  FROM mart.v_indicator_classification c
                 WHERE c.code = s.code AND c.is_record_of_use
                   AND (p_as_of IS NULL OR c.effective_from <= p_as_of)
                 ORDER BY c.effective_from DESC
                 LIMIT 1) = p_panel
           AND (SELECT l.state
                  FROM mart.v_indicator_lifecycle l
                 WHERE l.code = s.code
                   AND (p_as_of IS NULL OR l.effective_from <= p_as_of)
                 ORDER BY l.effective_from DESC
                 LIMIT 1) = 'active'
         ORDER BY s.code COLLATE "C";
END
$$;

COMMENT ON FUNCTION mart.fn_indicator_panel_members(text, date, boolean) IS
    'The series in a panel as of p_as_of (or now, p_latest): those whose record of '
    'use in force puts them in it and that are active then. A label is never a '
    'member of a panel read: it is read by name. A retired series is not a member '
    'after its retirement and still is before it. The panel composites is the '
    'three composites active then (0062).';

-- ---------------------------------------------------------------------------
-- Privileges
-- ---------------------------------------------------------------------------
GRANT SELECT ON mart.v_indicator_composite_computation, mart.v_indicator_composite_read,
                mart.v_indicator_composite_value
    TO fafnir_read, fafnir_app, fafnir_ops;

REVOKE ALL ON FUNCTION mart.fn_indicator_composite_version(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION mart.fn_indicator_composite_value(text, date, date, boolean) FROM PUBLIC;
GRANT EXECUTE ON
    FUNCTION mart.fn_indicator_composite_version(text),
             mart.fn_indicator_composite_value(text, date, date, boolean)
    TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
