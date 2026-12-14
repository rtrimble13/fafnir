-- 0064_regime.down.sql
-- Reverse of 0064: the regime tables and their views go.
--
-- Refused while any regime run is loaded: the runs are the stored real-time path,
-- which a rollback would lose. Restore from the logical dump instead, or reload the
-- runs from their artifacts after re-applying 0064.

BEGIN;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM core.regime_run) OR EXISTS (SELECT 1 FROM core.regime_model) THEN
        RAISE EXCEPTION
            'regime runs are loaded (core.regime_run or core.regime_model is not empty): '
            'rolling 0064 back would lose them'
            USING ERRCODE = 'restrict_violation';
    END IF;
END
$$;

DROP VIEW mart.v_regime_realtime;
DROP VIEW mart.v_regime_probability;
DROP VIEW mart.v_regime_run;
DROP VIEW mart.v_regime_model;
DROP TABLE core.regime_probability;
DROP TABLE core.regime_run;
DROP TABLE core.regime_model;
DROP FUNCTION core.tg_regime_append_only();

COMMIT;
