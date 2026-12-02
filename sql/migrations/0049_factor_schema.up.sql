-- 0049_factor_schema.up.sql
-- The factor schema: the registry, the run record and the small results of the
-- factor model (ADR 0023, ADR 0024, ADR 0026; milestone M2 of
-- doc/plans/factor-platform-roadmap.md). Requirements R2, R3, R4, R6, R9.
--
-- `fu` computes a Barra-style cross-sectional factor model from the warehouse and
-- hands fafnir a run artifact; `fafnir factor load` (M6) promotes it. This
-- migration creates what that load writes into, and nothing writes it yet:
--
--   factor.factor_def        the factor library: one row per factor
--   factor.model_def         one row per model version, immutable once published
--   factor.model_factor      a model version's factors, in column order
--   factor.run               one row per promoted run: code, config, inputs, manifest
--   factor.current_run       which run is current, per model and session
--   factor.partition         the register of Parquet files in the factor store
--   factor.factor_return     factor returns per model, factor and session
--   factor.regression_stat   the cross-sectional regression's statistics per session
--   factor.factor_covariance the factor covariance matrix per session, packed
--   factor.index_def         factor-mimicking index definitions
--   factor.index_level       their levels per session
--   factor.diagnostic        summary diagnostics per run
--
-- Security-level data (descriptors, exposures, specific returns and risk) is NOT
-- here. It lives in Parquet files under `[factor] store_dir`, and
-- factor.partition is their register (ADR 0024 §2).
--
-- Model outputs are DOUBLE PRECISION: they are estimates, not money (ADR 0024 §1;
-- the fundamental panel's ratios are the precedent).
--
-- Which run is current, without an extension
-- ------------------------------------------
-- The roadmap sketched factor.current_run as (model_id, date_from, date_to,
-- run_id) with an exclusion constraint forbidding overlapping ranges. On mixed
-- columns that needs btree_gist, and this warehouse runs no extension but
-- plpgsql and pg_stat_statements (ADR 0003): adding one is an operator step on
-- every host and a decision of its own. So the grain is the session instead: one
-- row per model and trade_date, and UNIQUE on the pair is the whole constraint.
-- Two runs cannot both be current for a session, with no trigger and no locking
-- to get wrong. It costs about 7,000 small rows per model version, and "which run
-- is current for model M on date D" is a key lookup. model_id NULL is the
-- model-independent descriptor set (UNIQUE NULLS NOT DISTINCT, as 0047 uses).
--
-- A published model version does not change (ADR 0026 §5)
-- --------------------------------------------------------
-- factor.model_def's definition columns and its factor.model_factor rows are
-- frozen by trigger once the version leaves `draft`. `fafnir factor registry sync`
-- refuses first, with a message; the triggers are for whatever does not go through
-- it. model_factor.definition_version records the factor definition the version
-- was published with, because factor_def carries only the library's current one.
--
-- Privileges
-- ----------
-- 0001's default privileges are per schema, so a new schema starts with none.
--   fafnir_ingest  USAGE; SELECT, INSERT, UPDATE, DELETE on the tables. No CREATE:
--                  the loader stages in temporary tables.
--   fafnir_ops     USAGE; SELECT (the operations tier reads the record, 0021).
--   fafnir_read,   nothing in `factor`. Readers get the mart.v_factor_* views
--   fafnir_app     below (ADR 0009: mart is the read seam, and a new mart view is
--                  a deliberate grant). The views have definer rights. Do NOT set
--                  security_invoker on them: a mart-only role has no USAGE on
--                  `factor`, and the view is how it reads.
-- mart.v_factor_run leaves out the manifest, the input lineage and the host: they
-- name relations, load ids and a machine, which is the operations tier's to read.

BEGIN;

CREATE SCHEMA IF NOT EXISTS factor;
COMMENT ON SCHEMA factor IS
    'The factor model''s registry, run record and small results (ADR 0024). '
    'Security-level panels are Parquet files registered in factor.partition. '
    'Written by fafnir factor load; read through mart.v_factor_*.';

GRANT USAGE ON SCHEMA factor TO fafnir_ingest, fafnir_ops;

ALTER DEFAULT PRIVILEGES IN SCHEMA factor
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO fafnir_ingest;
ALTER DEFAULT PRIVILEGES IN SCHEMA factor
    GRANT USAGE, SELECT ON SEQUENCES TO fafnir_ingest;
ALTER DEFAULT PRIVILEGES IN SCHEMA factor
    GRANT SELECT ON TABLES TO fafnir_ops;

-- ---------------------------------------------------------------------------
-- factor.factor_def
-- ---------------------------------------------------------------------------
CREATE TABLE factor.factor_def (
    factor_id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code                 TEXT        NOT NULL
                         CONSTRAINT ck_factor_def_code CHECK (code ~ '^[a-z][a-z0-9_]{0,62}$'),
    name                 TEXT        NOT NULL,
    description          TEXT        NOT NULL DEFAULT '',
    factor_family        TEXT        NOT NULL
                         CONSTRAINT ck_factor_def_family CHECK (factor_family IN
                             ('market', 'industry', 'style', 'technical', 'fundamental',
                              'statistical')),
    definition_ref       TEXT        NOT NULL DEFAULT '',
    definition_version   TEXT        NOT NULL DEFAULT '',
    inputs               JSONB       NOT NULL DEFAULT '{}'::jsonb,
    lookback_sessions    INTEGER
                         CONSTRAINT ck_factor_def_lookback CHECK (lookback_sessions >= 0),
    first_observed_date  DATE,
    status               TEXT        NOT NULL DEFAULT 'research'
                         CONSTRAINT ck_factor_def_status CHECK (status IN
                             ('research', 'candidate', 'active', 'deprecated', 'retired')),
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    retired_at           TIMESTAMPTZ,
    CONSTRAINT ux_factor_def_code UNIQUE (code)
);

COMMENT ON TABLE factor.factor_def IS
    'The factor library. Grain: factor_id (one row per factor; code is its name). '
    'Adding a factor is a row here, never DDL (R9). Written by '
    '`fafnir factor registry sync` from the file fu exports.';
COMMENT ON COLUMN factor.factor_def.code IS
    'The factor''s stable name: size, momentum_12_1, ind_banks, market. Lower case, '
    'digits and underscores. Never reused for a different factor.';
COMMENT ON COLUMN factor.factor_def.name IS 'Display name.';
COMMENT ON COLUMN factor.factor_def.description IS 'What the factor measures, in a sentence or two.';
COMMENT ON COLUMN factor.factor_def.factor_family IS
    'market | industry | style | technical | fundamental | statistical. A kind of '
    'factor, not a model family (factor.model_def.model_family).';
COMMENT ON COLUMN factor.factor_def.definition_ref IS
    'Where the implementation lives: the fu module path.';
COMMENT ON COLUMN factor.factor_def.definition_version IS
    'The library''s current version of the definition. The version a model was '
    'published with is factor.model_factor.definition_version.';
COMMENT ON COLUMN factor.factor_def.inputs IS
    'The bulk reads and line items the definition depends on, as fu declares them.';
COMMENT ON COLUMN factor.factor_def.lookback_sessions IS
    'Sessions of history the definition needs before its first value. NULL: none stated.';
COMMENT ON COLUMN factor.factor_def.first_observed_date IS
    'The first date the factor is fully observed, not imputed. NULL until measured.';
COMMENT ON COLUMN factor.factor_def.status IS
    'research | candidate | active | deprecated | retired. Retirement is soft: the '
    'row, its history and its lineage stay.';
COMMENT ON COLUMN factor.factor_def.created_at IS 'When the row was first written.';
COMMENT ON COLUMN factor.factor_def.updated_at IS 'When a sync last changed the row.';
COMMENT ON COLUMN factor.factor_def.retired_at IS 'When status became retired. NULL otherwise.';

-- ---------------------------------------------------------------------------
-- factor.model_def
-- ---------------------------------------------------------------------------
CREATE TABLE factor.model_def (
    model_id      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name          TEXT        NOT NULL
                  CONSTRAINT ck_model_def_name CHECK (name ~ '^[a-z][a-z0-9_]{0,62}$'),
    version       TEXT        NOT NULL
                  CONSTRAINT ck_model_def_version CHECK (version ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$'),
    model_family  TEXT        NOT NULL
                  CONSTRAINT ck_model_def_family CHECK (model_family IN
                      ('barra_xs', 'statistical_pca')),
    config        JSONB       NOT NULL,
    config_hash   TEXT        NOT NULL
                  CONSTRAINT ck_model_def_hash CHECK (config_hash ~ '^[0-9a-f]{64}$'),
    start_date    DATE        NOT NULL,
    status        TEXT        NOT NULL DEFAULT 'draft'
                  CONSTRAINT ck_model_def_status CHECK (status IN
                      ('draft', 'published', 'production', 'superseded')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    published_at  TIMESTAMPTZ,
    CONSTRAINT ux_model_def_name_version UNIQUE (name, version),
    CONSTRAINT ux_model_def_config_hash UNIQUE (config_hash),
    CONSTRAINT ck_model_def_published_at
        CHECK ((status = 'draft') = (published_at IS NULL))
);

-- Exactly one version of a model is production at a time (ADR 0026 §5).
CREATE UNIQUE INDEX ux_model_def_one_production
    ON factor.model_def (name) WHERE status = 'production';

COMMENT ON TABLE factor.model_def IS
    'Model versions. Grain: model_id (one row per name and version). Immutable once '
    'it leaves draft: a change that alters outputs is a new version (ADR 0026 §5). '
    'One production version per name.';
COMMENT ON COLUMN factor.model_def.name IS 'The model: us_equity_v1.';
COMMENT ON COLUMN factor.model_def.version IS 'The version of that model: 1, 2, 2.1.';
COMMENT ON COLUMN factor.model_def.model_family IS
    'barra_xs: cross-sectional regression on given exposures. statistical_pca is '
    'reserved and not built (ADR 0023).';
COMMENT ON COLUMN factor.model_def.config IS
    'The full configuration: estimation-universe rule, weighting, constraints, '
    'transformation parameters, delisting rule, risk half-lives, industry map version.';
COMMENT ON COLUMN factor.model_def.config_hash IS
    'sha256 of the canonical model document: family, start date, config and the '
    'factor list with each factor''s definition version (doc/operations.md, "The '
    'factor registry"). The identity of the version; a run names it in its manifest.';
COMMENT ON COLUMN factor.model_def.start_date IS 'The first date the model produces outputs for.';
COMMENT ON COLUMN factor.model_def.status IS
    'draft (may still change) | published (frozen) | production (the one readers '
    'get by default) | superseded (a later version took production).';
COMMENT ON COLUMN factor.model_def.created_at IS 'When the row was first written.';
COMMENT ON COLUMN factor.model_def.published_at IS 'When the version left draft. NULL while draft.';

CREATE FUNCTION factor.tg_model_def_frozen() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.status <> 'draft' THEN
            RAISE EXCEPTION
                'model % version % is % and cannot be deleted: a published model '
                'version is permanent (ADR 0026)', OLD.name, OLD.version, OLD.status
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN OLD;
    END IF;
    IF OLD.status <> 'draft' THEN
        IF NEW.status = 'draft' THEN
            RAISE EXCEPTION
                'model % version % is % and cannot return to draft (ADR 0026)',
                OLD.name, OLD.version, OLD.status
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF (NEW.name, NEW.version, NEW.model_family, NEW.config, NEW.config_hash,
            NEW.start_date)
           IS DISTINCT FROM
           (OLD.name, OLD.version, OLD.model_family, OLD.config, OLD.config_hash,
            OLD.start_date) THEN
            RAISE EXCEPTION
                'model % version % is % and its definition cannot change: a change '
                'that alters outputs is a new version (ADR 0026)',
                OLD.name, OLD.version, OLD.status
                USING ERRCODE = 'restrict_violation';
        END IF;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER tg_model_def_frozen
    BEFORE UPDATE OR DELETE ON factor.model_def
    FOR EACH ROW EXECUTE FUNCTION factor.tg_model_def_frozen();

-- ---------------------------------------------------------------------------
-- factor.model_factor
-- ---------------------------------------------------------------------------
CREATE TABLE factor.model_factor (
    model_id               BIGINT  NOT NULL REFERENCES factor.model_def (model_id) ON DELETE CASCADE,
    factor_id              BIGINT  NOT NULL REFERENCES factor.factor_def (factor_id),
    role                   TEXT    NOT NULL
                           CONSTRAINT ck_model_factor_role CHECK (role IN
                               ('market', 'industry', 'style')),
    position               INTEGER NOT NULL
                           CONSTRAINT ck_model_factor_position CHECK (position >= 0),
    definition_version     TEXT    NOT NULL DEFAULT '',
    orthogonalize_against  BIGINT[] NOT NULL DEFAULT '{}',
    descriptor_weights     JSONB   NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (model_id, factor_id),
    CONSTRAINT ux_model_factor_position UNIQUE (model_id, position)
);

COMMENT ON TABLE factor.model_factor IS
    'A model version''s factors. Grain: (model_id, factor_id). Frozen with its '
    'model once the model leaves draft.';
COMMENT ON COLUMN factor.model_factor.role IS 'market | industry | style: the factor''s part in the regression.';
COMMENT ON COLUMN factor.model_factor.position IS
    'The factor''s column number in this model, from 0: the order of '
    'factor.factor_covariance.packed_upper and of the exposure columns in Parquet.';
COMMENT ON COLUMN factor.model_factor.definition_version IS
    'The version of the factor''s definition this model version was published with.';
COMMENT ON COLUMN factor.model_factor.orthogonalize_against IS
    'factor_ids this factor''s exposure is orthogonalized against, in order. Empty: '
    'none, and its neutralized exposure equals its transformed exposure.';
COMMENT ON COLUMN factor.model_factor.descriptor_weights IS
    'The weights that combine descriptors into this factor: descriptor code to weight.';

CREATE FUNCTION factor.tg_model_factor_frozen() RETURNS trigger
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
      FROM factor.model_def WHERE model_id = v_model_id;
    -- No parent row: this is the cascade of a draft model's delete.
    IF FOUND AND v_model.status <> 'draft' THEN
        RAISE EXCEPTION
            'model % version % is % and its factors cannot change: a different '
            'factor set is a new version (ADR 0026)',
            v_model.name, v_model.version, v_model.status
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER tg_model_factor_frozen
    BEFORE INSERT OR UPDATE OR DELETE ON factor.model_factor
    FOR EACH ROW EXECUTE FUNCTION factor.tg_model_factor_frozen();

-- Trigger functions are called by the trigger, never by a role. PostgreSQL grants
-- EXECUTE on a new function to PUBLIC; take it back (as 0036 does for mart's).
REVOKE ALL ON FUNCTION factor.tg_model_def_frozen() FROM PUBLIC;
REVOKE ALL ON FUNCTION factor.tg_model_factor_frozen() FROM PUBLIC;

-- ---------------------------------------------------------------------------
-- factor.run
-- ---------------------------------------------------------------------------
CREATE TABLE factor.run (
    run_id            UUID        PRIMARY KEY,
    model_id          BIGINT      REFERENCES factor.model_def (model_id),
    run_type          TEXT        NOT NULL
                      CONSTRAINT ck_run_type CHECK (run_type IN ('daily', 'backfill', 'research')),
    date_from         DATE        NOT NULL,
    date_to           DATE        NOT NULL,
    fu_version        TEXT        NOT NULL,
    fu_git_sha        TEXT        NOT NULL,
    config_hash       TEXT
                      CONSTRAINT ck_run_config_hash CHECK (config_hash ~ '^[0-9a-f]{64}$'),
    inputs            JSONB       NOT NULL,
    manifest          JSONB       NOT NULL,
    artifact_sha256   TEXT        NOT NULL
                      CONSTRAINT ck_run_artifact_sha256 CHECK (artifact_sha256 ~ '^[0-9a-f]{64}$'),
    row_counts        JSONB       NOT NULL DEFAULT '{}'::jsonb,
    status            TEXT        NOT NULL DEFAULT 'promoted'
                      CONSTRAINT ck_run_status CHECK (status IN ('promoted', 'superseded')),
    host              TEXT,
    started_at        TIMESTAMPTZ NOT NULL,
    finished_at       TIMESTAMPTZ NOT NULL,
    loaded_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    superseded_at     TIMESTAMPTZ,
    ingestion_run_id  BIGINT      REFERENCES ops.ingestion_run (ingestion_run_id),
    CONSTRAINT ck_run_dates CHECK (date_from <= date_to),
    CONSTRAINT ck_run_times CHECK (started_at <= finished_at),
    -- A run of a model names the model's configuration; a descriptor-only run has neither.
    CONSTRAINT ck_run_model_hash CHECK ((model_id IS NULL) = (config_hash IS NULL)),
    CONSTRAINT ck_run_superseded_at
        CHECK ((status = 'superseded') = (superseded_at IS NOT NULL))
);

CREATE INDEX ix_run_model_dates ON factor.run (model_id, date_from, date_to);

COMMENT ON TABLE factor.run IS
    'Promoted runs of fu. Grain: run_id. Every stored factor value carries a '
    'run_id, and this row ties it to the code, the configuration and the state of '
    'each input (R6). Rows are never deleted: a recomputed run is superseded, and '
    'its record and manifest stay (ADR 0026 §6, §7).';
COMMENT ON COLUMN factor.run.run_id IS 'Generated by fu; the key the load is idempotent on.';
COMMENT ON COLUMN factor.run.model_id IS 'The model version run. NULL: a descriptor-only run.';
COMMENT ON COLUMN factor.run.run_type IS 'daily | backfill | research.';
COMMENT ON COLUMN factor.run.date_from IS 'First session computed, inclusive.';
COMMENT ON COLUMN factor.run.date_to IS 'Last session computed, inclusive.';
COMMENT ON COLUMN factor.run.fu_version IS 'The fu release that computed the run.';
COMMENT ON COLUMN factor.run.fu_git_sha IS 'The fu commit that computed the run.';
COMMENT ON COLUMN factor.run.config_hash IS
    'The model configuration hash the run was computed under; equals '
    'factor.model_def.config_hash of model_id. NULL for a descriptor-only run.';
COMMENT ON COLUMN factor.run.inputs IS
    'The lineage block of every bulk read the run made (ADR 0025): relations read, '
    'highest ingestion_run_id and latest load stamp per fact table, read time.';
COMMENT ON COLUMN factor.run.manifest IS 'The run''s manifest.json as loaded.';
COMMENT ON COLUMN factor.run.artifact_sha256 IS 'sha256 of the manifest file.';
COMMENT ON COLUMN factor.run.row_counts IS 'Rows loaded per output, as the loader counted them.';
COMMENT ON COLUMN factor.run.status IS
    'promoted: loaded. superseded: every session it computed has since been '
    'recomputed by a later run, or its model version''s data was purged.';
COMMENT ON COLUMN factor.run.host IS 'The machine fu ran on.';
COMMENT ON COLUMN factor.run.started_at IS 'When fu started the run.';
COMMENT ON COLUMN factor.run.finished_at IS 'When fu finished the run.';
COMMENT ON COLUMN factor.run.loaded_at IS 'When fafnir promoted the run.';
COMMENT ON COLUMN factor.run.superseded_at IS
    'When the run was superseded; its security-level files are removed 30 days later.';
COMMENT ON COLUMN factor.run.ingestion_run_id IS 'The load that promoted it (ops.ingestion_run).';

-- ---------------------------------------------------------------------------
-- factor.current_run
-- ---------------------------------------------------------------------------
CREATE TABLE factor.current_run (
    model_id    BIGINT REFERENCES factor.model_def (model_id),
    trade_date  DATE   NOT NULL,
    run_id      UUID   NOT NULL REFERENCES factor.run (run_id),
    CONSTRAINT ux_current_run_model_date UNIQUE NULLS NOT DISTINCT (model_id, trade_date)
);

CREATE INDEX ix_current_run_run ON factor.current_run (run_id);

COMMENT ON TABLE factor.current_run IS
    'Which run is current. Grain: (model_id, trade_date), one row per model version '
    'and session; model_id NULL is the model-independent descriptor set. The '
    'unique key is what makes two current runs for one session impossible, with '
    'no extension (0049''s header says why this is not a range).';
COMMENT ON COLUMN factor.current_run.model_id IS 'The model version. NULL: raw descriptors.';
COMMENT ON COLUMN factor.current_run.trade_date IS 'The session.';
COMMENT ON COLUMN factor.current_run.run_id IS 'The run whose values are current for it.';

-- ---------------------------------------------------------------------------
-- factor.partition
-- ---------------------------------------------------------------------------
CREATE TABLE factor.partition (
    partition_id  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id        UUID    NOT NULL REFERENCES factor.run (run_id),
    dataset       TEXT    NOT NULL
                  CONSTRAINT ck_partition_dataset CHECK (dataset IN ('descriptor', 'exposure')),
    model_id      BIGINT  REFERENCES factor.model_def (model_id),
    year          INTEGER NOT NULL
                  CONSTRAINT ck_partition_year CHECK (year BETWEEN 1900 AND 2200),
    path          TEXT    NOT NULL,
    sha256        TEXT    NOT NULL
                  CONSTRAINT ck_partition_sha256 CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    row_count     BIGINT  NOT NULL
                  CONSTRAINT ck_partition_row_count CHECK (row_count >= 0),
    date_from     DATE    NOT NULL,
    date_to       DATE    NOT NULL,
    columns       JSONB   NOT NULL,
    is_current    BOOLEAN NOT NULL DEFAULT true,
    CONSTRAINT ux_partition_path UNIQUE (path),
    CONSTRAINT ck_partition_dates CHECK (date_from <= date_to),
    -- Descriptors are model-independent; exposures belong to one model version.
    CONSTRAINT ck_partition_model CHECK ((dataset = 'descriptor') = (model_id IS NULL)),
    -- A path stays inside the store: relative, and never climbing out of it.
    CONSTRAINT ck_partition_path CHECK (path !~ '^/' AND path !~ '(^|/)\.\.(/|$)')
);

CREATE INDEX ix_partition_run ON factor.partition (run_id);
CREATE INDEX ix_partition_lookup
    ON factor.partition (dataset, model_id, year) WHERE is_current;

COMMENT ON TABLE factor.partition IS
    'The register of Parquet files in the factor store. Grain: partition_id (one '
    'row per file; path is unique). A published file is immutable (ADR 0024 §3); a '
    'DQ check compares the directory with this table.';
COMMENT ON COLUMN factor.partition.run_id IS 'The run that wrote the file.';
COMMENT ON COLUMN factor.partition.dataset IS 'descriptor (model-independent) | exposure (per model).';
COMMENT ON COLUMN factor.partition.model_id IS 'The model version, for an exposure file. NULL for descriptors.';
COMMENT ON COLUMN factor.partition.year IS 'The calendar year of the file''s dates.';
COMMENT ON COLUMN factor.partition.path IS 'The file, relative to [factor] store_dir.';
COMMENT ON COLUMN factor.partition.sha256 IS 'sha256 of the file.';
COMMENT ON COLUMN factor.partition.row_count IS 'Rows in the file.';
COMMENT ON COLUMN factor.partition.date_from IS 'First date in the file, inclusive.';
COMMENT ON COLUMN factor.partition.date_to IS 'Last date in the file, inclusive.';
COMMENT ON COLUMN factor.partition.columns IS 'The file''s columns: name and type, in order.';
COMMENT ON COLUMN factor.partition.is_current IS
    'True while factor.current_run still names the file''s run for a date in it. '
    'False: nothing reads it, and the retention policy may remove it.';

-- ---------------------------------------------------------------------------
-- factor.factor_return
-- ---------------------------------------------------------------------------
CREATE TABLE factor.factor_return (
    model_id       BIGINT NOT NULL REFERENCES factor.model_def (model_id),
    factor_id      BIGINT NOT NULL REFERENCES factor.factor_def (factor_id),
    trade_date     DATE   NOT NULL,
    factor_return  DOUBLE PRECISION NOT NULL,
    std_error      DOUBLE PRECISION,
    t_stat         DOUBLE PRECISION,
    run_id         UUID   NOT NULL REFERENCES factor.run (run_id),
    PRIMARY KEY (model_id, factor_id, trade_date)
);

CREATE INDEX ix_factor_return_date ON factor.factor_return (model_id, trade_date);
CREATE INDEX ix_factor_return_run ON factor.factor_return (run_id);

COMMENT ON TABLE factor.factor_return IS
    'Factor returns (R3). Grain: (model_id, factor_id, trade_date). The current '
    'value: a recomputed run replaces the row.';
COMMENT ON COLUMN factor.factor_return.trade_date IS
    'The session the return was earned over; exposures are as of the prior close.';
COMMENT ON COLUMN factor.factor_return.factor_return IS 'The factor''s return for the session, decimal (0.01 = 1%).';
COMMENT ON COLUMN factor.factor_return.std_error IS 'Standard error of the estimate.';
COMMENT ON COLUMN factor.factor_return.t_stat IS 'factor_return / std_error.';
COMMENT ON COLUMN factor.factor_return.run_id IS 'The run that produced the value.';

-- ---------------------------------------------------------------------------
-- factor.regression_stat
-- ---------------------------------------------------------------------------
CREATE TABLE factor.regression_stat (
    model_id          BIGINT  NOT NULL REFERENCES factor.model_def (model_id),
    trade_date        DATE    NOT NULL,
    n_obs             INTEGER NOT NULL CONSTRAINT ck_regression_stat_n_obs CHECK (n_obs >= 0),
    n_estu            INTEGER NOT NULL CONSTRAINT ck_regression_stat_n_estu CHECK (n_estu >= 0),
    r2                DOUBLE PRECISION,
    adj_r2            DOUBLE PRECISION,
    condition_number  DOUBLE PRECISION,
    run_id            UUID    NOT NULL REFERENCES factor.run (run_id),
    PRIMARY KEY (model_id, trade_date)
);

CREATE INDEX ix_regression_stat_run ON factor.regression_stat (run_id);

COMMENT ON TABLE factor.regression_stat IS
    'The cross-sectional regression''s statistics. Grain: (model_id, trade_date).';
COMMENT ON COLUMN factor.regression_stat.n_obs IS 'Securities in the regression that session.';
COMMENT ON COLUMN factor.regression_stat.n_estu IS 'Securities in the estimation universe that session.';
COMMENT ON COLUMN factor.regression_stat.r2 IS 'Weighted R-squared.';
COMMENT ON COLUMN factor.regression_stat.adj_r2 IS 'Adjusted R-squared.';
COMMENT ON COLUMN factor.regression_stat.condition_number IS 'Condition number of the weighted design matrix.';
COMMENT ON COLUMN factor.regression_stat.run_id IS 'The run that produced the row.';

-- ---------------------------------------------------------------------------
-- factor.factor_covariance
-- ---------------------------------------------------------------------------
CREATE TABLE factor.factor_covariance (
    model_id            BIGINT  NOT NULL REFERENCES factor.model_def (model_id),
    trade_date          DATE    NOT NULL,
    n_factors           INTEGER NOT NULL CONSTRAINT ck_factor_covariance_n CHECK (n_factors >= 1),
    packed_upper        DOUBLE PRECISION[] NOT NULL,
    half_life_sessions  INTEGER NOT NULL
                        CONSTRAINT ck_factor_covariance_half_life CHECK (half_life_sessions >= 1),
    run_id              UUID    NOT NULL REFERENCES factor.run (run_id),
    PRIMARY KEY (model_id, trade_date),
    -- An n x n symmetric matrix has n(n+1)/2 values in its upper triangle.
    CONSTRAINT ck_factor_covariance_packed
        CHECK (cardinality(packed_upper) = n_factors * (n_factors + 1) / 2)
);

CREATE INDEX ix_factor_covariance_run ON factor.factor_covariance (run_id);

COMMENT ON TABLE factor.factor_covariance IS
    'The factor covariance matrix. Grain: (model_id, trade_date): one row per '
    'session, the matrix packed (ADR 0024 §1).';
COMMENT ON COLUMN factor.factor_covariance.trade_date IS 'The session the forecast is as of (its close).';
COMMENT ON COLUMN factor.factor_covariance.n_factors IS 'The matrix''s dimension: the model''s factor count.';
COMMENT ON COLUMN factor.factor_covariance.packed_upper IS
    'The upper triangle, row-major, in factor.model_factor.position order: (0,0), '
    '(0,1) ... (0,n-1), (1,1) ... Daily variance units (decimal returns squared).';
COMMENT ON COLUMN factor.factor_covariance.half_life_sessions IS 'The EWMA half-life used, in sessions.';
COMMENT ON COLUMN factor.factor_covariance.run_id IS 'The run that produced the row.';

-- ---------------------------------------------------------------------------
-- factor.index_def / factor.index_level
-- ---------------------------------------------------------------------------
CREATE TABLE factor.index_def (
    index_id    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    model_id    BIGINT NOT NULL REFERENCES factor.model_def (model_id),
    factor_id   BIGINT NOT NULL REFERENCES factor.factor_def (factor_id),
    method      TEXT   NOT NULL
                CONSTRAINT ck_index_def_method CHECK (method ~ '^[a-z][a-z0-9_]{0,62}$'),
    base_date   DATE   NOT NULL,
    base_level  DOUBLE PRECISION NOT NULL
                CONSTRAINT ck_index_def_base_level CHECK (base_level > 0),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ux_index_def UNIQUE (model_id, factor_id, method)
);

COMMENT ON TABLE factor.index_def IS
    'Factor-mimicking index definitions (R4). Grain: index_id (one per model, '
    'factor and construction method).';
COMMENT ON COLUMN factor.index_def.method IS
    'How the index is built. pure_factor in v1: the pure-factor portfolio of the '
    'constrained regression. Another construction on the same factor is another row.';
COMMENT ON COLUMN factor.index_def.base_date IS 'The date the index stands at base_level.';
COMMENT ON COLUMN factor.index_def.base_level IS 'The level on base_date (100 in v1).';
COMMENT ON COLUMN factor.index_def.created_at IS 'When the row was first written.';

CREATE TABLE factor.index_level (
    index_id      BIGINT NOT NULL REFERENCES factor.index_def (index_id),
    trade_date    DATE   NOT NULL,
    level         DOUBLE PRECISION NOT NULL CONSTRAINT ck_index_level_positive CHECK (level > 0),
    index_return  DOUBLE PRECISION,
    run_id        UUID   NOT NULL REFERENCES factor.run (run_id),
    PRIMARY KEY (index_id, trade_date)
);

CREATE INDEX ix_index_level_run ON factor.index_level (run_id);

COMMENT ON TABLE factor.index_level IS
    'Index levels. Grain: (index_id, trade_date). level(t) = level(t-1) x (1 + '
    'index_return(t)).';
COMMENT ON COLUMN factor.index_level.level IS 'The index level at the session''s close.';
COMMENT ON COLUMN factor.index_level.index_return IS
    'The session''s return, decimal. NULL on the base date.';
COMMENT ON COLUMN factor.index_level.run_id IS 'The run that produced the row.';

-- ---------------------------------------------------------------------------
-- factor.diagnostic
-- ---------------------------------------------------------------------------
CREATE TABLE factor.diagnostic (
    diagnostic_id  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id         UUID   NOT NULL REFERENCES factor.run (run_id),
    model_id       BIGINT REFERENCES factor.model_def (model_id),
    trade_date     DATE,
    scope          TEXT   NOT NULL
                   CONSTRAINT ck_diagnostic_scope CHECK (scope IN
                       ('exposure', 'return', 'risk', 'research')),
    name           TEXT   NOT NULL
                   CONSTRAINT ck_diagnostic_name CHECK (name ~ '^[a-z][a-z0-9_]{0,62}$'),
    factor_id      BIGINT REFERENCES factor.factor_def (factor_id),
    value          DOUBLE PRECISION,
    threshold      DOUBLE PRECISION,
    breached       BOOLEAN NOT NULL DEFAULT false,
    -- trade_date and factor_id are optional parts of the natural key (a whole-run
    -- statistic has no date; a model-wide one has no factor), so the key is a
    -- unique constraint that treats NULLs as equal, beside a surrogate.
    CONSTRAINT ux_diagnostic UNIQUE NULLS NOT DISTINCT
        (run_id, model_id, trade_date, scope, name, factor_id)
);

CREATE INDEX ix_diagnostic_model_date ON factor.diagnostic (model_id, trade_date);
CREATE INDEX ix_diagnostic_breached ON factor.diagnostic (run_id) WHERE breached;

COMMENT ON TABLE factor.diagnostic IS
    'Summary diagnostics (R8). Grain: (run_id, model_id, trade_date, scope, name, '
    'factor_id), with trade_date, model_id and factor_id NULL where the statistic '
    'has none. Kept per run, so a superseded run''s diagnostics stay readable.';
COMMENT ON COLUMN factor.diagnostic.scope IS 'exposure | return | risk | research.';
COMMENT ON COLUMN factor.diagnostic.name IS 'The statistic: coverage, vif, r2, bias_stat ...';
COMMENT ON COLUMN factor.diagnostic.value IS 'Its value. NULL: not computable for this key.';
COMMENT ON COLUMN factor.diagnostic.threshold IS 'The alert threshold it was judged against. NULL: none.';
COMMENT ON COLUMN factor.diagnostic.breached IS 'True when value crossed threshold; what the daily alert reads.';

-- ---------------------------------------------------------------------------
-- The mart read seam (ADR 0009). Definer rights; never security_invoker.
-- ---------------------------------------------------------------------------
CREATE VIEW mart.v_factor_def AS
SELECT factor_id, code, name, description, factor_family, definition_ref,
       definition_version, inputs, lookback_sessions, first_observed_date, status,
       created_at, retired_at
  FROM factor.factor_def;

COMMENT ON VIEW mart.v_factor_def IS
    'The factor library, one row per factor (factor.factor_def).';

CREATE VIEW mart.v_factor_model AS
SELECT m.model_id, m.name AS model_name, m.version AS model_version, m.model_family,
       m.status AS model_status, m.config_hash, m.start_date, m.published_at,
       mf.position, f.factor_id, f.code AS factor_code, f.name AS factor_name,
       f.factor_family, mf.role, mf.definition_version,
       mf.orthogonalize_against, mf.descriptor_weights
  FROM factor.model_def m
  LEFT JOIN factor.model_factor mf ON mf.model_id = m.model_id
  LEFT JOIN factor.factor_def f ON f.factor_id = mf.factor_id;

COMMENT ON VIEW mart.v_factor_model IS
    'Model versions with their factors: one row per model version and factor, in '
    'position order (a version with no factors yet is one row of NULLs). The full '
    'configuration is not here; config_hash identifies it.';

CREATE VIEW mart.v_factor_run AS
SELECT r.run_id, r.model_id, m.name AS model_name, m.version AS model_version,
       r.run_type, r.date_from, r.date_to, r.fu_version, r.fu_git_sha,
       r.config_hash, r.row_counts, r.status, r.started_at, r.finished_at,
       r.loaded_at, r.superseded_at
  FROM factor.run r
  LEFT JOIN factor.model_def m ON m.model_id = r.model_id;

COMMENT ON VIEW mart.v_factor_run IS
    'Promoted runs, without the manifest, the input lineage or the host (those are '
    'the operations tier''s, in factor.run).';

CREATE VIEW mart.v_factor_return AS
SELECT fr.model_id, m.name AS model_name, m.version AS model_version,
       fr.factor_id, f.code AS factor_code, fr.trade_date, fr.factor_return,
       fr.std_error, fr.t_stat, fr.run_id
  FROM factor.factor_return fr
  JOIN factor.model_def m ON m.model_id = fr.model_id
  JOIN factor.factor_def f ON f.factor_id = fr.factor_id;

COMMENT ON VIEW mart.v_factor_return IS
    'Factor returns per model version, factor and session, decimal.';

CREATE VIEW mart.v_factor_regression_stat AS
SELECT rs.model_id, m.name AS model_name, m.version AS model_version,
       rs.trade_date, rs.n_obs, rs.n_estu, rs.r2, rs.adj_r2, rs.condition_number,
       rs.run_id
  FROM factor.regression_stat rs
  JOIN factor.model_def m ON m.model_id = rs.model_id;

COMMENT ON VIEW mart.v_factor_regression_stat IS
    'Regression statistics per model version and session.';

CREATE VIEW mart.v_factor_covariance AS
SELECT fc.model_id, m.name AS model_name, m.version AS model_version,
       fc.trade_date, fc.n_factors, fc.packed_upper, fc.half_life_sessions, fc.run_id
  FROM factor.factor_covariance fc
  JOIN factor.model_def m ON m.model_id = fc.model_id;

COMMENT ON VIEW mart.v_factor_covariance IS
    'The factor covariance matrix per model version and session: the upper '
    'triangle, row-major, in mart.v_factor_model.position order.';

CREATE VIEW mart.v_factor_index_level AS
SELECT d.index_id, d.model_id, m.name AS model_name, m.version AS model_version,
       d.factor_id, f.code AS factor_code, d.method, d.base_date, d.base_level,
       l.trade_date, l.level, l.index_return, l.run_id
  FROM factor.index_def d
  JOIN factor.model_def m ON m.model_id = d.model_id
  JOIN factor.factor_def f ON f.factor_id = d.factor_id
  JOIN factor.index_level l ON l.index_id = d.index_id;

COMMENT ON VIEW mart.v_factor_index_level IS
    'Factor-mimicking index levels per index and session, with the index''s '
    'definition beside each row.';

CREATE VIEW mart.v_factor_diagnostic AS
SELECT g.run_id, g.model_id, m.name AS model_name, m.version AS model_version,
       g.trade_date, g.scope, g.name, g.factor_id, f.code AS factor_code,
       g.value, g.threshold, g.breached
  FROM factor.diagnostic g
  LEFT JOIN factor.model_def m ON m.model_id = g.model_id
  LEFT JOIN factor.factor_def f ON f.factor_id = g.factor_id;

COMMENT ON VIEW mart.v_factor_diagnostic IS
    'Summary diagnostics per run, with the model and factor named.';

CREATE VIEW mart.v_factor_partition AS
SELECT p.partition_id, p.run_id, p.dataset, p.model_id, p.year, p.path, p.sha256,
       p.row_count, p.date_from, p.date_to, p.columns
  FROM factor.partition p
 WHERE p.is_current;

COMMENT ON VIEW mart.v_factor_partition IS
    'The factor store''s current Parquet files: what duk opens. Paths are relative '
    'to the store. Which run is current for a session is mart.v_factor_current_run.';

CREATE VIEW mart.v_factor_current_run AS
SELECT model_id, trade_date, run_id
  FROM factor.current_run;

COMMENT ON VIEW mart.v_factor_current_run IS
    'The current run per model version and session (model_id NULL: raw '
    'descriptors). A reader of the Parquet store keeps only rows whose run_id is '
    'the one named here for their date.';

-- mart's default privileges (0001, 0021) already give the read roles SELECT on a
-- new view; stated here so the grant is in the migration that adds the view.
GRANT SELECT ON mart.v_factor_def, mart.v_factor_model, mart.v_factor_run,
                mart.v_factor_return, mart.v_factor_regression_stat,
                mart.v_factor_covariance, mart.v_factor_index_level,
                mart.v_factor_diagnostic, mart.v_factor_partition,
                mart.v_factor_current_run
    TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
