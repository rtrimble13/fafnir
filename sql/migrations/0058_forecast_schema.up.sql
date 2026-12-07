-- 0058_forecast_schema.up.sql
-- The forecast schema: the registry, the run record, the designation, the register
-- of the forecast store, and the small results of norn's forecasts (ADR 0037, ADR
-- 0038, ADR 0039, ADR 0040; milestone VM-A2 of doc/plans/forecast-platform-
-- roadmap.md, issue A2.1). Requirements RV4, RV7, RV17.
--
-- `norn` computes realized estimates, volatility and return forecasts and capital
-- market assumptions from the warehouse and hands fafnir a run artifact; `fafnir
-- forecast load` (VM-A7) promotes it. This migration creates what that load writes
-- into, and nothing writes it yet but `fafnir forecast registry sync` (A2.2):
--
--   The registry
--   forecast.model_def               one row per model version, frozen once published
--   forecast.series_def              the series library: one row per series
--   forecast.model_series            a model version's series, in column order
--   forecast.aggregate_def           the aggregates forecast (market, size buckets)
--   forecast.asset_class_def         the CMA asset classes
--   The run record
--   forecast.run                     one row per promoted run
--   forecast.designated_run          which run a reader gets, per model and origin
--   forecast.partition               the register of Parquet files in the store
--   The small results
--   forecast.param                   fitted parameters, aggregate and asset class
--   forecast.aggregate_state         daily next-session variance, same levels
--   forecast.aggregate_forecast      stored month-end horizons, same levels
--   forecast.cma                     capital market assumptions and their bands
--   forecast.asset_class_covariance  the asset-class covariance, packed
--   Scoring
--   forecast.aggregate_target        realized targets of aggregates and classes
--   forecast.pending_target          security targets waiting on a delisting return
--   forecast.accuracy                accuracy aggregates
--   forecast.diagnostic              fit, evaluation and output diagnostics per run
--
-- and sixteen mart.v_forecast_* views over them.
--
-- Security-level data (realized estimates, targets, daily state, parameters and
-- month-end horizons) is NOT here. It lives in Parquet files under
-- `[forecast] store_dir`, and forecast.partition is their register (ADR 0038 §2).
--
-- Purely additive (RV17)
-- ----------------------
-- Nothing that exists is altered: no table, column, view, function, grant or role.
-- The foreign keys to core.security and ops.ingestion_run are declared on the new
-- tables; PostgreSQL adds its internal referential triggers on the referenced
-- tables for them, which belong to these constraints and go with them on the way
-- down. A test compares the catalog outside `forecast` and the new views before
-- and after this migration, and after its down (test_forecast_schema.py).
--
-- House rules, as 0049
-- --------------------
-- Every table has a grain COMMENT and every column a COMMENT. Model outputs are
-- DOUBLE PRECISION: estimates, not money. Units are decimal (0.012, never 1.2);
-- variances are per session of log returns; returns are log total returns unless a
-- column says otherwise. Every result row carries run_id. Codes match
-- ^[a-z][a-z0-9_]{0,62}$ and versions ^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$. No
-- extension: one-row-per-key constraints are UNIQUE keys, NULLS NOT DISTINCT where a
-- key part is optional (0047, 0049). A model output that must be a number is
-- CHECKed finite as well: NaN and the infinities compare greater than every number
-- in PostgreSQL, so `x > 0` alone would let them in, and a NaN served as a variance
-- is a silently wrong number.
--
-- `level` and `entity_id` name what a non-security row is about: `aggregate` ->
-- forecast.aggregate_def.aggregate_id; `asset_class` ->
-- forecast.asset_class_def.asset_class_id; `factor` (reserved for Phase B) ->
-- factor.factor_def.factor_id. It is not a foreign key, because the table depends
-- on the level; the loader's forecast_entity_known check and `fafnir forecast
-- verify` hold it (VM-A7).
--
-- Which run a reader gets (ADR 0040 §4)
-- -------------------------------------
-- Forecasts are never overwritten: every run's rows stay. forecast.designated_run
-- names, per model version and origin, the run a reader gets: the latest-promoted
-- live run, else the latest-promoted backfill run; research runs never. One row per
-- origin, not a date range, for 0049's reason: a range constraint needs btree_gist.
-- model_id NULL is the model-independent realized set (UNIQUE NULLS NOT DISTINCT).
--
-- A published model version does not change (ADR 0039 §7)
-- -------------------------------------------------------
-- forecast.model_def's definition columns and its forecast.model_series rows are
-- frozen by trigger once the version leaves `draft`, as factor.model_def's are.
-- `fafnir forecast registry sync` refuses first, with a message; the triggers are
-- for whatever does not go through it. Exactly one version per name is production.
--
-- Privileges
-- ----------
-- 0001's default privileges are per schema, so a new schema starts with none.
--   fafnir_ingest  USAGE; SELECT, INSERT, UPDATE, DELETE on the tables; USAGE,
--                  SELECT on the sequences. No CREATE: the loader stages in
--                  temporary tables.
--   fafnir_ops     USAGE; SELECT.
--   fafnir_read,   nothing in `forecast`. Readers get the mart.v_forecast_* views
--   fafnir_app     below (ADR 0009). The views have definer rights. Do NOT set
--                  security_invoker on them: a mart-only role has no USAGE on
--                  `forecast`, and the view is how it reads. norn reads as norn_app,
--                  a fafnir_app member.
--   PUBLIC         EXECUTE revoked on the two trigger functions.
-- mart.v_forecast_run leaves out the manifest, the input lineage, the host, the
-- manifest's checksum and the load id, as mart.v_factor_run does: they are the
-- operations tier's to read.

BEGIN;

CREATE SCHEMA IF NOT EXISTS forecast;
COMMENT ON SCHEMA forecast IS
    'norn''s forecasts: the registry, the run record and its designation, the '
    'register of the forecast store, and the small results (ADR 0038). '
    'Security-level panels are Parquet files registered in forecast.partition. '
    'Written by fafnir forecast registry sync and fafnir forecast load; read '
    'through mart.v_forecast_*.';

GRANT USAGE ON SCHEMA forecast TO fafnir_ingest, fafnir_ops;

ALTER DEFAULT PRIVILEGES IN SCHEMA forecast
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO fafnir_ingest;
ALTER DEFAULT PRIVILEGES IN SCHEMA forecast
    GRANT USAGE, SELECT ON SEQUENCES TO fafnir_ingest;
ALTER DEFAULT PRIVILEGES IN SCHEMA forecast
    GRANT SELECT ON TABLES TO fafnir_ops;

-- ===========================================================================
-- The registry
-- ===========================================================================

-- ---------------------------------------------------------------------------
-- forecast.model_def
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.model_def (
    model_id      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name          TEXT        NOT NULL
                  CONSTRAINT ck_model_def_name CHECK (name ~ '^[a-z][a-z0-9_]{0,62}$'),
    version       TEXT        NOT NULL
                  CONSTRAINT ck_model_def_version CHECK (version ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$'),
    model_family  TEXT        NOT NULL
                  CONSTRAINT ck_model_def_family CHECK (model_family IN
                      ('volatility', 'return', 'cma', 'factor_risk', 'factor_return')),
    config        JSONB       NOT NULL
                  CONSTRAINT ck_model_def_config CHECK (jsonb_typeof(config) = 'object'),
    config_hash   TEXT        NOT NULL
                  CONSTRAINT ck_model_def_hash CHECK (config_hash ~ '^[0-9a-f]{64}$'),
    start_date    DATE        NOT NULL,
    status        TEXT        NOT NULL DEFAULT 'draft'
                  CONSTRAINT ck_model_def_status CHECK (status IN
                      ('draft', 'published', 'production', 'superseded')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    published_at  TIMESTAMPTZ,
    promoted_at   TIMESTAMPTZ,
    CONSTRAINT ux_model_def_name_version UNIQUE (name, version),
    CONSTRAINT ux_model_def_config_hash UNIQUE (config_hash),
    CONSTRAINT ck_model_def_published_at
        CHECK ((status = 'draft') = (published_at IS NULL)),
    -- A production version has been promoted; fafnir forecast promote stamps it.
    CONSTRAINT ck_model_def_promoted_at
        CHECK (status <> 'production' OR promoted_at IS NOT NULL)
);

-- Exactly one version of a model is production at a time (ADR 0039 §7).
CREATE UNIQUE INDEX ux_forecast_model_def_one_production
    ON forecast.model_def (name) WHERE status = 'production';

COMMENT ON TABLE forecast.model_def IS
    'Forecast model versions. Grain: model_id (one row per name and version). '
    'Immutable once it leaves draft: a change that alters outputs is a new version '
    '(ADR 0039 §7). One production version per name. Written by `fafnir forecast '
    'registry sync` from the file norn exports; production and superseded are set '
    'only by `fafnir forecast promote`.';
COMMENT ON COLUMN forecast.model_def.model_id IS 'fafnir''s id for the model version. Never in a manifest: a run names its model by name, version and config_hash.';
COMMENT ON COLUMN forecast.model_def.name IS 'The model: us_vol_v1, us_ret_v1, us_cma_v1.';
COMMENT ON COLUMN forecast.model_def.version IS 'The version of that model: 1, 2. Unique with name; written NAME@VERSION (us_vol_v1@1).';
COMMENT ON COLUMN forecast.model_def.model_family IS
    'volatility | return | cma. factor_risk and factor_return are reserved for Phase B '
    'and not built (ADR 0037), as 0049 reserves statistical_pca.';
COMMENT ON COLUMN forecast.model_def.config IS
    'The full configuration: windows, refit cadence, minimum history, the cap-and-blend '
    'rule, the fallback rule, the coverage rule, aggregates, asset-class proxies, the '
    'CMA''s fixed inflation and real-growth assumptions, horizons. A JSON object.';
COMMENT ON COLUMN forecast.model_def.config_hash IS
    'sha256 of the canonical model document: name, family, start date, config and the '
    'series list in position order (doc/operations.md, "The forecast model hash"). '
    'The identity of the version; a run names it in its manifest. norn computes it in '
    'norn.artifacts.registry.config_hash, fafnir in fafnir.forecast.registry.config_hash.';
COMMENT ON COLUMN forecast.model_def.start_date IS 'The first origin the model produces (2001-01-02 for the v1 models).';
COMMENT ON COLUMN forecast.model_def.status IS
    'draft (may still change) | published (frozen) | production (the one readers get '
    'by default; one per name) | superseded (a later version took production).';
COMMENT ON COLUMN forecast.model_def.created_at IS 'When the row was first written.';
COMMENT ON COLUMN forecast.model_def.published_at IS 'When the version left draft. NULL exactly while draft.';
COMMENT ON COLUMN forecast.model_def.promoted_at IS 'When the version last became production. NULL: never promoted.';

CREATE FUNCTION forecast.tg_model_def_frozen() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.status <> 'draft' THEN
            RAISE EXCEPTION
                'forecast model % version % is % and cannot be deleted: a published '
                'model version is permanent (ADR 0039)', OLD.name, OLD.version, OLD.status
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN OLD;
    END IF;
    IF OLD.status <> 'draft' THEN
        IF NEW.status = 'draft' THEN
            RAISE EXCEPTION
                'forecast model % version % is % and cannot return to draft (ADR 0039)',
                OLD.name, OLD.version, OLD.status
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF (NEW.name, NEW.version, NEW.model_family, NEW.config, NEW.config_hash,
            NEW.start_date)
           IS DISTINCT FROM
           (OLD.name, OLD.version, OLD.model_family, OLD.config, OLD.config_hash,
            OLD.start_date) THEN
            RAISE EXCEPTION
                'forecast model % version % is % and its definition cannot change: a '
                'change that alters outputs is a new version (ADR 0039)',
                OLD.name, OLD.version, OLD.status
                USING ERRCODE = 'restrict_violation';
        END IF;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER tg_model_def_frozen
    BEFORE UPDATE OR DELETE ON forecast.model_def
    FOR EACH ROW EXECUTE FUNCTION forecast.tg_model_def_frozen();

