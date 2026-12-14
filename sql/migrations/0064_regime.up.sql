-- 0064_regime.up.sql
-- Business-cycle regime probabilities, loaded from fu's regime run artifacts
-- (ADR 0036; milestone EI-14 of doc/plans/indicators-roadmap.md,
-- rtrimble13/fafnir#349). R-IDs EI-R1, EI-R3, EI-R4, EI-R5, EI-R15.
--
--   core.regime_model        the regime model versions, registered from the first
--                            manifest that names one: name, version, the hash and the
--                            model document it hashes. Immutable.
--   core.regime_run          one row per loaded run: its as-of date, reference month,
--                            the input it read, the window, the optimizer's record,
--                            the parameters, the manifest and its sha256, lineage.
--   core.regime_probability  one row per run and state: the filtered probability of
--                            the run's reference month as known at its as-of date,
--                            with parameters fitted then. Nothing else: a run carries
--                            no in-sample path, no smoothed and no projected
--                            probability (ADR 0036 §2, EI-R15).
--   mart.v_regime_model, mart.v_regime_run, mart.v_regime_probability
--                            the three tables, for the read tiers
--   mart.v_regime_realtime   the real-time path: per model version and as-of date,
--                            the filtered probabilities of its daily run (or, where
--                            there is none, its backfill run). Research runs are not
--                            on it. Free of look-ahead by construction: every row is
--                            what was known at its own as-of date.
--
-- Written only by `fafnir regime load` (fafnir.regime.load) as fafnir_ingest. All
-- three tables are append-only: UPDATE and DELETE are refused (a different result is
-- a different run, and a run is never rewritten). The tables take 0001's default
-- privileges (fafnir_ingest writes, fafnir_read and fafnir_ops read core); the mart
-- views are granted to the read tiers, which is how duk, the API and MCP read them.

BEGIN;

CREATE FUNCTION core.tg_regime_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION
        '%.% is append-only: a loaded regime run is never changed or removed '
        '(ADR 0036 §2). A different result is a different run',
        TG_TABLE_SCHEMA, TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
END
$$;
REVOKE ALL ON FUNCTION core.tg_regime_append_only() FROM PUBLIC;

-- ---------------------------------------------------------------------------
-- core.regime_model
-- ---------------------------------------------------------------------------
CREATE TABLE core.regime_model (
    model_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name              TEXT NOT NULL
                      CONSTRAINT ck_regime_model_name
                          CHECK (name ~ '^[a-z][a-z0-9_]{0,62}$'),
    version           TEXT NOT NULL
                      CONSTRAINT ck_regime_model_version
                          CHECK (version ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$'),
    config_hash       TEXT NOT NULL
                      CONSTRAINT ck_regime_model_hash CHECK (config_hash ~ '^[0-9a-f]{64}$'),
    document          JSONB NOT NULL,
    input_code        TEXT NOT NULL,
    registered_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    ingestion_run_id  BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    CONSTRAINT ux_regime_model_version UNIQUE (name, version),
    CONSTRAINT ux_regime_model_hash UNIQUE (config_hash)
);

COMMENT ON TABLE core.regime_model IS
    'A regime model version (ADR 0036 §2; fu ADR 0012, decision 17), registered by '
    '`fafnir regime load` from the first manifest that names it. Grain: one row per '
    '(name, version); a hash under another name or version is refused as a duplicate. '
    'Append-only.';
COMMENT ON COLUMN core.regime_model.config_hash IS
    'sha256 of the canonical JSON of document (doc/schemas/README.md, "The regime '
    'model hash"); the loader recomputes it.';
COMMENT ON COLUMN core.regime_model.document IS
    'The regime model document: input, specification, window, estimation, starts, '
    'refusal rules ($defs/model_document of the regime manifest contract).';
COMMENT ON COLUMN core.regime_model.input_code IS
    'The series the model reads (document.input.code): the coincident composite.';

CREATE TRIGGER tg_regime_model_append_only
    BEFORE UPDATE OR DELETE ON core.regime_model
    FOR EACH ROW EXECUTE FUNCTION core.tg_regime_append_only();

-- ---------------------------------------------------------------------------
-- core.regime_run
-- ---------------------------------------------------------------------------
CREATE TABLE core.regime_run (
    run_id                UUID PRIMARY KEY,
    model_id              BIGINT NOT NULL REFERENCES core.regime_model (model_id),
    run_type              TEXT NOT NULL
                          CONSTRAINT ck_regime_run_type
                              CHECK (run_type IN ('daily', 'backfill', 'research')),
    as_of                 DATE NOT NULL,
    reference_month       DATE NOT NULL
                          CONSTRAINT ck_regime_run_month
                              CHECK (date_trunc('month', reference_month)::date
                                     = reference_month),
    reference_age_months  INTEGER NOT NULL
                          CONSTRAINT ck_regime_run_age CHECK (reference_age_months >= 0),
    real_time             TEXT NOT NULL
                          CONSTRAINT ck_regime_run_real_time
                              CHECK (real_time IN ('strict', 'dated')),
    dated_by_rule         INTEGER NOT NULL CONSTRAINT ck_regime_run_dated
                              CHECK (dated_by_rule >= 0),
    input                 JSONB NOT NULL,
    estimation_window     JSONB NOT NULL,
    convergence           JSONB NOT NULL,
    parameters            JSONB NOT NULL,
    fu_version            TEXT NOT NULL,
    fu_git_sha            TEXT NOT NULL,
    inputs                JSONB NOT NULL,
    manifest              JSONB NOT NULL,
    artifact_sha256       TEXT NOT NULL
                          CONSTRAINT ck_regime_run_sha CHECK (artifact_sha256 ~ '^[0-9a-f]{64}$'),
    host                  TEXT,
    ingestion_run_id      BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    loaded_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_regime_run_before CHECK (reference_month < as_of),
    -- Only a research run reads values dated by a lag rule (fu ADR 0012, decision 16).
    CONSTRAINT ck_regime_run_strict
        CHECK (run_type = 'research' OR (real_time = 'strict' AND dated_by_rule = 0))
);

COMMENT ON TABLE core.regime_run IS
    'One loaded regime run (ADR 0036 §2). Grain: run_id; one daily and one backfill run per '
    '(model, as-of date), and a recomputation of the same date is a different run and '
    'is refused; research runs may repeat a date. Its probabilities are core.regime_probability. Append-only.';
COMMENT ON COLUMN core.regime_run.as_of IS
    'T: every value the run read was available before it.';
COMMENT ON COLUMN core.regime_run.reference_month IS
    'The month the probabilities describe: the last month the input had as known at T '
    '(first day of the month).';
COMMENT ON COLUMN core.regime_run.input IS
    'The manifest''s input record: the read (code, derivation version, transform, '
    'grid, real-time mode) and what it returned (months, latest realtime_start, rows '
    'dated by rule, the digest of [obs_date, value_exact]). The loader repeated the '
    'read as of T and found the same.';
COMMENT ON COLUMN core.regime_run.parameters IS
    'The fitted parameters with their standard errors, from parameter.parquet: means, '
    'standard deviations and staying probabilities. No read projects the staying '
    'probabilities forward (EI-R15).';
COMMENT ON COLUMN core.regime_run.convergence IS
    'The optimizer''s record: status (always converged here: a refused run is never '
    'loaded), the chosen start, agreeing starts, log-likelihood, gradient norm, and '
    'every start.';

CREATE INDEX ix_regime_run_model_as_of ON core.regime_run (model_id, as_of);
-- One daily and one backfill run per model and as-of date: the real-time path has
-- one value per date. Research runs are not on it, and may repeat a date.
CREATE UNIQUE INDEX ux_regime_run_model_date ON core.regime_run (model_id, as_of, run_type)
    WHERE run_type <> 'research';

CREATE TRIGGER tg_regime_run_append_only
    BEFORE UPDATE OR DELETE ON core.regime_run
    FOR EACH ROW EXECUTE FUNCTION core.tg_regime_append_only();

-- ---------------------------------------------------------------------------
-- core.regime_probability
-- ---------------------------------------------------------------------------
CREATE TABLE core.regime_probability (
    run_id           UUID NOT NULL REFERENCES core.regime_run (run_id),
    state            TEXT NOT NULL
                     CONSTRAINT ck_regime_probability_state
                         CHECK (state IN ('contraction', 'expansion')),
    probability      DOUBLE PRECISION NOT NULL
                     CONSTRAINT ck_regime_probability_range
                         CHECK (probability >= 0 AND probability <= 1),
    PRIMARY KEY (run_id, state)
);

COMMENT ON TABLE core.regime_probability IS
    'The filtered probability of each state for a run''s reference month, as known at '
    'its as-of date, with parameters fitted at that date (ADR 0036 §2; fu ADR 0012, '
    'decision 11). Grain: (run_id, state). Filtered probability; not a forecast. '
    'Append-only.';

CREATE TRIGGER tg_regime_probability_append_only
    BEFORE UPDATE OR DELETE ON core.regime_probability
    FOR EACH ROW EXECUTE FUNCTION core.tg_regime_append_only();

-- ---------------------------------------------------------------------------
-- The read seam
-- ---------------------------------------------------------------------------
CREATE VIEW mart.v_regime_model AS
SELECT model_id, name, version, config_hash, document, input_code, registered_at
  FROM core.regime_model;

CREATE VIEW mart.v_regime_run AS
SELECT r.run_id, m.name AS model_name, m.version AS model_version, m.config_hash,
       r.run_type, r.as_of, r.reference_month, r.reference_age_months, r.real_time,
       r.dated_by_rule, r.input, r.estimation_window, r.convergence, r.parameters,
       r.fu_version, r.fu_git_sha, r.artifact_sha256, r.ingestion_run_id, r.loaded_at
  FROM core.regime_run r
  JOIN core.regime_model m USING (model_id);

CREATE VIEW mart.v_regime_probability AS
SELECT r.run_id, m.name AS model_name, m.version AS model_version, r.run_type,
       r.as_of, r.reference_month, r.reference_age_months, p.state, p.probability
  FROM core.regime_probability p
  JOIN core.regime_run r USING (run_id)
  JOIN core.regime_model m USING (model_id);

CREATE VIEW mart.v_regime_realtime AS
WITH chosen AS (
    SELECT DISTINCT ON (model_id, as_of) run_id, model_id, as_of
      FROM core.regime_run
     WHERE run_type IN ('daily', 'backfill')
     ORDER BY model_id, as_of, (run_type = 'daily') DESC
)
SELECT m.name AS model_name, m.version AS model_version, c.as_of,
       r.reference_month, r.reference_age_months, p.state, p.probability,
       r.run_type, c.run_id
  FROM chosen c
  JOIN core.regime_run r USING (run_id)
  JOIN core.regime_model m ON m.model_id = c.model_id
  JOIN core.regime_probability p ON p.run_id = c.run_id;

COMMENT ON VIEW mart.v_regime_realtime IS
    'The real-time regime path (ADR 0036 §2): per model version and as-of date, the '
    'filtered probability of each state for the reference month known then, from the '
    'daily run (or the backfill run where there is no daily one). Research runs are '
    'not on it. Every row is what was known at its own as-of date. Filtered '
    'probability; not a forecast.';

GRANT SELECT ON mart.v_regime_model, mart.v_regime_run, mart.v_regime_probability,
                mart.v_regime_realtime
    TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
