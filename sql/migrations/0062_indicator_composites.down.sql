-- 0062_indicator_composites.down.sql
-- Reverse of 0062: the composite tables, their mart views and functions go, and
-- core.fn_indicator_purge and the reads 0062 replaced are restored as 0057 and 0058
-- wrote them (composites refused again, naming EI-13).
--
-- Refused while any composite computation is stored: a composite's rows in
-- core.indicator_vintage would outlive the tables that say what they read, and no
-- read could serve them. Purge the composites first (`fafnir indicators purge`),
-- or restore from the logical dump.

BEGIN;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM core.indicator_composite_computation) THEN
        RAISE EXCEPTION
            'composites are stored (core.indicator_composite_computation is not '
            'empty): purge them before rolling 0062 back'
            USING ERRCODE = 'restrict_violation';
    END IF;
END
$$;

DROP VIEW mart.v_indicator_composite_value;
DROP VIEW mart.v_indicator_composite_read;
DROP VIEW mart.v_indicator_composite_computation;

-- The definitions 0062 replaced, as 0057 and 0058 wrote them.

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

    PERFORM set_config('fafnir.indicator_purge', v_id::text, true);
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
    'its vintages, landed documents, classification and lifecycle records and its '
    'registry row, writes a purge event, and returns the rows deleted per table. '
    'The only path that deletes from the append-only tables. Called by `fafnir '
    'indicators purge`, which first requires a logical dump taken after the '
    'series'' last write. EXECUTE: fafnir_ingest only; never an agent''s role.';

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
    'earlier. NULL when the observation is not known.';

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
    SELECT x.source INTO s FROM mart.v_indicator_series x WHERE x.code = p_code;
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
    'observation where both legs do.';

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
    SELECT z.source INTO s FROM mart.v_indicator_series z WHERE z.code = p_code;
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
    'date both legs hold.';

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
     WHERE s.code = ANY (v_codes) AND s.source = 'derived';
    IF v_derived IS NOT NULL THEN
        RAISE EXCEPTION
            '% is derived and stores no vintages of its own: read its inputs'' '
            'vintages', v_derived
            USING ERRCODE = 'feature_not_supported';
    END IF;
    RETURN QUERY
        SELECT v.code, v.obs_date, v.period_end, v.realtime_start,
               (SELECT min(w.realtime_start)
                  FROM mart.v_indicator_vintage w
                 WHERE w.code = v.code AND w.obs_date = v.obs_date
                   AND w.realtime_start > v.realtime_start
                   AND (p_as_of IS NULL OR w.available_on < p_as_of)),
               v.value, v.value_text, v.vintage_source, v.available_on,
               v.available_at,
               (p_as_of IS NOT NULL AND v.vintage_source = 'lag_rule'
                AND p_as_of <= v.realtime_start),
               v.release_date_id, v.vintage_id, v.landing_id, v.ingestion_run_id
          FROM mart.v_indicator_vintage v
         WHERE v.code = ANY (v_codes) AND v.derivation_version IS NULL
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
    'lag_rule row read before its realtime_start is flagged dated_by_rule.';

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
    IF p_panel = 'composites' THEN
        RAISE EXCEPTION
            'the composites are read once they are built (EI-13, '
            'rtrimble13/fafnir#347)'
            USING ERRCODE = 'feature_not_supported';
    END IF;
    IF p_panel IS NULL OR p_panel NOT IN ('leading', 'coincident', 'lagging', 'none') THEN
        RAISE EXCEPTION 'panel is leading, coincident, lagging or none, not %',
            coalesce(p_panel, 'none given')
            USING ERRCODE = 'invalid_parameter_value';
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
    'after its retirement and still is before it.';

CREATE OR REPLACE VIEW mart.v_indicator_latest AS
SELECT s.code, x.obs_date, x.period_end, x.value, x.value_text, x.vintage_source,
       x.realtime_start, x.realtime_end, x.available_on, x.available_at,
       x.hindsight, x.label_basis, s.derivation_version, x.vintage_ids,
       x.landing_ids, x.ingestion_run_ids, x.treasury_inputs,
       'latest (revised)'::text AS read_basis
  FROM mart.v_indicator_series s
 CROSS JOIN LATERAL mart.fn_indicator_obs_dates('indicator', s.code, NULL, NULL,
                                                NULL) o
 CROSS JOIN LATERAL mart.fn_indicator_value('indicator', s.code, o, NULL, false) x
 WHERE s.composite_of IS NULL;

COMMENT ON VIEW mart.v_indicator_latest IS
    'Every observation of every series (composites excepted, EI-13) at its latest '
    'vintage: the revised history, labelled ''latest (revised)'' in read_basis. A '
    'label read here is hindsight. Filter on code: a derived series is computed on '
    'read. Grain: (code, obs_date). For what was known on a date use '
    'mart.fn_indicator_as_of.';

DROP FUNCTION mart.fn_indicator_composite_value(text, date, date, boolean);
-- The registry view as 0058 left it.
CREATE OR REPLACE VIEW mart.v_indicator_series AS
SELECT s.indicator_id, s.code, s.source, s.source_code, s.title, s.units,
       s.frequency, s.seasonal_adjustment, s.geography, s.tier, s.licence,
       s.release_time_et, s.lag_rule_days, s.derivation, s.derivation_version,
       s.inputs, s.composite_of
  FROM core.indicator_series s;

COMMENT ON VIEW mart.v_indicator_series IS
    'The indicator registry as a reader sees it (core.indicator_series). Grain: '
    'code. Licence is the series'' (ADR 0034): a third_party series is served to the '
    'owner''s own keys only, which the API enforces (EI-6, #342).';

DROP FUNCTION mart.fn_indicator_composite_version(text);

DROP TABLE core.indicator_composite_value;
DROP TABLE core.indicator_composite_read;
DROP TABLE core.indicator_composite_computation;
DROP FUNCTION core.tg_indicator_composite_value_check();
DROP FUNCTION core.tg_indicator_composite_read_check();

COMMIT;