-- ---------------------------------------------------------------------------
-- forecast.series_def
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.series_def (
    series_id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code                  TEXT        NOT NULL
                          CONSTRAINT ck_series_def_code CHECK (code ~ '^[a-z][a-z0-9_]{0,62}$'),
    name                  TEXT        NOT NULL,
    description           TEXT        NOT NULL DEFAULT '',
    target                TEXT        NOT NULL
                          CONSTRAINT ck_series_def_target CHECK (target IN
                              ('variance', 'return', 'quantile', 'cma', 'covariance',
                               'realized')),
    level                 TEXT        NOT NULL
                          CONSTRAINT ck_series_def_level CHECK (level IN
                              ('security', 'aggregate', 'asset_class', 'factor')),
    method                TEXT        NOT NULL
                          CONSTRAINT ck_series_def_method CHECK (method ~ '^[a-z][a-z0-9_]{0,62}$'),
    unit                  TEXT        NOT NULL
                          CONSTRAINT ck_series_def_unit CHECK (unit IN
                              ('log_return', 'variance_per_session', 'annual_rate',
                               'monthly_covariance')),
    horizons              INTEGER[]   NOT NULL,
    stored_horizons       INTEGER[]   NOT NULL DEFAULT '{}',
    cadence               TEXT        NOT NULL
                          CONSTRAINT ck_series_def_cadence CHECK (cadence IN ('daily', 'month_end')),
    definition_ref        TEXT        NOT NULL,
    definition_version    TEXT        NOT NULL,
    inputs                JSONB       NOT NULL DEFAULT '{}'::jsonb,
    min_history_sessions  INTEGER
                          CONSTRAINT ck_series_def_min_history CHECK (min_history_sessions >= 0),
    benchmark_series_id   BIGINT      REFERENCES forecast.series_def (series_id),
    fu_model_ref          TEXT
                          CONSTRAINT ck_series_def_fu_model_ref
                          CHECK (fu_model_ref ~ '^[a-z][a-z0-9_]{0,62}@[A-Za-z0-9._-]{1,32}$'),
    first_origin          DATE,
    status                TEXT        NOT NULL DEFAULT 'research'
                          CONSTRAINT ck_series_def_status CHECK (status IN
                              ('research', 'candidate', 'active', 'deprecated', 'retired')),
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    retired_at            TIMESTAMPTZ,
    CONSTRAINT ux_series_def_code UNIQUE (code),
    -- Horizons are sessions: positive, none missing. Ascending order is checked by
    -- the registry sync; a CHECK cannot without a function.
    CONSTRAINT ck_series_def_horizons
        CHECK (array_position(horizons, NULL) IS NULL AND 0 < ALL (horizons)),
    -- What is stored is a subset of what is served; the rest is derived on read
    -- (ADR 0038 §3).
    CONSTRAINT ck_series_def_stored_horizons
        CHECK (array_position(stored_horizons, NULL) IS NULL
               AND stored_horizons <@ horizons),
    -- A realized estimate's window is in its definition, not a horizon.
    CONSTRAINT ck_series_def_realized_horizons
        CHECK (target <> 'realized' OR cardinality(horizons) = 0),
    CONSTRAINT ck_series_def_benchmark CHECK (benchmark_series_id <> series_id),
    CONSTRAINT ck_series_def_retired_at
        CHECK ((status = 'retired') = (retired_at IS NOT NULL))
);

COMMENT ON TABLE forecast.series_def IS
    'The series library. Grain: series_id (one row per series; code is its name). A '
    'series is target x method x horizon set x level, never an instrument (ADR 0039 '
    '§7). Adding a series is a row here, never DDL (RV7). Written by `fafnir forecast '
    'registry sync`.';
COMMENT ON COLUMN forecast.series_def.series_id IS 'fafnir''s id for the series.';
COMMENT ON COLUMN forecast.series_def.code IS
    'The series'' stable name: sec_vol_garch_t, agg_vol_ewma, sec_rv_yz_21, sec_ret_capm, '
    'ac_cma_building_block, ac_cov_lw. Never reused for another definition.';
COMMENT ON COLUMN forecast.series_def.name IS 'Display name.';
COMMENT ON COLUMN forecast.series_def.description IS 'What the series is, in a sentence or two.';
COMMENT ON COLUMN forecast.series_def.target IS
    'variance | return | quantile (reserved: VaR and ES are derived from variance series '
    'in v1) | cma | covariance | realized.';
COMMENT ON COLUMN forecast.series_def.level IS
    'security | aggregate | asset_class | factor (reserved for Phase B): what one value '
    'of the series is about.';
COMMENT ON COLUMN forecast.series_def.method IS
    'The estimator: ewma, garch_t, gjr_skewt, har_rv, cc, yang_zhang, parkinson, semidev, '
    'trailing_return, shrunk_mean, capm, building_block, yield_rolldown, cash, lw ... '
    '(norn''s methodology defines each).';
COMMENT ON COLUMN forecast.series_def.unit IS
    'log_return (over the window or horizon) | variance_per_session | annual_rate (CMAs) '
    '| monthly_covariance.';
COMMENT ON COLUMN forecast.series_def.horizons IS
    'Every horizon served, in XNYS sessions, ascending. Empty for a realized series (its '
    'window is in the definition).';
COMMENT ON COLUMN forecast.series_def.stored_horizons IS
    'The horizons stored; the rest are derived on read from the stored state (ADR 0038 '
    '§3). Always a subset of horizons.';
COMMENT ON COLUMN forecast.series_def.cadence IS 'daily | month_end: how often a value is produced.';
COMMENT ON COLUMN forecast.series_def.definition_ref IS 'Where the implementation lives: the norn module path.';
COMMENT ON COLUMN forecast.series_def.definition_version IS
    'The library''s current version of the definition. The version a model was '
    'published with is forecast.model_series.definition_version.';
COMMENT ON COLUMN forecast.series_def.inputs IS
    'The bulk reads the definition depends on (panel_prices, panel_bars, panel_rates ...), '
    'as norn declares them.';
COMMENT ON COLUMN forecast.series_def.min_history_sessions IS
    'Sessions of history a security needs before its first value: 63, 252, 504 (norn ADR '
    '0004). NULL: none stated.';
COMMENT ON COLUMN forecast.series_def.benchmark_series_id IS
    'The series this one must beat out of sample (ADR 0037 §3). NULL: it is a benchmark '
    'or an estimate.';
COMMENT ON COLUMN forecast.series_def.fu_model_ref IS
    'Phase B only: the fu model version the series reads, NAME@VERSION (us_equity_v1@1), '
    'checked by the registry sync against mart.v_factor_model. NULL in Phase A.';
COMMENT ON COLUMN forecast.series_def.first_origin IS 'The first origin with a value. NULL until measured.';
COMMENT ON COLUMN forecast.series_def.status IS
    'research (research runs only) | candidate (in a model version, computed and scored, '
    'never served as the default) | active (in a published version and eligible to be '
    'served) | deprecated | retired. Retirement is soft: the row, its history and its '
    'lineage stay (ADR 0039 §7).';
COMMENT ON COLUMN forecast.series_def.created_at IS 'When the row was first written.';
COMMENT ON COLUMN forecast.series_def.updated_at IS 'When a sync last changed the row.';
COMMENT ON COLUMN forecast.series_def.retired_at IS 'When status became retired. NULL exactly while it is not retired.';

-- ---------------------------------------------------------------------------
-- forecast.model_series
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.model_series (
    model_id            BIGINT  NOT NULL REFERENCES forecast.model_def (model_id) ON DELETE CASCADE,
    series_id           BIGINT  NOT NULL REFERENCES forecast.series_def (series_id),
    position            INTEGER NOT NULL
                        CONSTRAINT ck_model_series_position CHECK (position >= 0),
    role                TEXT    NOT NULL
                        CONSTRAINT ck_model_series_role CHECK (role IN ('benchmark', 'challenger')),
    definition_version  TEXT    NOT NULL,
    PRIMARY KEY (model_id, series_id),
    CONSTRAINT ux_model_series_position UNIQUE (model_id, position)
);

CREATE INDEX ix_model_series_series ON forecast.model_series (series_id);

COMMENT ON TABLE forecast.model_series IS
    'A model version''s series. Grain: (model_id, series_id). Frozen with its model '
    'once the model leaves draft (forecast.tg_model_series_frozen).';
COMMENT ON COLUMN forecast.model_series.model_id IS 'The model version.';
COMMENT ON COLUMN forecast.model_series.series_id IS 'The series it computes.';
COMMENT ON COLUMN forecast.model_series.position IS
    'The series'' order in this model, from 0: the order of its column groups in the '
    'wide Parquet files (security_state).';
COMMENT ON COLUMN forecast.model_series.role IS
    'benchmark | challenger (norn ADR 0008): a challenger is served only after beating '
    'its benchmark out of sample.';
COMMENT ON COLUMN forecast.model_series.definition_version IS
    'The version of the series'' definition this model version was published with.';

CREATE FUNCTION forecast.tg_model_series_frozen() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_model_id BIGINT;
    v_model    RECORD;
BEGIN
    IF TG_OP = 'DELETE' THEN
        v_model_id := OLD.model_id;
    ELSE
        v_model_id := NEW.model_id;
    END IF;
    SELECT name, version, status INTO v_model
      FROM forecast.model_def WHERE model_id = v_model_id;
    -- No parent row: this is the cascade of a draft model's delete.
    IF FOUND AND v_model.status <> 'draft' THEN
        RAISE EXCEPTION
            'forecast model % version % is % and its series cannot change: a '
            'different series set is a new version (ADR 0039)',
            v_model.name, v_model.version, v_model.status
            USING ERRCODE = 'restrict_violation';
    END IF;
    -- An UPDATE that moves a row to another model must respect that model too.
    IF TG_OP = 'UPDATE' AND OLD.model_id IS DISTINCT FROM NEW.model_id THEN
        SELECT name, version, status INTO v_model
          FROM forecast.model_def WHERE model_id = OLD.model_id;
        IF FOUND AND v_model.status <> 'draft' THEN
            RAISE EXCEPTION
                'forecast model % version % is % and its series cannot change: a '
                'different series set is a new version (ADR 0039)',
                v_model.name, v_model.version, v_model.status
                USING ERRCODE = 'restrict_violation';
        END IF;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER tg_model_series_frozen
    BEFORE INSERT OR UPDATE OR DELETE ON forecast.model_series
    FOR EACH ROW EXECUTE FUNCTION forecast.tg_model_series_frozen();

-- Trigger functions are called by the trigger, never by a role. PostgreSQL grants
-- EXECUTE on a new function to PUBLIC; take it back (as 0036 and 0049 do).
REVOKE ALL ON FUNCTION forecast.tg_model_def_frozen() FROM PUBLIC;
REVOKE ALL ON FUNCTION forecast.tg_model_series_frozen() FROM PUBLIC;

-- ---------------------------------------------------------------------------
-- forecast.aggregate_def
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.aggregate_def (
    aggregate_id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code                TEXT        NOT NULL
                        CONSTRAINT ck_aggregate_def_code CHECK (code ~ '^[a-z][a-z0-9_]{0,62}$'),
    name                TEXT        NOT NULL,
    kind                TEXT        NOT NULL
                        CONSTRAINT ck_aggregate_def_kind CHECK (kind IN
                            ('market', 'size_bucket', 'sector')),
    universe            TEXT        NOT NULL,
    weighting           TEXT        NOT NULL
                        CONSTRAINT ck_aggregate_def_weighting CHECK (weighting IN ('cap_prior_close')),
    definition          JSONB       NOT NULL,
    definition_version  TEXT        NOT NULL,
    first_date          DATE,
    status              TEXT        NOT NULL
                        CONSTRAINT ck_aggregate_def_status CHECK (status IN
                            ('active', 'gated', 'retired')),
    gate                TEXT        NOT NULL DEFAULT '',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ux_aggregate_def_code UNIQUE (code),
    -- A gated aggregate says what it waits on.
    CONSTRAINT ck_aggregate_def_gate CHECK (status <> 'gated' OR gate <> '')
);

