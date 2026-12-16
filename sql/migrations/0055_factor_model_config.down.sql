-- 0055_factor_model_config.down.sql
-- Drops the configuration view; the configuration itself stays in
-- factor.model_def.

BEGIN;

DROP VIEW IF EXISTS mart.v_factor_model_config;

COMMIT;
