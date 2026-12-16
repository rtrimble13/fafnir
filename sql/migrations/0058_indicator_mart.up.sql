-- 0058_indicator_mart.up.sql
-- The indicator reads: as of a date or latest, on three grids, with transforms
-- computed within one vintage set, derived spreads and ratios, the recession labels
-- as known at a date, and state views (ADR 0032 §3-§5, ADR 0033 §1-§4 and §7;
-- milestone EI-4 of doc/plans/indicators-roadmap.md, rtrimble13/fafnir#339 and
-- #383). R-IDs EI-R1, EI-R3, EI-R4. Also the audit log of NBER's announcement
-- dates and the rule that they are appended, never edited (#383).
--
-- mart is the read seam (ADR 0009): the views run with their owner's rights and
-- read core; the functions read only mart views and ref.trading_calendar, so a
-- role that holds EXECUTE and the views' SELECT (fafnir_read, fafnir_app,
-- fafnir_ops) can call them. Nothing here writes a row anywhere.
--
--   mart.v_indicator_series            the registry, as a reader sees it
--   mart.v_indicator_vintage           every stored vintage, with its series' code
--   mart.v_indicator_classification    classification records, effective-dated
--   mart.v_indicator_lifecycle         lifecycle records, effective-dated
--   mart.v_indicator_landing           landed documents' identity (no payload)
--   mart.v_nber_turn_announcement      when NBER announced each turn
--   mart.v_indicator_state             per series: what is held and its last load
--   mart.v_indicator_latest            every observation at its latest vintage,
--                                      labelled "latest (revised)"
--   mart.fn_indicator_as_of(as_of, codes, real_time)
--                                      every observation as known as of a date
--   mart.fn_indicator_vintages(codes, as_of, latest, start, end)
--                                      the revision history known as of a date
--   mart.fn_indicator_transform(codes, as_of, latest, real_time, grid, transform,
--                               start, end)
--                                      the three grids and five transforms
--   mart.fn_indicator_panel_members(panel, as_of, latest)
--                                      a panel's series as of a date
--
-- The rules every read keeps
-- --------------------------
-- * As of T is what could be used on the session T (ADR 0032 §3): a vintage counts
--   only when available_on < T. "Latest" is the same read with no cutoff, and a
--   read is one or the other, never neither (the functions refuse).
-- * A transform, a spread or a ratio is computed within one vintage set: every
--   value it reads is taken as known at the same date (ADR 0033 §3).
-- * strict and dated (ADR 0032 §4). A lag_rule row is dated by the lag rule
--   before its realtime_start and is a genuine vintage after it. Under the session
--   rule a value current from d is first usable as of d + 1, so as of T the row is
--   ordinary when T > realtime_start; when T <= realtime_start, strict excludes it
--   (the observation is returned with strict_gap and no value) and dated serves it
--   with dated_by_rule. A strict read never falls back to an older observation to
--   hide the gap.
-- * The recession labels (panel label) as of T show only the turns NBER had
--   announced before T: a value the vintages cannot vouch for is computed from
--   core.nber_turn_announcement where it can be, and flagged hindsight where it
--   cannot (ADR 0033 §6, #383). A latest read of a label is hindsight.
-- * Composites (EI-13, #347) are stored derived series and are refused here until
--   they are built; the regime read (EI-14) is not here either.
--
-- The Treasury objects (0050) are read, never changed: the derived spreads' legs
-- come from mart.v_treasury_rate_vintage, the view mart.v_treasury_rate and
-- mart.fn_treasury_rate_as_of are built on, so an as-of read can take each leg as
-- known before T (vintage_date < T, mart.fn_risk_free's rule). The Treasury
-- regression test holds every Treasury read byte-identical across this migration.

BEGIN;

-- ---------------------------------------------------------------------------
-- NBER's announcement dates: audited and append-only (#383)
-- ---------------------------------------------------------------------------
CREATE TABLE core.nber_turn_event (
    event_id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    occurred_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor           TEXT NOT NULL
                    CONSTRAINT ck_nber_turn_event_actor CHECK (btrim(actor) <> ''),
    authorisation   TEXT,
    action          TEXT NOT NULL
                    CONSTRAINT ck_nber_turn_event_action CHECK (action IN ('add')),
    turn_month      DATE NOT NULL,
    turn_type       TEXT NOT NULL
                    CONSTRAINT ck_nber_turn_event_type
                        CHECK (turn_type IN ('peak', 'trough')),
    change          JSONB NOT NULL,
    reason          TEXT NOT NULL
                    CONSTRAINT ck_nber_turn_event_reason CHECK (btrim(reason) <> ''),
    pull_request    INTEGER
                    CONSTRAINT ck_nber_turn_event_pull_request CHECK (pull_request > 0),
    source_commit   TEXT NOT NULL
                    CONSTRAINT ck_nber_turn_event_source_commit
                        CHECK (source_commit ~ '^[0-9a-f]{40}([0-9a-f]{24})?$')
);

COMMENT ON TABLE core.nber_turn_event IS
    'Every change to core.nber_turn_announcement, append-only (#383). Grain: '
    'event_id; one row per turn added by `fafnir indicators nber-sync` from '
    'doc/indicators/nber_turns.toml. A loaded turn is never edited: the sync '
    'refuses a file that changes one.';
COMMENT ON COLUMN core.nber_turn_event.event_id IS 'The event''s id, in the order written.';
COMMENT ON COLUMN core.nber_turn_event.occurred_at IS 'When the change was written.';
COMMENT ON COLUMN core.nber_turn_event.actor IS 'Who ran the sync (the operator''s login).';
COMMENT ON COLUMN core.nber_turn_event.authorisation IS
    'For a change an agent made, the owner''s authorisation, as stated. NULL for the '
    'operator''s own.';
COMMENT ON COLUMN core.nber_turn_event.action IS 'add: a turn loaded from the file.';
COMMENT ON COLUMN core.nber_turn_event.turn_month IS 'The turn''s month (its first day).';
COMMENT ON COLUMN core.nber_turn_event.turn_type IS 'peak or trough.';
COMMENT ON COLUMN core.nber_turn_event.change IS 'The row written, as JSON.';
COMMENT ON COLUMN core.nber_turn_event.reason IS 'Why, as given with --reason.';
COMMENT ON COLUMN core.nber_turn_event.pull_request IS
    'The pull request that reviewed the file, as given with --pr.';
COMMENT ON COLUMN core.nber_turn_event.source_commit IS
    'The git commit of doc/indicators/nber_turns.toml the sync applied.';

CREATE FUNCTION core.tg_nber_turn_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION
        '%.% is append-only: a row is never %; NBER''s dates come from a reviewed '
        'file and a loaded turn is not edited (#383)', TG_TABLE_SCHEMA, TG_TABLE_NAME,
        CASE TG_OP WHEN 'UPDATE' THEN 'updated' ELSE 'deleted' END
        USING ERRCODE = 'restrict_violation';
END
$$;

CREATE TRIGGER tg_nber_turn_announcement_append_only
    BEFORE UPDATE OR DELETE ON core.nber_turn_announcement
    FOR EACH ROW EXECUTE FUNCTION core.tg_nber_turn_append_only();
CREATE TRIGGER tg_nber_turn_event_append_only
    BEFORE UPDATE OR DELETE ON core.nber_turn_event
    FOR EACH ROW EXECUTE FUNCTION core.tg_nber_turn_append_only();
REVOKE ALL ON FUNCTION core.tg_nber_turn_append_only() FROM PUBLIC;

-- ---------------------------------------------------------------------------
-- The base views. Definer rights; never security_invoker.
-- ---------------------------------------------------------------------------
CREATE VIEW mart.v_indicator_series AS
SELECT s.indicator_id, s.code, s.source, s.source_code, s.title, s.units,
       s.frequency, s.seasonal_adjustment, s.geography, s.tier, s.licence,
       s.release_time_et, s.lag_rule_days, s.derivation, s.derivation_version,
       s.inputs, s.composite_of
  FROM core.indicator_series s;

COMMENT ON VIEW mart.v_indicator_series IS
    'The indicator registry as a reader sees it (core.indicator_series). Grain: '
    'code. Licence is the series'' (ADR 0034): a third_party series is served to the '
    'owner''s own keys only, which the API enforces (EI-6, #342).';

CREATE VIEW mart.v_indicator_vintage AS
SELECT v.vintage_id, s.code, v.indicator_id, s.frequency, v.obs_date, v.period_end,
       v.realtime_start, v.value_text, v.value, v.vintage_source, v.available_on,
       v.available_at, v.release_date_id, v.derivation_version, v.landing_id,
       v.ingestion_run_id, v.loaded_at
  FROM core.indicator_vintage v
  JOIN core.indicator_series s USING (indicator_id);

COMMENT ON VIEW mart.v_indicator_vintage IS
    'Every stored vintage of every indicator (core.indicator_vintage), with its '
    'series'' code. Grain: vintage_id. Not a read in itself: a value is read as of '
    'a date (mart.fn_indicator_as_of) or latest (mart.v_indicator_latest). '
    'realtime_end is derived by those reads, from the vintages known to them.';

CREATE VIEW mart.v_indicator_classification AS
SELECT s.code, c.basis, c.panel, c.source, c.method, c.evidence, c.is_record_of_use,
       c.effective_from,
       lead(c.effective_from) OVER (PARTITION BY c.indicator_id, c.basis
                                    ORDER BY c.effective_from) AS effective_to
  FROM core.indicator_classification c
  JOIN core.indicator_series s USING (indicator_id);

COMMENT ON VIEW mart.v_indicator_classification IS
    'Classification records (ADR 0031 §4). Grain: (code, basis, effective_from). A '
    'record holds from effective_from up to, not including, effective_to (NULL: '
    'still in force).';

CREATE VIEW mart.v_indicator_lifecycle AS
SELECT s.code, l.state, l.effective_from,
       lead(l.effective_from) OVER (PARTITION BY l.indicator_id
                                    ORDER BY l.effective_from) AS effective_to
  FROM core.indicator_lifecycle l
  JOIN core.indicator_series s USING (indicator_id);

COMMENT ON VIEW mart.v_indicator_lifecycle IS
    'Lifecycle records (ADR 0031 §3). Grain: (code, effective_from). A state holds '
    'from effective_from up to, not including, effective_to.';

CREATE VIEW mart.v_indicator_landing AS
SELECT p.landing_id, p.source, p.contract, p.contract_version, p.dismal_version,
       s.code, p.subject, p.payload_sha256, p.bytes, p.ingestion_run_id, p.landed_at
  FROM landing.economic_payload p
  LEFT JOIN core.indicator_series s USING (indicator_id);

COMMENT ON VIEW mart.v_indicator_landing IS
    'What identifies each landed dismal document (landing.economic_payload), '
    'without its payload: the lineage block of a read names the documents behind '
    'its values by these (EI-R4). Grain: landing_id.';

CREATE VIEW mart.v_nber_turn_announcement AS
SELECT a.turn_month, a.turn_type, a.announced_on, a.source_ref, a.source_commit,
       a.loaded_at
  FROM core.nber_turn_announcement a;

COMMENT ON VIEW mart.v_nber_turn_announcement IS
    'When NBER announced each peak and trough (core.nber_turn_announcement). Grain: '
    '(turn_month, turn_type). As of T a turn is known when announced_on < T.';

CREATE VIEW mart.v_indicator_state AS
WITH rec AS (
    SELECT DISTINCT ON (c.code) c.code, c.panel
      FROM mart.v_indicator_classification c
     WHERE c.is_record_of_use
     ORDER BY c.code, c.effective_from DESC
), life AS (
    SELECT DISTINCT ON (l.code) l.code, l.state
      FROM mart.v_indicator_lifecycle l
     ORDER BY l.code, l.effective_from DESC
), held AS (
    SELECT v.indicator_id,
           count(*)                    AS vintages,
           count(DISTINCT v.obs_date)  AS observations,
           min(v.obs_date)             AS first_obs_date,
           max(v.obs_date)             AS last_obs_date,
           max(v.available_on)         AS last_available_on,
           max(v.realtime_start)       AS last_realtime_start,
           max(v.ingestion_run_id)     AS max_ingestion_run_id,
           max(v.loaded_at)            AS latest_loaded_at
      FROM core.indicator_vintage v
     GROUP BY v.indicator_id
)
SELECT s.code,
       coalesce(rec.panel,
                CASE WHEN s.composite_of IS NOT NULL
                     THEN 'composite:' || s.composite_of END) AS panel,
       life.state,
       s.source,
       s.frequency,
       CASE WHEN s.source = 'derived' AND s.composite_of IS NULL
            THEN 'derived on read'
            ELSE 'core.indicator_vintage' END                  AS relation,
       s.inputs,
       s.derivation_version,
       h.vintages,
       h.observations,
       h.first_obs_date,
       h.last_obs_date,
       h.last_available_on,
       h.last_realtime_start,
       h.max_ingestion_run_id,
       h.latest_loaded_at,
       ((now() AT TIME ZONE 'America/New_York')::date - h.last_available_on)
                                                               AS last_available_age_days
  FROM core.indicator_series s
  LEFT JOIN rec ON rec.code = s.code
  LEFT JOIN life ON life.code = s.code
  LEFT JOIN held h ON h.indicator_id = s.indicator_id;

COMMENT ON VIEW mart.v_indicator_state IS
    'Per indicator series, including one that holds nothing yet: its panel of record '
    'now (composite:<panel> for a composite), its lifecycle state, what it holds '
    '(vintages, observations, their range), the last availability and realtime '
    'start, and what identifies its state (the highest ingestion run and latest '
    'load). A derived series read on demand (a spread or ratio) holds nothing: its '
    'relation is ''derived on read'', its counts NULL, and its state is its inputs''. '
    'last_available_age_days is days from the last available_on to today in US '
    'Eastern time, the one column read from the clock. Grain: code. Filter on panel '
    'for one panel''s state (ADR 0033 §7). The lineage block of a read reports it.';

-- ---------------------------------------------------------------------------
-- One observation as known: the shape every read is built from
-- ---------------------------------------------------------------------------
CREATE TYPE mart.indicator_value AS (
    obs_date           date,
    period_end         date,
    value              numeric,
    value_text         text,
    vintage_source     text,
    realtime_start     date,
    realtime_end       date,
    available_on       date,
    available_at       timestamptz,
    dated_by_rule      boolean,
    strict_gap         boolean,
    hindsight          boolean,
    label_basis        text,
    vintage_ids        bigint[],
    landing_ids        bigint[],
    ingestion_run_ids  bigint[],
    treasury_inputs    text[],
    nber_turns         text[]
);

COMMENT ON TYPE mart.indicator_value IS
    'One observation as known at a date, as the indicator reads return it. value is '
    'NULL for a withdrawn value (value_text ''.''), a strict gap (strict_gap) or a '
    'derived value with a missing leg; never a zero standing in for one.';

-- A stored series' vintage of one observation as known before p_before (NULL:
-- latest). p_strict excludes a lag_rule row as of a date on or before its
-- realtime_start; when that leaves nothing, the observation is a gap row.
CREATE FUNCTION mart.fn_indicator_stored_value(
    p_code text, p_obs date, p_before date, p_strict boolean
) RETURNS mart.indicator_value
LANGUAGE plpgsql STABLE PARALLEL SAFE AS $$
DECLARE
    r      record;
    v_out  mart.indicator_value;
    v_gap  record;
    v_any  boolean := false;
    v_end  date;
BEGIN
    FOR r IN
        SELECT v.*
          FROM mart.v_indicator_vintage v
         WHERE v.code = p_code AND v.obs_date = p_obs
           AND (p_before IS NULL OR v.available_on < p_before)
           AND (v.derivation_version IS NULL)
         ORDER BY v.available_on DESC, v.realtime_start DESC, v.vintage_id DESC
    LOOP
        IF p_before IS NOT NULL AND r.vintage_source = 'lag_rule'
           AND p_before <= r.realtime_start AND p_strict THEN
            IF NOT v_any THEN
                v_gap := r;
                v_any := true;
            END IF;
            CONTINUE;
        END IF;
        SELECT min(w.realtime_start) INTO v_end
          FROM mart.v_indicator_vintage w
         WHERE w.code = p_code AND w.obs_date = p_obs
           AND w.realtime_start > r.realtime_start
           AND (p_before IS NULL OR w.available_on < p_before);
        v_out := ROW(r.obs_date, r.period_end, r.value, r.value_text,
                     r.vintage_source, r.realtime_start, v_end, r.available_on,
                     r.available_at,
                     (p_before IS NOT NULL AND r.vintage_source = 'lag_rule'
                      AND p_before <= r.realtime_start),
                     false, false, NULL::text,
                     ARRAY[r.vintage_id], ARRAY[r.landing_id],
                     ARRAY[r.ingestion_run_id], '{}'::text[], '{}'::text[]);
        RETURN v_out;
    END LOOP;
    IF v_any THEN
        -- Strict, and every vintage known was a lag_rule row read too early: the
        -- observation is reported, with no value, and the date from which a strict
        -- read takes it (realtime_start).
        v_out := ROW(v_gap.obs_date, v_gap.period_end, NULL::numeric, NULL::text,
                     v_gap.vintage_source, v_gap.realtime_start, NULL::date,
                     NULL::date, NULL::timestamptz, false, true, false, NULL::text,
                     ARRAY[v_gap.vintage_id], ARRAY[v_gap.landing_id],
                     ARRAY[v_gap.ingestion_run_id], '{}'::text[], '{}'::text[]);
        RETURN v_out;
    END IF;
    RETURN NULL;
END
$$;

COMMENT ON FUNCTION mart.fn_indicator_stored_value(text, date, date, boolean) IS
    'A building block of the indicator reads: one stored series'' vintage of one '
    'observation, as known before p_before (NULL: latest), strict or not. NULL when '
    'no vintage of the observation is known.';

-- A Treasury rate as known before p_before, read through mart's Treasury view.
CREATE FUNCTION mart.fn_indicator_treasury_value(
    p_series text, p_obs date, p_before date
) RETURNS mart.indicator_value
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT ROW(t.obs_date, t.obs_date, t.value, t.value::text, 'treasury',
               t.vintage_date,
               (SELECT min(w.vintage_date)
                  FROM mart.v_treasury_rate_vintage w
                 WHERE w.series_code = p_series AND w.obs_date = p_obs
                   AND w.vintage_date > t.vintage_date
                   AND (p_before IS NULL OR w.vintage_date < p_before)),
               t.vintage_date, NULL::timestamptz, false, false, false, NULL::text,
               '{}'::bigint[], '{}'::bigint[], '{}'::bigint[],
               ARRAY[t.series_code || ' ' || t.obs_date::text || ' '
                     || t.vintage_date::text],
               '{}'::text[])::mart.indicator_value
      FROM mart.v_treasury_rate_vintage t
     WHERE t.series_code = p_series AND t.obs_date = p_obs
       AND (p_before IS NULL OR t.vintage_date < p_before)
     ORDER BY t.vintage_date DESC
     LIMIT 1
$$;

COMMENT ON FUNCTION mart.fn_indicator_treasury_value(text, date, date) IS
    'A building block of the derived spreads: a Treasury rate as known before '
    'p_before (vintage_date < p_before, mart.fn_risk_free''s rule; NULL: latest), '
    'read through mart.v_treasury_rate_vintage. treasury_inputs names it as '
    '"SERIES obs_date vintage_date".';

-- A derived-on-read series' two legs and operator, from its registry row: the
-- derivation is "A - B" or "A / B", and A and B are named in its inputs.
CREATE FUNCTION mart.fn_indicator_derivation(
    p_code text,
    OUT a_kind text, OUT a_code text, OUT op text, OUT b_kind text, OUT b_code text
)
LANGUAGE plpgsql STABLE PARALLEL SAFE AS $$
DECLARE
    s      record;
    m      text[];
    v_in   text;
BEGIN
    SELECT * INTO s FROM mart.v_indicator_series WHERE code = p_code;
    IF s.composite_of IS NOT NULL THEN
        RAISE EXCEPTION
            '% is a composite: composites are stored derived series, read once they '
            'are built (EI-13, rtrimble13/fafnir#347)', p_code
            USING ERRCODE = 'feature_not_supported';
    END IF;
    m := regexp_match(s.derivation, '^\s*([A-Z][A-Z0-9_]*)\s*([-/])\s*([A-Z][A-Z0-9_]*)\s*$');
    IF m IS NULL THEN
        RAISE EXCEPTION
            '% is derived as "%", which is not a spread (A - B) or a ratio (A / B) of '
            'two inputs: no read computes it', p_code, s.derivation
            USING ERRCODE = 'feature_not_supported';
    END IF;
    op := m[2];
    FOREACH v_in IN ARRAY coalesce(s.inputs, '{}'::text[]) LOOP
        IF split_part(v_in, ':', 2) = m[1] THEN
            a_kind := split_part(v_in, ':', 1); a_code := m[1];
        END IF;
        IF split_part(v_in, ':', 2) = m[3] THEN
            b_kind := split_part(v_in, ':', 1); b_code := m[3];
        END IF;
    END LOOP;
    IF a_kind IS NULL OR b_kind IS NULL
       OR a_kind NOT IN ('treasury', 'indicator')
       OR b_kind NOT IN ('treasury', 'indicator') THEN
        RAISE EXCEPTION
            '% is derived as "%" from inputs %: each operand must be one input, '
            'treasury:CODE or indicator:CODE', p_code, s.derivation, s.inputs
            USING ERRCODE = 'data_exception';
    END IF;
END
$$;

COMMENT ON FUNCTION mart.fn_indicator_derivation(text) IS
    'A building block: a derived-on-read series'' legs (kind and code) and operator, '
    'parsed from its registry derivation and inputs. Refuses a composite (EI-13) '
    'and any derivation that is not a spread or a ratio of two inputs.';

-- Whether a series is a label (its record of use in force says so) and, for the
-- two NBER labels, whether the peak month is a recession month.
CREATE FUNCTION mart.fn_indicator_is_label(p_code text, p_on date)
RETURNS boolean
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT coalesce((
        SELECT c.panel = 'label'
          FROM mart.v_indicator_classification c
         WHERE c.code = p_code AND c.is_record_of_use
           AND (p_on IS NULL OR c.effective_from <= p_on)
         ORDER BY c.effective_from DESC
         LIMIT 1), false)
$$;

COMMENT ON FUNCTION mart.fn_indicator_is_label(text, date) IS
    'A building block: whether the record of use of a series in force on p_on (NULL: '
    'the latest) puts it in the label panel.';

-- A label's value as known before p_before. v is the stored vintage read with
-- strict off. The two NBER labels follow FRED's definitions: USREC is 1 from the
-- month after the peak through the trough, USRECM from the peak through the
-- trough. As of T the turns known are those announced before T (the next-session
-- rule); the latest of them in or before the month decides it. With none, the
-- table cannot answer: the month's state rests on a turn before the file's first,
-- whose announcement date is the owner's open question (doc/indicators/
-- nber_turns.toml), and the value is hindsight.
CREATE FUNCTION mart.fn_indicator_label_value(
    p_code text, v mart.indicator_value, p_before date, p_strict boolean
) RETURNS mart.indicator_value
LANGUAGE plpgsql STABLE PARALLEL SAFE AS $$
DECLARE
    v_month  date;
    v_type   text;
    v_ann    date;
    v_peak   boolean;
BEGIN
    IF v.obs_date IS NULL THEN
        RETURN v;
    END IF;
    IF p_before IS NULL THEN
        -- A latest read of a label is today's chronology applied to all history.
        v.hindsight := true;
        v.label_basis := 'hindsight';
        RETURN v;
    END IF;
    IF NOT v.dated_by_rule THEN
        v.label_basis := 'vintage';
        RETURN v;
    END IF;
    v_peak := CASE p_code WHEN 'USRECM' THEN true WHEN 'USREC' THEN false END;
    IF v_peak IS NOT NULL THEN
        SELECT a.turn_month, a.turn_type, a.announced_on
          INTO v_month, v_type, v_ann
          FROM mart.v_nber_turn_announcement a
         WHERE a.announced_on < p_before AND a.turn_month <= v.obs_date
         ORDER BY a.turn_month DESC, a.turn_type COLLATE "C" DESC
         LIMIT 1;
    END IF;
    IF v_month IS NOT NULL THEN
        v.value := CASE
            WHEN v_type = 'peak' AND v.obs_date = v_month
                THEN CASE WHEN v_peak THEN 1 ELSE 0 END
            WHEN v_type = 'peak' THEN 1
            WHEN v.obs_date = v_month THEN 1
            ELSE 0 END;
        v.value_text := v.value::text;
        v.available_on := greatest(v.available_on, v_ann);
        v.available_at := NULL;
        v.dated_by_rule := false;
        v.hindsight := false;
        v.label_basis := 'announcement';
        v.nber_turns := ARRAY[v_type || ' ' || v_month::text];
        RETURN v;
    END IF;
    v.hindsight := true;
    v.label_basis := 'hindsight';
    IF p_strict THEN
        v.value := NULL;
        v.value_text := NULL;
        v.realtime_end := NULL;
        v.available_on := NULL;
        v.available_at := NULL;
        v.dated_by_rule := false;
        v.strict_gap := true;
    END IF;
    RETURN v;
END
$$;

COMMENT ON FUNCTION mart.fn_indicator_label_value(text, mart.indicator_value, date, boolean) IS
    'A building block: a recession label''s value as known before p_before, from '
    'its vintage where the vintage was current, else from the NBER turns announced '
    'before p_before (label_basis announcement), else hindsight (a gap under '
    'strict). A latest read of a label is hindsight.';

-- Any series' value of one observation as known before p_before (NULL: latest).
CREATE FUNCTION mart.fn_indicator_value(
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

-- The observations of a series known before p_before, in [p_start, p_end].
CREATE FUNCTION mart.fn_indicator_obs_dates(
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

-- The latest observation of a series on or before p_on, known before p_before.
CREATE FUNCTION mart.fn_indicator_last_obs(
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

-- Validates a read's arguments; returns the codes, de-duplicated and in order.
CREATE FUNCTION mart.fn_indicator_read_codes(
    p_codes text[], p_as_of date, p_latest boolean, p_real_time text
) RETURNS text[]
LANGUAGE plpgsql STABLE PARALLEL SAFE AS $$
DECLARE
    v_codes    text[];
    v_unknown  text;
BEGIN
    IF (p_as_of IS NULL) = (coalesce(p_latest, false) = false) THEN
        RAISE EXCEPTION
            'an indicator read is as of a date or latest, and says which: give '
            'as_of, or latest = true, and not both (ADR 0032 §4)'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF p_as_of IS NOT NULL AND p_real_time IS DISTINCT FROM 'strict'
       AND p_real_time IS DISTINCT FROM 'dated' THEN
        RAISE EXCEPTION
            'an as-of read states its real-time mode: strict or dated (ADR 0032 §4), '
            'not %', coalesce(p_real_time, 'none')
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF p_as_of IS NULL AND p_real_time IS NOT NULL THEN
        RAISE EXCEPTION
            'a latest read has no real-time mode: it is the revised history, '
            'labelled latest (revised)'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT array_agg(DISTINCT c COLLATE "C" ORDER BY c COLLATE "C") INTO v_codes
      FROM unnest(p_codes) c
     WHERE c IS NOT NULL;
    IF v_codes IS NULL THEN
        RAISE EXCEPTION 'name at least one series'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT string_agg(c, ', ' ORDER BY c COLLATE "C") INTO v_unknown
      FROM unnest(v_codes) c
     WHERE NOT EXISTS (SELECT 1 FROM mart.v_indicator_series s WHERE s.code = c);
    IF v_unknown IS NOT NULL THEN
        RAISE EXCEPTION 'no indicator series %', v_unknown
            USING ERRCODE = 'no_data_found';
    END IF;
    RETURN v_codes;
END
$$;

COMMENT ON FUNCTION mart.fn_indicator_read_codes(text[], date, boolean, text) IS
    'A building block: checks a read''s arguments (as of a date with strict or '
    'dated, or latest with neither; at least one known code) and returns the codes '
    'de-duplicated, in byte order.';

-- ---------------------------------------------------------------------------
-- The reads
-- ---------------------------------------------------------------------------
CREATE FUNCTION mart.fn_indicator_as_of(
    p_as_of date, p_codes text[], p_real_time text
)
RETURNS TABLE (
    code               text,
    obs_date           date,
    period_end         date,
    value              numeric,
    value_text         text,
    vintage_source     text,
    realtime_start     date,
    realtime_end       date,
    available_on       date,
    available_at       timestamptz,
    dated_by_rule      boolean,
    strict_gap         boolean,
    hindsight          boolean,
    label_basis        text,
    derivation_version integer,
    vintage_ids        bigint[],
    landing_ids        bigint[],
    ingestion_run_ids  bigint[],
    treasury_inputs    text[],
    nber_turns         text[]
)
LANGUAGE plpgsql STABLE PARALLEL SAFE AS $$
DECLARE
    v_codes  text[];
BEGIN
    IF p_as_of IS NULL THEN
        RAISE EXCEPTION
            'as_of is required: for every observation at its latest vintage read '
            'mart.v_indicator_latest (ADR 0032 §4)'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    v_codes := mart.fn_indicator_read_codes(p_codes, p_as_of, false, p_real_time);
    RETURN QUERY
        SELECT c, x.obs_date, x.period_end, x.value, x.value_text, x.vintage_source,
               x.realtime_start, x.realtime_end, x.available_on, x.available_at,
               x.dated_by_rule, x.strict_gap, x.hindsight, x.label_basis,
               s.derivation_version, x.vintage_ids, x.landing_ids,
               x.ingestion_run_ids, x.treasury_inputs, x.nber_turns
          FROM unnest(v_codes) c
          JOIN mart.v_indicator_series s ON s.code = c
         CROSS JOIN LATERAL mart.fn_indicator_obs_dates('indicator', c, p_as_of,
                                                         NULL, NULL) o
         CROSS JOIN LATERAL mart.fn_indicator_value('indicator', c, o, p_as_of,
                                                    p_real_time = 'strict') x
         ORDER BY c COLLATE "C", x.obs_date;
END
$$;

COMMENT ON FUNCTION mart.fn_indicator_as_of(date, text[], text) IS
    'Every observation of the named series as known as of p_as_of: for each, the '
    'vintage with the latest available_on before it (ADR 0032 §4), realtime_end the '
    'next vintage known by then (NULL: still current). p_real_time strict reports a '
    'lag_rule row read before it was published as a strict_gap with no value; dated '
    'serves it flagged dated_by_rule. Derived spreads and ratios are computed from '
    'their legs as known at the same date; recession labels show only the turns '
    'announced before p_as_of (hindsight where nothing says). The lineage columns '
    'name the vintages, landed documents, runs, Treasury rows and NBER turns read.';

CREATE VIEW mart.v_indicator_latest AS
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

CREATE FUNCTION mart.fn_indicator_vintages(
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

CREATE FUNCTION mart.fn_indicator_transform(
    p_codes text[], p_as_of date, p_latest boolean, p_real_time text,
    p_grid text, p_transform text, p_start date, p_end date
)
RETURNS TABLE (
    code               text,
    grid_date          date,
    session_date       date,
    obs_date           date,
    period_end         date,
    transform          text,
    value              numeric,
    level              numeric,
    base_obs_date      date,
    base_value         numeric,
    age_days           integer,
    vintage_source     text,
    realtime_start     date,
    available_on       date,
    dated_by_rule      boolean,
    strict_gap         boolean,
    hindsight          boolean,
    label_basis        text,
    derivation_version integer,
    vintage_ids        bigint[],
    landing_ids        bigint[],
    ingestion_run_ids  bigint[],
    treasury_inputs    text[],
    nber_turns         text[]
)
LANGUAGE plpgsql STABLE PARALLEL SAFE AS $$
DECLARE
    v_codes    text[];
    v_strict   boolean := (p_real_time = 'strict');
    v_bad      text;
    c          text;
    s          record;
    g          record;
    o          date;
    k          date;
    v          mart.indicator_value;
    b          mart.indicator_value;
    v_bdate    date;
    v_pct      boolean;
BEGIN
    v_codes := mart.fn_indicator_read_codes(p_codes, p_as_of, p_latest, p_real_time);
    IF p_grid IS NULL OR p_grid NOT IN ('native', 'session', 'month_end') THEN
        RAISE EXCEPTION 'grid is native, session or month_end, not %',
            coalesce(p_grid, 'none') USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF p_transform IS NULL
       OR p_transform NOT IN ('level', 'diff', 'pct', 'log_diff', 'yoy') THEN
        RAISE EXCEPTION 'transform is level, diff, pct, log_diff or yoy, not %',
            coalesce(p_transform, 'none') USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF p_grid <> 'native' THEN
        IF p_start IS NULL OR p_end IS NULL THEN
            RAISE EXCEPTION 'the % grid needs a start date and an end date', p_grid
                USING ERRCODE = 'invalid_parameter_value';
        END IF;
        IF p_as_of IS NOT NULL AND p_end > p_as_of THEN
            RAISE EXCEPTION
                'the % grid as of % cannot run to %: a session after the as-of date '
                'is not known as of it', p_grid, p_as_of, p_end
                USING ERRCODE = 'invalid_parameter_value';
        END IF;
    END IF;
    IF p_start IS NOT NULL AND p_end IS NOT NULL AND p_end < p_start THEN
        RAISE EXCEPTION 'end date % precedes start date %', p_end, p_start
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF p_transform = 'yoy' THEN
        SELECT string_agg(x.code, ', ' ORDER BY x.code COLLATE "C") INTO v_bad
          FROM mart.v_indicator_series x
         WHERE x.code = ANY (v_codes) AND x.units IS NULL;
        IF v_bad IS NOT NULL THEN
            RAISE EXCEPTION
                'yoy is a percent change, or a difference for a series in percent: '
                'the units of % are not recorded, so neither can be chosen', v_bad
                USING ERRCODE = 'invalid_parameter_value';
        END IF;
    END IF;

    FOREACH c IN ARRAY v_codes LOOP
        SELECT x.frequency, x.units, x.derivation_version INTO s
          FROM mart.v_indicator_series x WHERE x.code = c;
        v_pct := lower(coalesce(s.units, '')) LIKE 'percent%'
                 OR s.units = 'pct_points';
        FOR g IN
            -- The grid: (grid date, session, the knowledge cutoff, the observation).
            SELECT q.grid_date, q.session_date, q.k, q.obs
              FROM (
                SELECT od AS grid_date, NULL::date AS session_date,
                       p_as_of AS k, od AS obs
                  FROM mart.fn_indicator_obs_dates('indicator', c, p_as_of,
                                                   p_start, p_end) od
                 WHERE p_grid = 'native'
                UNION ALL
                SELECT t.trade_date, t.trade_date,
                       CASE WHEN p_latest THEN NULL ELSE t.trade_date END,
                       mart.fn_indicator_last_obs('indicator', c, t.trade_date,
                                                  'infinity'::date)
                  FROM ref.trading_calendar t
                 WHERE p_grid = 'session'
                   AND t.exchange_code = 'NYSE' AND t.is_open
                   AND t.trade_date BETWEEN p_start AND p_end
                UNION ALL
                SELECT me.month_end, ms.trade_date,
                       CASE WHEN p_latest THEN NULL ELSE ms.trade_date END,
                       mart.fn_indicator_last_obs('indicator', c, ms.trade_date,
                                                  'infinity'::date)
                  FROM (SELECT (date_trunc('month', m) + interval '1 month'
                                - interval '1 day')::date AS month_end
                          FROM generate_series(date_trunc('month', p_start),
                                               date_trunc('month', p_end),
                                               interval '1 month') m) me
                 CROSS JOIN LATERAL (
                        SELECT t.trade_date
                          FROM ref.trading_calendar t
                         WHERE t.exchange_code = 'NYSE' AND t.is_open
                           AND t.trade_date <= me.month_end
                           AND t.trade_date > me.month_end - 31
                         ORDER BY t.trade_date DESC
                         LIMIT 1) ms
                 WHERE p_grid = 'month_end'
                   AND me.month_end BETWEEN p_start AND p_end
              ) q
             ORDER BY q.grid_date
        LOOP
            o := g.obs;
            k := g.k;
            IF o IS NULL THEN
                CONTINUE;  -- nothing known yet: no row, never a carried-back value
            END IF;
            v := mart.fn_indicator_value('indicator', c, o, k, v_strict);
            b := NULL;
            v_bdate := NULL;
            IF p_transform IN ('diff', 'pct', 'log_diff') THEN
                v_bdate := mart.fn_indicator_last_obs('indicator', c, k, o - 1);
            ELSIF p_transform = 'yoy' THEN
                IF s.frequency IN ('M', 'Q') THEN
                    v_bdate := (o - interval '1 year')::date;
                ELSIF s.frequency = 'W' THEN
                    v_bdate := o - 364;
                ELSE
                    v_bdate := mart.fn_indicator_last_obs(
                        'indicator', c, k, (o - interval '1 year')::date);
                    IF v_bdate < (o - interval '1 year')::date - 7 THEN
                        v_bdate := NULL;
                    END IF;
                END IF;
            END IF;
            IF v_bdate IS NOT NULL THEN
                b := mart.fn_indicator_value('indicator', c, v_bdate, k, v_strict);
                IF b.obs_date IS NULL THEN
                    v_bdate := NULL;
                    b := NULL;
                END IF;
            END IF;

            code := c;
            grid_date := g.grid_date;
            session_date := g.session_date;
            obs_date := o;
            period_end := v.period_end;
            transform := p_transform;
            level := v.value;
            base_obs_date := v_bdate;
            base_value := b.value;
            value := CASE p_transform
                WHEN 'level' THEN v.value
                WHEN 'diff' THEN v.value - b.value
                WHEN 'pct' THEN CASE WHEN b.value <> 0
                                     THEN 100 * (v.value - b.value) / b.value END
                WHEN 'log_diff' THEN CASE WHEN v.value > 0 AND b.value > 0
                                          THEN ln(v.value) - ln(b.value) END
                WHEN 'yoy' THEN CASE WHEN v_pct THEN v.value - b.value
                                     WHEN b.value <> 0
                                     THEN 100 * (v.value - b.value) / b.value END
            END;
            vintage_source := v.vintage_source;
            realtime_start := v.realtime_start;
            -- The transformed value is known once every value it reads is.
            available_on := CASE WHEN v.available_on IS NULL THEN NULL
                                 WHEN b.obs_date IS NULL THEN v.available_on
                                 ELSE greatest(v.available_on, b.available_on) END;
            age_days := g.session_date - available_on;
            dated_by_rule := coalesce(v.dated_by_rule, false)
                             OR coalesce(b.dated_by_rule, false);
            strict_gap := coalesce(v.strict_gap, false)
                          OR coalesce(b.strict_gap, false);
            hindsight := coalesce(v.hindsight, false) OR coalesce(b.hindsight, false);
            label_basis := v.label_basis;
            derivation_version := s.derivation_version;
            vintage_ids := v.vintage_ids || coalesce(b.vintage_ids, '{}');
            landing_ids := v.landing_ids || coalesce(b.landing_ids, '{}');
            ingestion_run_ids := v.ingestion_run_ids
                                 || coalesce(b.ingestion_run_ids, '{}');
            treasury_inputs := v.treasury_inputs || coalesce(b.treasury_inputs, '{}');
            nber_turns := v.nber_turns || coalesce(b.nber_turns, '{}');
            RETURN NEXT;
        END LOOP;
    END LOOP;
END
$$;

COMMENT ON FUNCTION mart.fn_indicator_transform(text[], date, boolean, text, text, text, date, date) IS
    'The indicator panel read (ADR 0033 §2-§4): the named series as of p_as_of '
    '(strict or dated) or latest, on a grid, transformed. Grids: native (one row per '
    'observation known, obs_date in [p_start, p_end], each as known as of p_as_of); '
    'session (one row per NYSE session in the range: the latest observation usable '
    'on that session, as known on it, carried forward with age_days = session less '
    'available_on, never carried back); month_end (one row per calendar month-end '
    'in the range, the same as known on the month''s last session). A grid as of '
    'p_as_of ends on or before it; latest places each observation from its first '
    'availability and reads its latest vintage. Transforms: level, diff and pct '
    '(100 x change) and log_diff from the previous observation, yoy from the same '
    'period a year earlier (M and Q: the same date; W: 52 weeks; D: the latest '
    'observation on or before the date a year earlier, within 7 days) as a percent, '
    'or a difference for a series in percent units. Every value a row reads is '
    'taken as known at the same date: one vintage set. A transform is NULL where '
    'its base is missing, withdrawn, zero (pct, yoy) or not positive (log_diff); '
    'base_obs_date and base_value say which. available_on is the later of the '
    'value''s and the base''s.';

CREATE FUNCTION mart.fn_indicator_panel_members(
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

-- ---------------------------------------------------------------------------
-- Privileges: the three read tiers read the views and call the functions.
-- ---------------------------------------------------------------------------
GRANT SELECT ON mart.v_indicator_series, mart.v_indicator_vintage,
                mart.v_indicator_classification, mart.v_indicator_lifecycle,
                mart.v_indicator_landing, mart.v_nber_turn_announcement,
                mart.v_indicator_state, mart.v_indicator_latest
    TO fafnir_read, fafnir_app, fafnir_ops;

REVOKE ALL ON FUNCTION mart.fn_indicator_stored_value(text, date, date, boolean) FROM PUBLIC;
REVOKE ALL ON FUNCTION mart.fn_indicator_treasury_value(text, date, date) FROM PUBLIC;
REVOKE ALL ON FUNCTION mart.fn_indicator_derivation(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION mart.fn_indicator_is_label(text, date) FROM PUBLIC;
REVOKE ALL ON FUNCTION mart.fn_indicator_label_value(text, mart.indicator_value, date, boolean) FROM PUBLIC;
REVOKE ALL ON FUNCTION mart.fn_indicator_value(text, text, date, date, boolean) FROM PUBLIC;
REVOKE ALL ON FUNCTION mart.fn_indicator_obs_dates(text, text, date, date, date) FROM PUBLIC;
REVOKE ALL ON FUNCTION mart.fn_indicator_last_obs(text, text, date, date) FROM PUBLIC;
REVOKE ALL ON FUNCTION mart.fn_indicator_read_codes(text[], date, boolean, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION mart.fn_indicator_as_of(date, text[], text) FROM PUBLIC;
REVOKE ALL ON FUNCTION mart.fn_indicator_vintages(text[], date, boolean, date, date) FROM PUBLIC;
REVOKE ALL ON FUNCTION mart.fn_indicator_transform(text[], date, boolean, text, text, text, date, date) FROM PUBLIC;
REVOKE ALL ON FUNCTION mart.fn_indicator_panel_members(text, date, boolean) FROM PUBLIC;

GRANT EXECUTE ON
    FUNCTION mart.fn_indicator_stored_value(text, date, date, boolean),
             mart.fn_indicator_treasury_value(text, date, date),
             mart.fn_indicator_derivation(text),
             mart.fn_indicator_is_label(text, date),
             mart.fn_indicator_label_value(text, mart.indicator_value, date, boolean),
             mart.fn_indicator_value(text, text, date, date, boolean),
             mart.fn_indicator_obs_dates(text, text, date, date, date),
             mart.fn_indicator_last_obs(text, text, date, date),
             mart.fn_indicator_read_codes(text[], date, boolean, text),
             mart.fn_indicator_as_of(date, text[], text),
             mart.fn_indicator_vintages(text[], date, boolean, date, date),
             mart.fn_indicator_transform(text[], date, boolean, text, text, text, date, date),
             mart.fn_indicator_panel_members(text, date, boolean)
    TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