COMMENT ON TABLE forecast.aggregate_def IS
    'The aggregates norn forecasts. Grain: aggregate_id (one row per aggregate; code is '
    'its name). The registry''s current definitions, as factor.factor_def holds; what a '
    'model version used is in its config and hashed with it. Written by `fafnir '
    'forecast registry sync`.';
COMMENT ON COLUMN forecast.aggregate_def.aggregate_id IS 'fafnir''s id; entity_id of a level = aggregate row.';
COMMENT ON COLUMN forecast.aggregate_def.code IS
    'The aggregate''s stable name: us_market, us_size_1 ... us_size_5; sectors us_sic_<code> '
    'when ungated.';
COMMENT ON COLUMN forecast.aggregate_def.name IS 'Display name.';
COMMENT ON COLUMN forecast.aggregate_def.kind IS 'market | size_bucket | sector.';
COMMENT ON COLUMN forecast.aggregate_def.universe IS 'The member universe: common_stock (norn ADR 0004 §5).';
COMMENT ON COLUMN forecast.aggregate_def.weighting IS
    'cap_prior_close: a member''s weight on session s is its market cap at the close of s-1.';
COMMENT ON COLUMN forecast.aggregate_def.definition IS
    'The membership rule: breakpoints, review cadence; for sectors the SIC map_version.';
COMMENT ON COLUMN forecast.aggregate_def.definition_version IS 'The version of that rule.';
COMMENT ON COLUMN forecast.aggregate_def.first_date IS 'The first session with a value. NULL until measured.';
COMMENT ON COLUMN forecast.aggregate_def.status IS
    'active | gated | retired. Sectors are gated until ADR 0028''s classification history '
    'is loaded and reviewed (ADR 0037 §4).';
COMMENT ON COLUMN forecast.aggregate_def.gate IS 'What a gated aggregate waits on, in words. Empty unless gated.';
COMMENT ON COLUMN forecast.aggregate_def.created_at IS 'When the row was first written.';
COMMENT ON COLUMN forecast.aggregate_def.updated_at IS 'When a sync last changed the row.';

-- ---------------------------------------------------------------------------
-- forecast.asset_class_def
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.asset_class_def (
    asset_class_id      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code                TEXT        NOT NULL
                        CONSTRAINT ck_asset_class_def_code CHECK (code ~ '^[a-z][a-z0-9_]{0,62}$'),
    name                TEXT        NOT NULL,
    construction        TEXT        NOT NULL
                        CONSTRAINT ck_asset_class_def_construction CHECK (construction IN
                            ('aggregate', 'treasury_curve', 'risk_free', 'proxy_security')),
    proxy_aggregate_id  BIGINT      REFERENCES forecast.aggregate_def (aggregate_id),
    proxy_security_id   BIGINT      REFERENCES core.security (security_id),
    curve_series        TEXT[]      NOT NULL DEFAULT '{}',
    duration_bucket     TEXT
                        CONSTRAINT ck_asset_class_def_duration CHECK (duration_bucket IN
                            ('short', 'intermediate', 'long')),
    inception_date      DATE,
    first_origin        DATE,
    gap_note            TEXT        NOT NULL DEFAULT '',
    status              TEXT        NOT NULL
                        CONSTRAINT ck_asset_class_def_status CHECK (status IN ('active', 'retired')),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ux_asset_class_def_code UNIQUE (code),
    -- Each construction names exactly the source it is built from.
    CONSTRAINT ck_asset_class_def_proxy_aggregate
        CHECK ((construction = 'aggregate') = (proxy_aggregate_id IS NOT NULL)),
    CONSTRAINT ck_asset_class_def_proxy_security
        CHECK ((construction = 'proxy_security') = (proxy_security_id IS NOT NULL)),
    CONSTRAINT ck_asset_class_def_curve_series
        CHECK (array_position(curve_series, NULL) IS NULL
               AND (construction IN ('treasury_curve', 'risk_free'))
                   = (cardinality(curve_series) > 0)),
    CONSTRAINT ck_asset_class_def_duration_bucket
        CHECK ((construction = 'treasury_curve') = (duration_bucket IS NOT NULL))
);

COMMENT ON TABLE forecast.asset_class_def IS
    'The CMA asset classes. Grain: asset_class_id (one row per class; code is its name). '
    'The registry''s current definitions; the proxy a model version used is in its config '
    'and hashed with it. Nothing is spliced: a class before its proxy''s inception is '
    'absent, and gap_note says so (ADR 0037 §4). Written by `fafnir forecast registry '
    'sync`.';
COMMENT ON COLUMN forecast.asset_class_def.asset_class_id IS 'fafnir''s id; entity_id of a level = asset_class row.';
COMMENT ON COLUMN forecast.asset_class_def.code IS
    'The class''s stable name: us_equity, ust_short, ust_intermediate, ust_long, cash, '
    'intl_developed, emerging, ig_credit, high_yield, tips, reits, commodities.';
COMMENT ON COLUMN forecast.asset_class_def.name IS 'Display name.';
COMMENT ON COLUMN forecast.asset_class_def.construction IS
    'aggregate (an aggregate of securities) | treasury_curve (FRED yields) | risk_free '
    '(the bill rate) | proxy_security (one ETF).';
COMMENT ON COLUMN forecast.asset_class_def.proxy_aggregate_id IS 'The aggregate it is built from. Set exactly when construction is aggregate.';
COMMENT ON COLUMN forecast.asset_class_def.proxy_security_id IS 'The proxy ETF. Set exactly when construction is proxy_security.';
COMMENT ON COLUMN forecast.asset_class_def.curve_series IS
    'FRED codes, for treasury_curve (DGS2, DGS5 ...) and risk_free (DTB3); empty otherwise.';
COMMENT ON COLUMN forecast.asset_class_def.duration_bucket IS 'short | intermediate | long for a Treasury class; NULL otherwise.';
COMMENT ON COLUMN forecast.asset_class_def.inception_date IS 'The proxy''s first usable session.';
COMMENT ON COLUMN forecast.asset_class_def.first_origin IS 'Inception plus the model''s warm-up: no CMA before it.';
COMMENT ON COLUMN forecast.asset_class_def.gap_note IS
    'What is absent and why ("no proxy before 2003-07-xx; absent, never spliced"), printed '
    'with every CMA table.';
COMMENT ON COLUMN forecast.asset_class_def.status IS 'active | retired.';
COMMENT ON COLUMN forecast.asset_class_def.created_at IS 'When the row was first written.';
COMMENT ON COLUMN forecast.asset_class_def.updated_at IS 'When a sync last changed the row.';

-- ===========================================================================
-- The run record
-- ===========================================================================

-- ---------------------------------------------------------------------------
-- forecast.run
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.run (
    run_id              UUID        PRIMARY KEY,
    model_id            BIGINT      REFERENCES forecast.model_def (model_id),
    run_type            TEXT        NOT NULL
                        CONSTRAINT ck_run_type CHECK (run_type IN ('daily', 'backfill', 'research')),
    claimed_provenance  TEXT        NOT NULL
                        CONSTRAINT ck_run_claimed_provenance CHECK (claimed_provenance IN
                            ('live', 'backfilled')),
    provenance          TEXT        NOT NULL
                        CONSTRAINT ck_run_provenance CHECK (provenance IN
                            ('live', 'backfilled', 'mixed')),
    date_from           DATE        NOT NULL,
    date_to             DATE        NOT NULL,
    norn_version        TEXT        NOT NULL,
    norn_git_sha        TEXT        NOT NULL,
    arch_version        TEXT        NOT NULL,
    config_hash         TEXT
                        CONSTRAINT ck_run_config_hash CHECK (config_hash ~ '^[0-9a-f]{64}$'),
    inputs              JSONB       NOT NULL,
    manifest            JSONB       NOT NULL,
    artifact_sha256     TEXT        NOT NULL
                        CONSTRAINT ck_run_artifact_sha256 CHECK (artifact_sha256 ~ '^[0-9a-f]{64}$'),
    row_counts          JSONB       NOT NULL DEFAULT '{}'::jsonb,
    status              TEXT        NOT NULL DEFAULT 'promoted'
                        CONSTRAINT ck_run_status CHECK (status IN ('promoted', 'superseded')),
    host                TEXT,
    started_at          TIMESTAMPTZ NOT NULL,
    finished_at         TIMESTAMPTZ NOT NULL,
    loaded_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    superseded_at       TIMESTAMPTZ,
    ingestion_run_id    BIGINT      REFERENCES ops.ingestion_run (ingestion_run_id),
    CONSTRAINT ck_run_dates CHECK (date_from <= date_to),
    CONSTRAINT ck_run_times CHECK (started_at <= finished_at),
    -- A run of a model names the model's configuration; a realized-set run has neither.
    CONSTRAINT ck_run_model_hash CHECK ((model_id IS NULL) = (config_hash IS NULL)),
    CONSTRAINT ck_run_superseded_at
        CHECK ((status = 'superseded') = (superseded_at IS NOT NULL)),
    -- Only a daily run can be live, and a backfilled claim is never upgraded (ADR
    -- 0040 §3): the loader may only downgrade what norn claimed.
    CONSTRAINT ck_run_live_is_daily CHECK (run_type = 'daily' OR provenance = 'backfilled'),
    CONSTRAINT ck_run_never_upgraded
        CHECK (claimed_provenance = 'live' OR provenance = 'backfilled')
);

CREATE INDEX ix_run_model_dates ON forecast.run (model_id, date_from, date_to);
CREATE INDEX ix_run_provenance_model ON forecast.run (provenance, model_id);

COMMENT ON TABLE forecast.run IS
    'Promoted runs of norn. Grain: run_id. Every stored forecast value carries a run_id, '
    'and this row ties it to the code, the configuration and the state of each input '
    '(RV4). Rows are never deleted: a recomputed run is a new run, the old one is '
    'superseded, and its record and manifest stay (ADR 0038 §5, ADR 0040 §2).';
COMMENT ON COLUMN forecast.run.run_id IS
    'Generated by norn from everything that determines the output; the key a load is '
    'idempotent on.';
COMMENT ON COLUMN forecast.run.model_id IS 'The model version run. NULL: a realized-set run (model-independent).';
COMMENT ON COLUMN forecast.run.run_type IS 'daily | backfill | research. A research run is never designated.';
COMMENT ON COLUMN forecast.run.claimed_provenance IS
    'live | backfilled, as the manifest claims it: live for a daily run, backfilled '
    'otherwise (norn ADR 0006).';
COMMENT ON COLUMN forecast.run.provenance IS
    'As the loader assigned it from its own promotion time (ADR 0040 §3): live, '
    'backfilled, or mixed for a daily run that caught up an origin whose next open had '
    'passed. Per origin a row is live exactly when run_type is daily and loaded_at '
    'precedes 09:30 ET of the session after the origin; forecast.designated_run.provenance '
    'is the per-origin value. A failed live claim is stored backfilled; a backfilled '
    'claim is never upgraded.';
