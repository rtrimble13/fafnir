-- 0055_factor_model_config.up.sql
-- Milestone M7 of the factor platform: the duk factor API (ADR 0026, amendment
-- 2026-12-04).
--
-- mart.v_factor_model exposes each model version's factors but not its
-- configuration ("config_hash identifies it", 0049). A reader of the exposure
-- files needs one part of that configuration to serve a style's transformed
-- exposure at all: config.artifact, which declares for each style whether the
-- transformed value is stored in its own column, equal to the final exposure, or
-- recovered from the run's restandardize_* diagnostics (fu ADR 0006, amendment
-- item 4; fafnir ADR 0026, contract version 2). Without it a reader would have to
-- guess the rule from which columns and diagnostics happen to be present, and a
-- recovered style that lost its diagnostics would read as "equal": a silently
-- wrong number. So the configuration is exposed as it was published, whole: it
-- is the model's methodology, it holds nothing confidential, and the
-- model-health review reads its parameters too.
--
-- A model version's configuration never changes once it leaves draft (0049's
-- freeze trigger), so a reader may cache it by config_hash.

BEGIN;

CREATE VIEW mart.v_factor_model_config AS
SELECT model_id, name AS model_name, version AS model_version, model_family,
       status AS model_status, config_hash, start_date, config
  FROM factor.model_def;

COMMENT ON VIEW mart.v_factor_model_config IS
    'Each model version''s full configuration as published (factor.model_def.config), '
    'one row per model version. config.artifact declares how each style''s '
    'transformed exposure is served (ADR 0026, amendment 2026-12-04).';

GRANT SELECT ON mart.v_factor_model_config TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