COMMENT ON COLUMN forecast.run.date_from IS 'First origin computed, inclusive.';
COMMENT ON COLUMN forecast.run.date_to IS 'Last origin computed, inclusive.';
COMMENT ON COLUMN forecast.run.norn_version IS 'The norn release that computed the run.';
COMMENT ON COLUMN forecast.run.norn_git_sha IS 'The norn commit that computed the run.';
COMMENT ON COLUMN forecast.run.arch_version IS 'The pinned arch version the fits used.';
COMMENT ON COLUMN forecast.run.config_hash IS
    'The model configuration hash the run was computed under; equals '
    'forecast.model_def.config_hash of model_id. NULL exactly when model_id is.';
COMMENT ON COLUMN forecast.run.inputs IS
    'The lineage block of every bulk read the run made (ADR 0025), and the duk factor '
    'specific reads that supplied delisting returns, with the fu run each came from.';
COMMENT ON COLUMN forecast.run.manifest IS 'The run''s manifest.json as loaded (doc/schemas/forecast-manifest.schema.json).';
COMMENT ON COLUMN forecast.run.artifact_sha256 IS 'sha256 of the manifest file.';
COMMENT ON COLUMN forecast.run.row_counts IS
    'Rows loaded per output, and the refusals, fallbacks and pending targets by reason, '
    'as the loader counted them.';
COMMENT ON COLUMN forecast.run.status IS
    'promoted: loaded. superseded: designated for no origin any more (a later run took '
    'each), or its model version''s files were purged.';
COMMENT ON COLUMN forecast.run.host IS 'The machine norn ran on.';
COMMENT ON COLUMN forecast.run.started_at IS 'When norn started the run.';
COMMENT ON COLUMN forecast.run.finished_at IS 'When norn finished the run.';
COMMENT ON COLUMN forecast.run.loaded_at IS 'When fafnir promoted the run: the time the live rule reads.';
COMMENT ON COLUMN forecast.run.superseded_at IS
    'When the run was superseded; its security-level files are removed [forecast] '
    'artifact_retention_days later.';
COMMENT ON COLUMN forecast.run.ingestion_run_id IS 'The load that promoted it (ops.ingestion_run).';

-- ---------------------------------------------------------------------------
-- forecast.designated_run
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.designated_run (
    model_id         BIGINT      REFERENCES forecast.model_def (model_id),
    origin_date      DATE        NOT NULL,
    run_id           UUID        NOT NULL REFERENCES forecast.run (run_id),
    provenance       TEXT        NOT NULL
                     CONSTRAINT ck_designated_run_provenance CHECK (provenance IN
                         ('live', 'backfilled')),
    designated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    replaced_run_id  UUID        REFERENCES forecast.run (run_id),
    reason           TEXT        NOT NULL
                     CONSTRAINT ck_designated_run_reason CHECK (reason IN
                         ('first', 'later_live', 'later_backfill', 'live_over_backfill')),
    CONSTRAINT ux_designated_run_model_origin UNIQUE NULLS NOT DISTINCT (model_id, origin_date),
    -- The first designation replaced nothing; every later one replaced another run.
    CONSTRAINT ck_designated_run_replaced
        CHECK ((reason = 'first') = (replaced_run_id IS NULL)),
    CONSTRAINT ck_designated_run_not_itself CHECK (replaced_run_id <> run_id),
    -- The reason agrees with what was designated (ADR 0040 §4).
    CONSTRAINT ck_designated_run_reason_provenance
        CHECK (reason NOT IN ('later_live', 'live_over_backfill') OR provenance = 'live'),
    CONSTRAINT ck_designated_run_backfill_provenance
        CHECK (reason <> 'later_backfill' OR provenance = 'backfilled')
);

CREATE INDEX ix_designated_run_run ON forecast.designated_run (run_id);

COMMENT ON TABLE forecast.designated_run IS
    'Which run a reader gets. Grain: (model_id, origin_date), one row per model version '
    'and origin; model_id NULL is the realized set, and NULLs count as equal in the '
    'key. A run computes every series of its version, so this is ADR 0040 §4''s rule '
    'per series: the latest-promoted live run, else the latest-promoted backfill run; '
    'research runs never. A live designation is final once the next open has passed. '
    'Written by the loader in its promote transaction.';
COMMENT ON COLUMN forecast.designated_run.model_id IS 'The model version. NULL: the realized set.';
COMMENT ON COLUMN forecast.designated_run.origin_date IS 'The origin: the close of that session.';
COMMENT ON COLUMN forecast.designated_run.run_id IS 'The run whose rows a reader gets for it.';
COMMENT ON COLUMN forecast.designated_run.provenance IS
    'live | backfilled: the designated run''s provenance for this origin. Authoritative '
    'for readers; it is not in the immutable files.';
COMMENT ON COLUMN forecast.designated_run.designated_at IS 'When this run was designated for the origin.';
COMMENT ON COLUMN forecast.designated_run.replaced_run_id IS 'The run this one displaced. NULL exactly for a first designation.';
COMMENT ON COLUMN forecast.designated_run.reason IS
    'first | later_live (a re-run on the same night, both in time) | later_backfill (a '
    'later backfill over a backfilled origin) | live_over_backfill.';

-- ---------------------------------------------------------------------------
-- forecast.partition
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.partition (
    partition_id  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id        UUID        NOT NULL REFERENCES forecast.run (run_id),
    dataset       TEXT        NOT NULL
                  CONSTRAINT ck_partition_dataset CHECK (dataset IN
                      ('security_state', 'security_monthend', 'security_param',
                       'security_target', 'security_realized')),
    model_id      BIGINT      REFERENCES forecast.model_def (model_id),
    year          INTEGER     NOT NULL
                  CONSTRAINT ck_partition_year CHECK (year BETWEEN 1900 AND 2200),
    path          TEXT        NOT NULL,
    sha256        TEXT        NOT NULL
                  CONSTRAINT ck_partition_sha256 CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    row_count     BIGINT      NOT NULL
                  CONSTRAINT ck_partition_row_count CHECK (row_count >= 0),
    date_from     DATE        NOT NULL,
    date_to       DATE        NOT NULL,
    columns       JSONB       NOT NULL,
    is_current    BOOLEAN     NOT NULL DEFAULT true,
    removed_at    TIMESTAMPTZ,
    CONSTRAINT ux_partition_path UNIQUE (path),
    CONSTRAINT ck_partition_dates CHECK (date_from <= date_to),
    -- Realized estimates and targets are model-independent; the rest belong to one
    -- model version (ADR 0038 §2).
    CONSTRAINT ck_partition_model
        CHECK ((dataset IN ('security_realized', 'security_target')) = (model_id IS NULL)),
    -- A path stays inside the store: relative, and never climbing out of it.
    CONSTRAINT ck_partition_path CHECK (path !~ '^/' AND path !~ '(^|/)\.\.(/|$)'),
    -- ... and under its own dataset's directory, so a staged file (.staging/) is
    -- never registered.
    CONSTRAINT ck_partition_path_dataset CHECK (starts_with(path, dataset || '/')),
    -- A file removed from the store is not current.
    CONSTRAINT ck_partition_removed CHECK (removed_at IS NULL OR NOT is_current)
);

CREATE INDEX ix_partition_run ON forecast.partition (run_id);
CREATE INDEX ix_partition_lookup
    ON forecast.partition (dataset, model_id, year) WHERE is_current;

COMMENT ON TABLE forecast.partition IS
    'The register of Parquet files in the forecast store. Grain: partition_id (one row '
    'per file; path is unique). A published file is immutable (ADR 0038 §2); duk opens '
    'only files named here, and the backup mirror follows this register (ADR 0038 §6). '
    'The row stays after the file is removed.';
COMMENT ON COLUMN forecast.partition.partition_id IS 'fafnir''s id for the file.';
COMMENT ON COLUMN forecast.partition.run_id IS 'The run that wrote the file.';
COMMENT ON COLUMN forecast.partition.dataset IS
    'security_state | security_monthend | security_param (per model) | security_target | '
    'security_realized (the realized set).';
COMMENT ON COLUMN forecast.partition.model_id IS
    'The model version. NULL exactly for security_realized and security_target.';
COMMENT ON COLUMN forecast.partition.year IS 'The calendar year of the file''s origins.';
COMMENT ON COLUMN forecast.partition.path IS
    'The file, relative to [forecast] store_dir, under its dataset''s directory: '
    '<dataset>/[model=<model_id>/]year=YYYY/<run_id>.parquet.';
COMMENT ON COLUMN forecast.partition.sha256 IS 'sha256 of the file.';
COMMENT ON COLUMN forecast.partition.row_count IS 'Rows in the file.';
COMMENT ON COLUMN forecast.partition.date_from IS 'First origin in the file, inclusive.';
COMMENT ON COLUMN forecast.partition.date_to IS 'Last origin in the file, inclusive.';
COMMENT ON COLUMN forecast.partition.columns IS 'The file''s columns: name, type and encoding, in order.';
COMMENT ON COLUMN forecast.partition.is_current IS
    'A model dataset: true while forecast.designated_run names the file''s run for an '
    'origin in it. security_target: true until a later full realized-set run covers the '
    'file''s whole origin range (a pending-only rescoring run never retires a file). '
    'False: nothing reads it by default, and retention may remove it.';
COMMENT ON COLUMN forecast.partition.removed_at IS
    'When retention or `fafnir forecast purge` removed the file from the store. NULL: '
    'still in the store. Never set while is_current.';

-- ===========================================================================
-- The small results
-- ===========================================================================

-- ---------------------------------------------------------------------------
-- forecast.param
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.param (
    param_id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    model_id         BIGINT  NOT NULL REFERENCES forecast.model_def (model_id),
    series_id        BIGINT  NOT NULL REFERENCES forecast.series_def (series_id),
    level            TEXT    NOT NULL
                     CONSTRAINT ck_param_level CHECK (level IN ('aggregate', 'asset_class', 'factor')),
    entity_id        BIGINT  NOT NULL,
    refit_date       DATE    NOT NULL,
    training_start   DATE    NOT NULL,
    training_end     DATE    NOT NULL,
    n_obs            INTEGER NOT NULL
                     CONSTRAINT ck_param_n_obs CHECK (n_obs > 0),
    params           JSONB   NOT NULL
                     CONSTRAINT ck_param_params CHECK (jsonb_typeof(params) = 'object'),
    loglik           DOUBLE PRECISION
                     CONSTRAINT ck_param_loglik_finite
                     CHECK (loglik > '-Infinity'::float8 AND loglik < 'Infinity'::float8),
    converged        BOOLEAN NOT NULL,
    fallback_reason  TEXT,
    run_id           UUID    NOT NULL REFERENCES forecast.run (run_id),
    CONSTRAINT ux_param UNIQUE (model_id, series_id, level, entity_id, refit_date),
    CONSTRAINT ck_param_training CHECK (training_start <= training_end),
    -- A fit uses only data known at its origin (ADR 0040 §1).
    CONSTRAINT ck_param_training_end CHECK (training_end <= refit_date)
);

CREATE INDEX ix_param_run ON forecast.param (run_id);

COMMENT ON TABLE forecast.param IS
    'Fitted parameters for the non-security levels (a security''s are in the '
    'security_param dataset). Grain: param_id; natural key (model_id, series_id, level, '
    'entity_id, refit_date). Holds the designated run''s rows.';
COMMENT ON COLUMN forecast.param.param_id IS 'fafnir''s id for the parameter set; aggregate_state.param_id points here.';
COMMENT ON COLUMN forecast.param.model_id IS 'The model version.';
COMMENT ON COLUMN forecast.param.series_id IS 'The series (method) fitted.';
COMMENT ON COLUMN forecast.param.level IS 'aggregate | asset_class | factor (reserved for Phase B).';
COMMENT ON COLUMN forecast.param.entity_id IS 'The aggregate_id, asset_class_id or factor_id, by level.';
COMMENT ON COLUMN forecast.param.refit_date IS 'The origin of the refit (a month-end).';
COMMENT ON COLUMN forecast.param.training_start IS 'First session of the fit window.';
COMMENT ON COLUMN forecast.param.training_end IS
    'Last session of the fit window: never after refit_date. A row at origin t is served '
    'only with parameters whose training_end <= t (ADR 0040 §1).';
COMMENT ON COLUMN forecast.param.n_obs IS 'Observations in the fit (at most 2,520 sessions, at least 504; norn ADR 0005).';
COMMENT ON COLUMN forecast.param.params IS
    'Named float64 parameters: mu, omega, alpha, gamma, beta, nu, skew_lambda, kappa (the '
    'exact E[z^2 1{z<0}] of the fitted law; 0.5 if symmetric), har_b0, har_bd, har_bw, '
    'har_bm, ewma_lambda, unconditional_var, long_run_var_shrunk (the blend''s state), and '
    'the standardized distribution''s constants z_q95, z_q99, z_es95, z_es99 that VaR and '
    'ES are derived from (ADR 0038 §3).';
COMMENT ON COLUMN forecast.param.loglik IS 'Log-likelihood under arch''s definition (norn ADR 0002). Finite or NULL.';
COMMENT ON COLUMN forecast.param.converged IS 'Whether the optimizer converged.';
COMMENT ON COLUMN forecast.param.fallback_reason IS
    'NULL: the fit is used. Else why the fallback rule applied (not_converged, '
    'nonstationary, short_history ...).';
COMMENT ON COLUMN forecast.param.run_id IS 'The run that produced the row.';

-- ---------------------------------------------------------------------------
-- forecast.aggregate_state
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.aggregate_state (
    model_id     BIGINT  NOT NULL REFERENCES forecast.model_def (model_id),
    series_id    BIGINT  NOT NULL REFERENCES forecast.series_def (series_id),
    level        TEXT    NOT NULL
                 CONSTRAINT ck_aggregate_state_level CHECK (level IN ('aggregate', 'asset_class')),
    entity_id    BIGINT  NOT NULL,
    origin_date  DATE    NOT NULL,
    var_h1       DOUBLE PRECISION NOT NULL
                 CONSTRAINT ck_aggregate_state_var_h1
                 CHECK (var_h1 > 0 AND var_h1 < 'Infinity'::float8),
    param_id     BIGINT  REFERENCES forecast.param (param_id),
    input_dq     BOOLEAN NOT NULL DEFAULT false,
    flags        INTEGER NOT NULL DEFAULT 0
                 CONSTRAINT ck_aggregate_state_flags CHECK (flags >= 0),
    run_id       UUID    NOT NULL REFERENCES forecast.run (run_id),
    provenance   TEXT    NOT NULL
                 CONSTRAINT ck_aggregate_state_provenance CHECK (provenance IN ('live', 'backfilled')),
    PRIMARY KEY (model_id, series_id, level, entity_id, origin_date)
);

CREATE INDEX ix_aggregate_state_run ON forecast.aggregate_state (run_id);

COMMENT ON TABLE forecast.aggregate_state IS
    'Daily state for aggregates and asset classes: what every derivable horizon comes '
    'from (ADR 0038 §3). Grain: (model_id, series_id, level, entity_id, origin_date). '
    'Holds the designated run''s rows only: a later designated run replaces them.';
COMMENT ON COLUMN forecast.aggregate_state.model_id IS 'The model version.';
COMMENT ON COLUMN forecast.aggregate_state.series_id IS 'The series (method).';
COMMENT ON COLUMN forecast.aggregate_state.level IS 'aggregate | asset_class.';
COMMENT ON COLUMN forecast.aggregate_state.entity_id IS 'The aggregate_id or asset_class_id, by level.';
COMMENT ON COLUMN forecast.aggregate_state.origin_date IS 'The origin: the close of that session.';
COMMENT ON COLUMN forecast.aggregate_state.var_h1 IS
    'Next-session variance of the log total return, sigma^2_{t+1}, per session. Positive '
    'and finite.';
COMMENT ON COLUMN forecast.aggregate_state.param_id IS
    'The refit in force (training_end <= origin_date). NULL for a parameter-free method: '
    'EWMA''s lambda is in the config.';
COMMENT ON COLUMN forecast.aggregate_state.input_dq IS
    'An error-level input flag was open at the origin on a bar in the fit window (ADR 0042 '
    '§1). The row is kept, never dropped; the flag ids are in the run''s lineage.';
COMMENT ON COLUMN forecast.aggregate_state.flags IS
    'Bitmask, bits defined in the manifest''s flag_bits: 0 fallback in force, 1 short '
    'history, 2 a member pending (aggregates) ...';
COMMENT ON COLUMN forecast.aggregate_state.run_id IS 'The run that produced the row.';
COMMENT ON COLUMN forecast.aggregate_state.provenance IS 'live | backfilled: the run''s for this origin, held equal by the loader.';

-- ---------------------------------------------------------------------------
-- forecast.aggregate_forecast
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.aggregate_forecast (
    model_id           BIGINT  NOT NULL REFERENCES forecast.model_def (model_id),
    series_id          BIGINT  NOT NULL REFERENCES forecast.series_def (series_id),
    level              TEXT    NOT NULL
                       CONSTRAINT ck_aggregate_forecast_level CHECK (level IN ('aggregate', 'asset_class')),
    entity_id          BIGINT  NOT NULL,
    origin_date        DATE    NOT NULL,
    horizon_sessions   INTEGER NOT NULL
                       CONSTRAINT ck_aggregate_forecast_horizon CHECK (horizon_sessions > 0),
    variance           DOUBLE PRECISION NOT NULL
                       CONSTRAINT ck_aggregate_forecast_variance
                       CHECK (variance > 0 AND variance < 'Infinity'::float8),
    long_run_variance  DOUBLE PRECISION
                       CONSTRAINT ck_aggregate_forecast_long_run
                       CHECK (long_run_variance > 0 AND long_run_variance < 'Infinity'::float8),
    blend_weight       DOUBLE PRECISION
                       CONSTRAINT ck_aggregate_forecast_blend CHECK (blend_weight BETWEEN 0 AND 1),
    input_dq           BOOLEAN NOT NULL DEFAULT false,
    flags              INTEGER NOT NULL DEFAULT 0
                       CONSTRAINT ck_aggregate_forecast_flags CHECK (flags >= 0),
    run_id             UUID    NOT NULL REFERENCES forecast.run (run_id),
    provenance         TEXT    NOT NULL
                       CONSTRAINT ck_aggregate_forecast_provenance CHECK (provenance IN ('live', 'backfilled')),
    PRIMARY KEY (model_id, series_id, level, entity_id, origin_date, horizon_sessions)
);

CREATE INDEX ix_aggregate_forecast_run ON forecast.aggregate_forecast (run_id);

COMMENT ON TABLE forecast.aggregate_forecast IS
    'Stored horizons for aggregates and asset classes, month-end: the ones with no closed '
    'form, the blended long-run variances and the long horizons (ADR 0038 §3). Grain: '
    '(model_id, series_id, level, entity_id, origin_date, horizon_sessions). Holds the '
    'designated run''s rows only.';
COMMENT ON COLUMN forecast.aggregate_forecast.model_id IS 'The model version.';
COMMENT ON COLUMN forecast.aggregate_forecast.series_id IS 'The series (method).';
COMMENT ON COLUMN forecast.aggregate_forecast.level IS 'aggregate | asset_class.';
COMMENT ON COLUMN forecast.aggregate_forecast.entity_id IS 'The aggregate_id or asset_class_id, by level.';
COMMENT ON COLUMN forecast.aggregate_forecast.origin_date IS 'The origin, a month-end session.';
COMMENT ON COLUMN forecast.aggregate_forecast.horizon_sessions IS 'The horizon, in XNYS sessions: 63 ... 2,520.';
COMMENT ON COLUMN forecast.aggregate_forecast.variance IS
    'The variance of the log total return over sessions t+1 ... t+h: cumulative, the sum '
    'of the sessions'' variances. Positive and finite.';
COMMENT ON COLUMN forecast.aggregate_forecast.long_run_variance IS 'The blend''s target, per session. NULL: no blend at this horizon.';
COMMENT ON COLUMN forecast.aggregate_forecast.blend_weight IS 'Weight on the long-run variance at this horizon, 0 to 1.';
COMMENT ON COLUMN forecast.aggregate_forecast.input_dq IS 'As forecast.aggregate_state.input_dq.';
COMMENT ON COLUMN forecast.aggregate_forecast.flags IS 'As forecast.aggregate_state.flags.';
COMMENT ON COLUMN forecast.aggregate_forecast.run_id IS 'The run that produced the row.';
COMMENT ON COLUMN forecast.aggregate_forecast.provenance IS 'live | backfilled: the run''s for this origin.';

-- ---------------------------------------------------------------------------
-- forecast.cma
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.cma (
    model_id          BIGINT  NOT NULL REFERENCES forecast.model_def (model_id),
    series_id         BIGINT  NOT NULL REFERENCES forecast.series_def (series_id),
    asset_class_id    BIGINT  NOT NULL REFERENCES forecast.asset_class_def (asset_class_id),
    origin_date       DATE    NOT NULL,
    horizon_sessions  INTEGER NOT NULL
                      CONSTRAINT ck_cma_horizon CHECK (horizon_sessions IN (756, 1260, 2520)),
    statistic         TEXT    NOT NULL
                      CONSTRAINT ck_cma_statistic CHECK (statistic IN
                          ('exp_return_geo', 'exp_return_arith', 'volatility', 'band_low',
                           'band_high')),
    value             DOUBLE PRECISION NOT NULL
                      CONSTRAINT ck_cma_value_finite
                      CHECK (value > '-Infinity'::float8 AND value < 'Infinity'::float8),
    assumptions       JSONB   NOT NULL
                      CONSTRAINT ck_cma_assumptions CHECK (jsonb_typeof(assumptions) = 'object'),
    run_id            UUID    NOT NULL REFERENCES forecast.run (run_id),
    provenance        TEXT    NOT NULL
                      CONSTRAINT ck_cma_provenance CHECK (provenance IN ('live', 'backfilled')),
    PRIMARY KEY (model_id, asset_class_id, origin_date, horizon_sessions, statistic)
);

CREATE INDEX ix_cma_run ON forecast.cma (run_id);

COMMENT ON TABLE forecast.cma IS
    'Capital market assumptions. Grain: (model_id, asset_class_id, origin_date, '
    'horizon_sessions, statistic). Holds the designated run''s rows only. Every row '
    'states its assumptions: until Phase C inflation and real growth are fixed in the '
    'model configuration, and are assumptions, not data (ADR 0037 §6).';
COMMENT ON COLUMN forecast.cma.model_id IS 'The model version (us_cma_v1).';
COMMENT ON COLUMN forecast.cma.series_id IS 'The method: ac_cma_building_block, ac_cma_yield_rolldown, ac_cma_cash.';
COMMENT ON COLUMN forecast.cma.asset_class_id IS 'The asset class.';
COMMENT ON COLUMN forecast.cma.origin_date IS 'The origin, a month-end session.';
COMMENT ON COLUMN forecast.cma.horizon_sessions IS '756, 1,260 or 2,520 sessions: 3, 5 or 10 years.';
COMMENT ON COLUMN forecast.cma.statistic IS 'exp_return_geo | exp_return_arith | volatility | band_low | band_high.';
COMMENT ON COLUMN forecast.cma.value IS
    'Annual, decimal (0.06 is 6%). The band is around exp_return_geo. Finite.';
COMMENT ON COLUMN forecast.cma.assumptions IS
    'The building blocks and every stated assumption: inflation and real_growth (fixed, '
    'from the config, until Phase C), yield, roll-down, valuation term, band coverage; '
    'source "assumption" on each non-data input.';
COMMENT ON COLUMN forecast.cma.run_id IS 'The run that produced the row.';
COMMENT ON COLUMN forecast.cma.provenance IS 'live | backfilled: the run''s for this origin.';

-- ---------------------------------------------------------------------------
-- forecast.asset_class_covariance
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.asset_class_covariance (
    model_id      BIGINT   NOT NULL REFERENCES forecast.model_def (model_id),
    series_id     BIGINT   NOT NULL REFERENCES forecast.series_def (series_id),
    method        TEXT     NOT NULL
                  CONSTRAINT ck_asset_class_covariance_method CHECK (method IN ('lw', 'ewma')),
    origin_date   DATE     NOT NULL,
    n_classes     INTEGER  NOT NULL
                  CONSTRAINT ck_asset_class_covariance_n CHECK (n_classes >= 1),
    classes       BIGINT[] NOT NULL,
    packed_upper  DOUBLE PRECISION[] NOT NULL,
    n_months      INTEGER  NOT NULL
                  CONSTRAINT ck_asset_class_covariance_months CHECK (n_months > 0),
    shrinkage     DOUBLE PRECISION
                  CONSTRAINT ck_asset_class_covariance_shrinkage CHECK (shrinkage BETWEEN 0 AND 1),
    psd_min_eig   DOUBLE PRECISION NOT NULL
                  CONSTRAINT ck_asset_class_covariance_min_eig_finite
                  CHECK (psd_min_eig > '-Infinity'::float8 AND psd_min_eig < 'Infinity'::float8),
    run_id        UUID     NOT NULL REFERENCES forecast.run (run_id),
    provenance    TEXT     NOT NULL
                  CONSTRAINT ck_asset_class_covariance_provenance CHECK (provenance IN ('live', 'backfilled')),
    PRIMARY KEY (model_id, series_id, origin_date),
    CONSTRAINT ck_asset_class_covariance_classes
        CHECK (cardinality(classes) = n_classes AND array_position(classes, NULL) IS NULL),
    -- An n x n symmetric matrix has n(n+1)/2 values in its upper triangle, each a
    -- number (PostgreSQL's NaN equals NaN, so <> ALL finds it).
    CONSTRAINT ck_asset_class_covariance_packed
        CHECK (cardinality(packed_upper) = n_classes * (n_classes + 1) / 2
               AND array_position(packed_upper, NULL) IS NULL
               AND 'NaN'::float8 <> ALL (packed_upper)
               AND 'Infinity'::float8 <> ALL (packed_upper)
               AND '-Infinity'::float8 <> ALL (packed_upper)),
    -- Ledoit-Wolf states its shrinkage intensity; EWMA has none.
    CONSTRAINT ck_asset_class_covariance_lw_shrinkage
        CHECK ((method = 'lw') = (shrinkage IS NOT NULL))
);

CREATE INDEX ix_asset_class_covariance_run ON forecast.asset_class_covariance (run_id);

COMMENT ON TABLE forecast.asset_class_covariance IS
    'The asset-class covariance for the CMAs. Grain: (model_id, series_id, origin_date): '
    'one row per method and month-end, the matrix packed, as factor.factor_covariance '
    'is. Holds the designated run''s rows only. A matrix that is not positive '
    'semi-definite is refused by norn, never repaired (ADR 0037 §5).';
COMMENT ON COLUMN forecast.asset_class_covariance.model_id IS 'The model version (us_cma_v1).';
COMMENT ON COLUMN forecast.asset_class_covariance.series_id IS 'The method''s series: ac_cov_ewma, or ac_cov_lw (its benchmark).';
COMMENT ON COLUMN forecast.asset_class_covariance.method IS 'lw | ewma; held equal to the series'' method.';
COMMENT ON COLUMN forecast.asset_class_covariance.origin_date IS 'The origin, a month-end session.';
COMMENT ON COLUMN forecast.asset_class_covariance.n_classes IS 'The matrix''s dimension: the classes present at the origin.';
COMMENT ON COLUMN forecast.asset_class_covariance.classes IS
    'asset_class_ids in matrix order: only the classes present at the origin.';
COMMENT ON COLUMN forecast.asset_class_covariance.packed_upper IS
    'The upper triangle, row-major, in classes order: (0,0), (0,1) ... (0,n-1), (1,1) ... '
    'Covariance of monthly log total returns; a reader annualizes by x12.';
COMMENT ON COLUMN forecast.asset_class_covariance.n_months IS 'The common window, in months.';
COMMENT ON COLUMN forecast.asset_class_covariance.shrinkage IS 'Ledoit-Wolf''s shrinkage intensity, 0 to 1. NULL exactly for EWMA.';
COMMENT ON COLUMN forecast.asset_class_covariance.psd_min_eig IS
    'The smallest eigenvalue, as norn computed it; the loader re-checks it '
    '(forecast_covariance_psd).';
COMMENT ON COLUMN forecast.asset_class_covariance.run_id IS 'The run that produced the row.';
COMMENT ON COLUMN forecast.asset_class_covariance.provenance IS 'live | backfilled: the run''s for this origin.';

-- ===========================================================================
-- Scoring
-- ===========================================================================

-- ---------------------------------------------------------------------------
-- forecast.aggregate_target
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.aggregate_target (
    level                TEXT    NOT NULL
                         CONSTRAINT ck_aggregate_target_level CHECK (level IN ('aggregate', 'asset_class')),
    entity_id            BIGINT  NOT NULL,
    origin_date          DATE    NOT NULL,
    horizon_sessions     INTEGER NOT NULL
                         CONSTRAINT ck_aggregate_target_horizon CHECK (horizon_sessions > 0),
    matured_on           DATE    NOT NULL,
    realized_log_return  DOUBLE PRECISION
                         CONSTRAINT ck_aggregate_target_return_finite
                         CHECK (realized_log_return > '-Infinity'::float8
                                AND realized_log_return < 'Infinity'::float8),
    realized_variance    DOUBLE PRECISION
                         CONSTRAINT ck_aggregate_target_variance
                         CHECK (realized_variance >= 0 AND realized_variance < 'Infinity'::float8),
    pending              BOOLEAN NOT NULL,
    pending_reason       TEXT
                         CONSTRAINT ck_aggregate_target_pending_reason CHECK (pending_reason IN
                             ('member_pending', 'delisting_return_not_loaded')),
    n_members            INTEGER
                         CONSTRAINT ck_aggregate_target_members CHECK (n_members >= 0),
    n_members_pending    INTEGER
                         CONSTRAINT ck_aggregate_target_members_pending
                         CHECK (n_members_pending >= 0 AND n_members_pending <= n_members),
    run_id               UUID    NOT NULL REFERENCES forecast.run (run_id),
    PRIMARY KEY (level, entity_id, origin_date, horizon_sessions),
    -- The target covers sessions t+1 ... t+h: it matures after its origin.
    CONSTRAINT ck_aggregate_target_matured CHECK (matured_on > origin_date),
    -- Pending is exactly the absence of a value, with its reason (ADR 0040 §8).
    CONSTRAINT ck_aggregate_target_pending
        CHECK (pending = (realized_log_return IS NULL)
               AND pending = (realized_variance IS NULL)
               AND pending = (pending_reason IS NOT NULL)),
    -- Member counts are an aggregate's.
    CONSTRAINT ck_aggregate_target_members_level
        CHECK (level = 'aggregate' OR (n_members IS NULL AND n_members_pending IS NULL))
);

CREATE INDEX ix_aggregate_target_run ON forecast.aggregate_target (run_id);

COMMENT ON TABLE forecast.aggregate_target IS
    'Realized targets of aggregates and asset classes, written at maturity and never '
    'read before it (ADR 0040 §7). Model-independent. Grain: (level, entity_id, '
    'origin_date, horizon_sessions). A later run''s row replaces an earlier one: a '
    'pending target is replaced by its scored row.';
COMMENT ON COLUMN forecast.aggregate_target.level IS 'aggregate | asset_class.';
COMMENT ON COLUMN forecast.aggregate_target.entity_id IS 'The aggregate_id or asset_class_id, by level.';
COMMENT ON COLUMN forecast.aggregate_target.origin_date IS 'The origin of the forecasts this target scores.';
COMMENT ON COLUMN forecast.aggregate_target.horizon_sessions IS 'The horizon, in sessions.';
COMMENT ON COLUMN forecast.aggregate_target.matured_on IS 'Session t+h: the target is computed only once its price load is complete.';
COMMENT ON COLUMN forecast.aggregate_target.realized_log_return IS 'The log total return over sessions t+1 ... t+h. NULL exactly while pending.';
COMMENT ON COLUMN forecast.aggregate_target.realized_variance IS
    'The sum of squared daily log returns over t+1 ... t+h. NULL exactly while pending.';
COMMENT ON COLUMN forecast.aggregate_target.pending IS
    'True while a value waits on a delisting return (ADR 0040 §8): neither scored nor dropped.';
COMMENT ON COLUMN forecast.aggregate_target.pending_reason IS
    'member_pending (an aggregate with a pending member) | delisting_return_not_loaded. '
    'NULL exactly when not pending.';
COMMENT ON COLUMN forecast.aggregate_target.n_members IS 'Members over the window. Aggregates only.';
COMMENT ON COLUMN forecast.aggregate_target.n_members_pending IS 'Members whose target is pending. Aggregates only.';
COMMENT ON COLUMN forecast.aggregate_target.run_id IS 'The run that produced the row.';

-- ---------------------------------------------------------------------------
-- forecast.pending_target
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.pending_target (
    security_id       BIGINT  NOT NULL REFERENCES core.security (security_id),
    origin_date       DATE    NOT NULL,
    horizon_sessions  INTEGER NOT NULL
                      CONSTRAINT ck_pending_target_horizon CHECK (horizon_sessions > 0),
    delisting_date    DATE    NOT NULL,
    reason            TEXT    NOT NULL
                      CONSTRAINT ck_pending_target_reason CHECK (reason IN
                          ('delisting_return_not_loaded')),
    run_id            UUID    NOT NULL REFERENCES forecast.run (run_id),
    resolved_run_id   UUID    REFERENCES forecast.run (run_id),
    resolved_at       TIMESTAMPTZ,
    PRIMARY KEY (security_id, origin_date, horizon_sessions),
    CONSTRAINT ck_pending_target_resolved
        CHECK ((resolved_run_id IS NULL) = (resolved_at IS NULL))
);

CREATE INDEX ix_pending_target_open
    ON forecast.pending_target (delisting_date) WHERE resolved_run_id IS NULL;
CREATE INDEX ix_pending_target_run ON forecast.pending_target (run_id);

COMMENT ON TABLE forecast.pending_target IS
    'The register of pending security targets, so SQL, `fafnir forecast status` and the '
    'nightly plan see them without opening Parquet. Grain: (security_id, origin_date, '
    'horizon_sessions). A target waits here until fu''s imputed delisting return is '
    'loaded; it is then scored by a rescoring run and marked resolved (ADR 0040 §8).';
COMMENT ON COLUMN forecast.pending_target.security_id IS 'The security whose target is pending.';
COMMENT ON COLUMN forecast.pending_target.origin_date IS 'The origin of the forecasts the target scores.';
COMMENT ON COLUMN forecast.pending_target.horizon_sessions IS 'The horizon, in sessions.';
COMMENT ON COLUMN forecast.pending_target.delisting_date IS 'The security''s last bar inside the window.';
COMMENT ON COLUMN forecast.pending_target.reason IS 'delisting_return_not_loaded: fu''s run for the delisting session is not loaded.';
COMMENT ON COLUMN forecast.pending_target.run_id IS 'The run that wrote the target pending.';
COMMENT ON COLUMN forecast.pending_target.resolved_run_id IS 'The rescoring run that scored it. NULL: still pending.';
COMMENT ON COLUMN forecast.pending_target.resolved_at IS 'When it was resolved. Set exactly with resolved_run_id.';

-- ---------------------------------------------------------------------------
-- forecast.accuracy
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.accuracy (
    accuracy_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    model_id          BIGINT  NOT NULL REFERENCES forecast.model_def (model_id),
    series_id         BIGINT  NOT NULL REFERENCES forecast.series_def (series_id),
    horizon_sessions  INTEGER NOT NULL
                      CONSTRAINT ck_accuracy_horizon CHECK (horizon_sessions > 0),
    level             TEXT    NOT NULL
                      CONSTRAINT ck_accuracy_level CHECK (level IN
                          ('security', 'aggregate', 'asset_class', 'factor')),
    entity_id         BIGINT,
    slice             TEXT    NOT NULL DEFAULT 'all'
                      CONSTRAINT ck_accuracy_slice CHECK (slice ~ '^[a-z][a-z0-9_]{0,62}$'),
    origin_month      DATE    NOT NULL
                      CONSTRAINT ck_accuracy_origin_month
                      CHECK (origin_month = date_trunc('month', origin_month)::date),
    measure           TEXT    NOT NULL
                      CONSTRAINT ck_accuracy_measure CHECK (measure ~ '^[a-z][a-z0-9_]{0,62}$'),
    provenance        TEXT    NOT NULL
                      CONSTRAINT ck_accuracy_provenance CHECK (provenance IN
                          ('live', 'backfilled', 'any')),
    value             DOUBLE PRECISION
                      CONSTRAINT ck_accuracy_value_finite
                      CHECK (value > '-Infinity'::float8 AND value < 'Infinity'::float8),
    n                 INTEGER NOT NULL CONSTRAINT ck_accuracy_n CHECK (n >= 0),
    n_pending         INTEGER NOT NULL CONSTRAINT ck_accuracy_n_pending CHECK (n_pending >= 0),
    n_refused         INTEGER NOT NULL CONSTRAINT ck_accuracy_n_refused CHECK (n_refused >= 0),
    n_flagged_input   INTEGER NOT NULL
                      CONSTRAINT ck_accuracy_n_flagged CHECK (n_flagged_input BETWEEN 0 AND n),
    complete_through  DATE    NOT NULL,
    run_id            UUID    NOT NULL REFERENCES forecast.run (run_id),
    computed_at       TIMESTAMPTZ NOT NULL,
    -- entity_id NULL is pooled over the level: an optional key part, so NULLs count
    -- as equal (0047, 0049).
    CONSTRAINT ux_accuracy UNIQUE NULLS NOT DISTINCT
        (model_id, series_id, horizon_sessions, level, entity_id, slice, origin_month,
         measure, provenance)
);

CREATE INDEX ix_accuracy_run ON forecast.accuracy (run_id);

COMMENT ON TABLE forecast.accuracy IS
    'Accuracy aggregates (RV3). Grain: accuracy_id; natural key (model_id, series_id, '
    'horizon_sessions, level, entity_id, slice, origin_month, measure, provenance), '
    'entity_id NULL meaning pooled. Current values: a recomputation replaces the row. '
    'Live and backfilled are kept apart, always (ADR 0040 §6). Never a loss per forecast '
    '(norn ADR 0007).';
COMMENT ON COLUMN forecast.accuracy.accuracy_id IS 'A surrogate: the natural key has an optional part.';
COMMENT ON COLUMN forecast.accuracy.model_id IS 'The model version.';
COMMENT ON COLUMN forecast.accuracy.series_id IS 'The series scored.';
COMMENT ON COLUMN forecast.accuracy.horizon_sessions IS 'The horizon scored, in sessions.';
COMMENT ON COLUMN forecast.accuracy.level IS 'security | aggregate | asset_class | factor.';
COMMENT ON COLUMN forecast.accuracy.entity_id IS 'The aggregate, class or factor. NULL: pooled over the level (always so for securities).';
COMMENT ON COLUMN forecast.accuracy.slice IS
    'all | input_clean | input_flagged | common | etf | fund | size_1 ... size_5: the '
    'subset scored.';
COMMENT ON COLUMN forecast.accuracy.origin_month IS 'The month of the origins scored: its first day.';
COMMENT ON COLUMN forecast.accuracy.measure IS
    'qlike, mse_var, mz_alpha, mz_beta, mz_r2, var_hit_rate, kupiec_p, christoffersen_p, '
    'oos_r2, rank_ic, dm_stat_vs_benchmark, dm_p_vs_benchmark ... (norn ADR 0007).';
COMMENT ON COLUMN forecast.accuracy.provenance IS 'live | backfilled | any: the forecasts scored.';
COMMENT ON COLUMN forecast.accuracy.value IS 'The measure. NULL where it is undefined for the slice; never NaN.';
COMMENT ON COLUMN forecast.accuracy.n IS 'Forecast-target pairs scored.';
COMMENT ON COLUMN forecast.accuracy.n_pending IS 'Targets pending in the month: stated in every accuracy report.';
COMMENT ON COLUMN forecast.accuracy.n_refused IS 'Uncovered securities whose targets were refused (ADR 0040 §8): counted, never imputed.';
COMMENT ON COLUMN forecast.accuracy.n_flagged_input IS 'Pairs whose forecast carried input_dq.';
COMMENT ON COLUMN forecast.accuracy.complete_through IS
    'The last maturity date the value includes; the as-of read keeps the row only when '
    'it is on or before the as-of date.';
COMMENT ON COLUMN forecast.accuracy.run_id IS 'The run that produced the row.';
COMMENT ON COLUMN forecast.accuracy.computed_at IS 'When norn computed the value.';

-- ---------------------------------------------------------------------------
-- forecast.diagnostic
-- ---------------------------------------------------------------------------
CREATE TABLE forecast.diagnostic (
    diagnostic_id  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id         UUID    NOT NULL REFERENCES forecast.run (run_id),
    model_id       BIGINT  REFERENCES forecast.model_def (model_id),
    series_id      BIGINT  REFERENCES forecast.series_def (series_id),
    origin_date    DATE,
    scope          TEXT    NOT NULL
                   CONSTRAINT ck_diagnostic_scope CHECK (scope IN ('fit', 'evaluation', 'output')),
    name           TEXT    NOT NULL
                   CONSTRAINT ck_diagnostic_name CHECK (name ~ '^[a-z][a-z0-9_]{0,62}$'),
    level          TEXT
                   CONSTRAINT ck_diagnostic_level CHECK (level IN
                       ('security', 'aggregate', 'asset_class', 'factor')),
    entity_id      BIGINT,
    value          DOUBLE PRECISION
                   CONSTRAINT ck_diagnostic_value_finite
                   CHECK (value > '-Infinity'::float8 AND value < 'Infinity'::float8),
    threshold      DOUBLE PRECISION
                   CONSTRAINT ck_diagnostic_threshold_finite
                   CHECK (threshold > '-Infinity'::float8 AND threshold < 'Infinity'::float8),
    breached       BOOLEAN NOT NULL DEFAULT false,
    -- An entity is an entity of a level.
    CONSTRAINT ck_diagnostic_entity CHECK (entity_id IS NULL OR level IS NOT NULL),
    -- Several key parts are optional (a whole-run statistic has no origin, a
    -- model-wide one no level), so the key treats NULLs as equal, beside a surrogate.
    CONSTRAINT ux_diagnostic UNIQUE NULLS NOT DISTINCT
        (run_id, model_id, series_id, origin_date, scope, name, level, entity_id)
);

CREATE INDEX ix_diagnostic_model_date ON forecast.diagnostic (model_id, origin_date);
CREATE INDEX ix_diagnostic_breached ON forecast.diagnostic (run_id) WHERE breached;

COMMENT ON TABLE forecast.diagnostic IS
    'Fit, evaluation and output diagnostics, as factor.diagnostic. Grain: diagnostic_id; '
    'natural key (run_id, model_id, series_id, origin_date, scope, name, level, '
    'entity_id), the optional parts NULL where the statistic has none. Kept per run, so '
    'a superseded run''s diagnostics stay readable.';
COMMENT ON COLUMN forecast.diagnostic.diagnostic_id IS 'A surrogate: the natural key has optional parts.';
COMMENT ON COLUMN forecast.diagnostic.run_id IS 'The run that produced the statistic.';
COMMENT ON COLUMN forecast.diagnostic.model_id IS 'The model version. NULL where the statistic has none.';
COMMENT ON COLUMN forecast.diagnostic.series_id IS 'The series. NULL where the statistic has none.';
COMMENT ON COLUMN forecast.diagnostic.origin_date IS 'The origin. NULL: a whole-run statistic.';
COMMENT ON COLUMN forecast.diagnostic.scope IS
    'fit (model fit) | evaluation (forecast evaluation) | output (properties of the '
    'outputs: refusal counts, the reverse-optimization cross-check).';
COMMENT ON COLUMN forecast.diagnostic.name IS
    'The statistic: ljung_box_sq_p, sign_bias_p, nonconverged_share, fallback_share, '
    'reverse_opt_gap ...';
COMMENT ON COLUMN forecast.diagnostic.level IS 'security | aggregate | asset_class | factor. NULL: model-wide.';
COMMENT ON COLUMN forecast.diagnostic.entity_id IS 'The entity of the level. NULL: pooled over it, or model-wide.';
COMMENT ON COLUMN forecast.diagnostic.value IS 'Its value. NULL: not computable for this key; never NaN.';
COMMENT ON COLUMN forecast.diagnostic.threshold IS
    'The alert threshold it was judged against, from norn''s diagnostics configuration '
    '(outside the model hash). NULL: none.';
COMMENT ON COLUMN forecast.diagnostic.breached IS 'True when value crossed threshold; what the morning report reads.';

-- ===========================================================================
-- The mart read seam (ADR 0009). Definer rights; never security_invoker.
-- ===========================================================================
CREATE VIEW mart.v_forecast_model AS
SELECT m.model_id, m.name AS model_name, m.version AS model_version, m.model_family,
       m.status AS model_status, m.config_hash, m.start_date, m.config,
       m.published_at, m.promoted_at,
       ms.position, s.series_id, s.code AS series_code, s.name AS series_name,
       s.target, s.level, s.method, s.unit, s.horizons, s.stored_horizons, s.cadence,
       ms.role, ms.definition_version, s.status AS series_status
  FROM forecast.model_def m
  LEFT JOIN forecast.model_series ms ON ms.model_id = m.model_id
  LEFT JOIN forecast.series_def s ON s.series_id = ms.series_id;

COMMENT ON VIEW mart.v_forecast_model IS
    'Forecast model versions with their series: one row per model version and series, '
    'in position order (a version with no series yet is one row of NULLs). config is in '
    'it: duk derives horizons from its cap-and-blend constants (ADR 0044).';

CREATE VIEW mart.v_forecast_series AS
SELECT s.series_id, s.code, s.name, s.description, s.target, s.level, s.method,
       s.unit, s.horizons, s.stored_horizons, s.cadence, s.definition_ref,
       s.definition_version, s.inputs, s.min_history_sessions,
       s.benchmark_series_id, b.code AS benchmark_code, s.fu_model_ref,
       s.first_origin, s.status, s.created_at, s.updated_at, s.retired_at
  FROM forecast.series_def s
  LEFT JOIN forecast.series_def b ON b.series_id = s.benchmark_series_id;

COMMENT ON VIEW mart.v_forecast_series IS
    'The series library, one row per series, with its benchmark''s code.';

CREATE VIEW mart.v_forecast_aggregate_def AS
SELECT aggregate_id, code, name, kind, universe, weighting, definition,
       definition_version, first_date, status, gate, created_at, updated_at
  FROM forecast.aggregate_def;

COMMENT ON VIEW mart.v_forecast_aggregate_def IS
    'The aggregates norn forecasts, one row per aggregate.';

CREATE VIEW mart.v_forecast_asset_class_def AS
SELECT a.asset_class_id, a.code, a.name, a.construction, a.proxy_aggregate_id,
       g.code AS proxy_aggregate_code, a.proxy_security_id,
       sec.primary_symbol AS proxy_symbol, a.curve_series, a.duration_bucket,
       a.inception_date, a.first_origin, a.gap_note, a.status, a.created_at,
       a.updated_at
  FROM forecast.asset_class_def a
  LEFT JOIN forecast.aggregate_def g ON g.aggregate_id = a.proxy_aggregate_id
  LEFT JOIN core.security sec ON sec.security_id = a.proxy_security_id;

COMMENT ON VIEW mart.v_forecast_asset_class_def IS
    'The CMA asset classes, one row per class, with the proxy aggregate''s code and the '
    'proxy ETF''s current symbol (core.security.primary_symbol: a label, not an '
    'identifier; proxy_security_id is the identity).';

CREATE VIEW mart.v_forecast_run AS
SELECT r.run_id, r.model_id, m.name AS model_name, m.version AS model_version,
       r.run_type, r.claimed_provenance, r.provenance, r.date_from, r.date_to,
       r.norn_version, r.norn_git_sha, r.arch_version, r.config_hash, r.row_counts,
       r.status, r.started_at, r.finished_at, r.loaded_at, r.superseded_at
  FROM forecast.run r
  LEFT JOIN forecast.model_def m ON m.model_id = r.model_id;

COMMENT ON VIEW mart.v_forecast_run IS
    'Promoted forecast runs, without the manifest, the input lineage, the host, the '
    'manifest''s checksum or the load id (those are the operations tier''s, in '
    'forecast.run).';

CREATE VIEW mart.v_forecast_designated_run AS
SELECT d.model_id, m.name AS model_name, m.version AS model_version, d.origin_date,
       d.run_id, d.provenance, d.designated_at, d.replaced_run_id, d.reason
  FROM forecast.designated_run d
  LEFT JOIN forecast.model_def m ON m.model_id = d.model_id;

COMMENT ON VIEW mart.v_forecast_designated_run IS
    'The designated run per model version and origin (model_id NULL: the realized '
    'set), with the provenance a reader reports. A reader of the store keeps only rows '
    'whose run_id is the one named here for their origin (ADR 0040 §4).';

CREATE VIEW mart.v_forecast_partition AS
SELECT p.partition_id, p.run_id, p.dataset, p.model_id, p.year, p.path, p.sha256,
       p.row_count, p.date_from, p.date_to, p.columns
  FROM forecast.partition p
 WHERE p.is_current AND p.removed_at IS NULL;

COMMENT ON VIEW mart.v_forecast_partition IS
    'The forecast store''s current Parquet files: what duk opens. Paths are relative to '
    'the store. Which run is designated for an origin is mart.v_forecast_designated_run.';

CREATE VIEW mart.v_forecast_param AS
SELECT p.param_id, p.model_id, m.name AS model_name, m.version AS model_version,
       p.series_id, s.code AS series_code, p.level, p.entity_id,
       COALESCE(g.code, a.code) AS entity_code, p.refit_date, p.training_start,
       p.training_end, p.n_obs, p.params, p.loglik, p.converged, p.fallback_reason,
       p.run_id
  FROM forecast.param p
  JOIN forecast.model_def m ON m.model_id = p.model_id
  JOIN forecast.series_def s ON s.series_id = p.series_id
  LEFT JOIN forecast.aggregate_def g
         ON p.level = 'aggregate' AND g.aggregate_id = p.entity_id
  LEFT JOIN forecast.asset_class_def a
         ON p.level = 'asset_class' AND a.asset_class_id = p.entity_id;

COMMENT ON VIEW mart.v_forecast_param IS
    'Fitted parameters of aggregates and asset classes per model version, series, '
    'entity and refit, with the codes joined (entity_code NULL for the reserved factor '
    'level).';

CREATE VIEW mart.v_forecast_aggregate_state AS
SELECT x.model_id, m.name AS model_name, m.version AS model_version, x.series_id,
       s.code AS series_code, x.level, x.entity_id,
       COALESCE(g.code, a.code) AS entity_code, x.origin_date, x.var_h1, x.param_id,
       x.input_dq, x.flags, x.run_id, x.provenance
  FROM forecast.aggregate_state x
  JOIN forecast.model_def m ON m.model_id = x.model_id
  JOIN forecast.series_def s ON s.series_id = x.series_id
  LEFT JOIN forecast.aggregate_def g
         ON x.level = 'aggregate' AND g.aggregate_id = x.entity_id
  LEFT JOIN forecast.asset_class_def a
         ON x.level = 'asset_class' AND a.asset_class_id = x.entity_id;

COMMENT ON VIEW mart.v_forecast_aggregate_state IS
    'Daily next-session variance of aggregates and asset classes, with model, series '
    'and entity codes. Every derivable horizon comes from it (ADR 0038 §3).';

CREATE VIEW mart.v_forecast_aggregate_forecast AS
SELECT x.model_id, m.name AS model_name, m.version AS model_version, x.series_id,
       s.code AS series_code, x.level, x.entity_id,
       COALESCE(g.code, a.code) AS entity_code, x.origin_date, x.horizon_sessions,
       x.variance, x.long_run_variance, x.blend_weight, x.input_dq, x.flags, x.run_id,
       x.provenance
  FROM forecast.aggregate_forecast x
  JOIN forecast.model_def m ON m.model_id = x.model_id
  JOIN forecast.series_def s ON s.series_id = x.series_id
  LEFT JOIN forecast.aggregate_def g
         ON x.level = 'aggregate' AND g.aggregate_id = x.entity_id
  LEFT JOIN forecast.asset_class_def a
         ON x.level = 'asset_class' AND a.asset_class_id = x.entity_id;

COMMENT ON VIEW mart.v_forecast_aggregate_forecast IS
    'Stored month-end horizons of aggregates and asset classes, with model, series and '
    'entity codes. variance is cumulative over the horizon.';

CREATE VIEW mart.v_forecast_cma AS
SELECT c.model_id, m.name AS model_name, m.version AS model_version, c.series_id,
       s.code AS series_code, c.asset_class_id, a.code AS asset_class_code,
       c.origin_date, c.horizon_sessions, c.statistic, c.value, c.assumptions,
       a.gap_note, c.run_id, c.provenance
  FROM forecast.cma c
  JOIN forecast.model_def m ON m.model_id = c.model_id
  JOIN forecast.series_def s ON s.series_id = c.series_id
  JOIN forecast.asset_class_def a ON a.asset_class_id = c.asset_class_id;

COMMENT ON VIEW mart.v_forecast_cma IS
    'Capital market assumptions per model version, class, origin, horizon and statistic, '
    'with the class''s code and gap_note (what is absent and why, printed with every '
    'CMA table).';

CREATE VIEW mart.v_forecast_asset_class_covariance AS
SELECT c.model_id, m.name AS model_name, m.version AS model_version, c.series_id,
       s.code AS series_code, c.method, c.origin_date, c.n_classes, c.classes,
       ARRAY(SELECT a.code
               FROM unnest(c.classes) WITH ORDINALITY AS u (asset_class_id, ord)
               JOIN forecast.asset_class_def a ON a.asset_class_id = u.asset_class_id
              ORDER BY u.ord) AS class_codes,
       c.packed_upper, c.n_months, c.shrinkage, c.psd_min_eig, c.run_id, c.provenance
  FROM forecast.asset_class_covariance c
  JOIN forecast.model_def m ON m.model_id = c.model_id
  JOIN forecast.series_def s ON s.series_id = c.series_id;

COMMENT ON VIEW mart.v_forecast_asset_class_covariance IS
    'The asset-class covariance per model version, method and month-end: the upper '
    'triangle, row-major, in classes order, with the classes also as codes '
    '(class_codes). Monthly; a reader annualizes by x12.';

CREATE VIEW mart.v_forecast_aggregate_target AS
SELECT t.level, t.entity_id, COALESCE(g.code, a.code) AS entity_code, t.origin_date,
       t.horizon_sessions, t.matured_on, t.realized_log_return, t.realized_variance,
       t.pending, t.pending_reason, t.n_members, t.n_members_pending, t.run_id
  FROM forecast.aggregate_target t
  LEFT JOIN forecast.aggregate_def g
         ON t.level = 'aggregate' AND g.aggregate_id = t.entity_id
  LEFT JOIN forecast.asset_class_def a
         ON t.level = 'asset_class' AND a.asset_class_id = t.entity_id;

COMMENT ON VIEW mart.v_forecast_aggregate_target IS
    'Realized targets of aggregates and asset classes, with the entity''s code. A pending '
    'target reads as pending, with NULL values: never a zero.';

CREATE VIEW mart.v_forecast_pending_target AS
SELECT security_id, origin_date, horizon_sessions, delisting_date, reason, run_id,
       resolved_run_id, resolved_at
  FROM forecast.pending_target;

COMMENT ON VIEW mart.v_forecast_pending_target IS
    'Security targets waiting on a delisting return (and, once resolved, the run that '
    'scored them).';

CREATE VIEW mart.v_forecast_accuracy AS
SELECT x.accuracy_id, x.model_id, m.name AS model_name, m.version AS model_version,
       x.series_id, s.code AS series_code, x.horizon_sessions, x.level, x.entity_id,
       COALESCE(g.code, a.code) AS entity_code, x.slice, x.origin_month, x.measure,
       x.provenance, x.value, x.n, x.n_pending, x.n_refused, x.n_flagged_input,
       x.complete_through, x.run_id, x.computed_at
  FROM forecast.accuracy x
  JOIN forecast.model_def m ON m.model_id = x.model_id
  JOIN forecast.series_def s ON s.series_id = x.series_id
  LEFT JOIN forecast.aggregate_def g
         ON x.level = 'aggregate' AND g.aggregate_id = x.entity_id
  LEFT JOIN forecast.asset_class_def a
         ON x.level = 'asset_class' AND a.asset_class_id = x.entity_id;

COMMENT ON VIEW mart.v_forecast_accuracy IS
    'Accuracy aggregates with model, series and entity codes. Live and backfilled are '
    'separate rows; n_pending and n_refused are stated with every value.';

CREATE VIEW mart.v_forecast_diagnostic AS
SELECT d.diagnostic_id, d.run_id, d.model_id, m.name AS model_name,
       m.version AS model_version, d.series_id, s.code AS series_code, d.origin_date,
       d.scope, d.name, d.level, d.entity_id, COALESCE(g.code, a.code) AS entity_code,
       d.value, d.threshold, d.breached
  FROM forecast.diagnostic d
  LEFT JOIN forecast.model_def m ON m.model_id = d.model_id
  LEFT JOIN forecast.series_def s ON s.series_id = d.series_id
  LEFT JOIN forecast.aggregate_def g
         ON d.level = 'aggregate' AND g.aggregate_id = d.entity_id
  LEFT JOIN forecast.asset_class_def a
         ON d.level = 'asset_class' AND a.asset_class_id = d.entity_id;

COMMENT ON VIEW mart.v_forecast_diagnostic IS
    'Diagnostics per run, with the model, series and entity named.';

-- mart's default privileges (0001, 0021) already give the read roles SELECT on a
-- new view; stated here so the grant is in the migration that adds the view.
GRANT SELECT ON mart.v_forecast_model, mart.v_forecast_series,
                mart.v_forecast_aggregate_def, mart.v_forecast_asset_class_def,
                mart.v_forecast_run, mart.v_forecast_designated_run,
                mart.v_forecast_partition, mart.v_forecast_param,
                mart.v_forecast_aggregate_state, mart.v_forecast_aggregate_forecast,
                mart.v_forecast_cma, mart.v_forecast_asset_class_covariance,
                mart.v_forecast_aggregate_target, mart.v_forecast_pending_target,
                mart.v_forecast_accuracy, mart.v_forecast_diagnostic
    TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
