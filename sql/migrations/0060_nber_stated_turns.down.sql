-- 0060_nber_stated_turns.down.sql
-- Reverse of 0060: drops core.nber_turn_announcement.basis and restores 0058's
-- definitions of mart.v_nber_turn_announcement (with its grants and comment) and
-- mart.fn_indicator_label_value, and 0057's comment on announced_on.
--
-- Refuses while any turn has basis 'stated': without the column such a row would
-- read as a dated committee announcement, which it is not, and the information
-- that its date is the stated known-from date would be lost. Rows with basis
-- 'announced' lose nothing: before 0060 every row was one. A stated turn is never
-- deleted here (the table is append-only); a rollback past 0060 on a database that
-- holds one needs the owner's decision and a dump.

BEGIN;

DO $$
DECLARE
    n_stated bigint;
BEGIN
    SELECT count(*) INTO n_stated
      FROM core.nber_turn_announcement WHERE basis = 'stated';
    IF n_stated > 0 THEN
        RAISE EXCEPTION
            '0060 cannot be rolled back: core.nber_turn_announcement holds % turn(s) '
            'with basis stated (known from the stated date, not announced). Dropping '
            'the column would make them read as committee announcements. Nothing here '
            'deletes history', n_stated;
    END IF;
END
$$;

-- The view's column list shrinks, so it is dropped and made again as 0058 made it.
DROP VIEW mart.v_nber_turn_announcement;
ALTER TABLE core.nber_turn_announcement DROP COLUMN basis;

COMMENT ON COLUMN core.nber_turn_announcement.announced_on IS
    'The date NBER announced the turn. After turn_month: NBER announces months '
    'late.';

CREATE VIEW mart.v_nber_turn_announcement AS
SELECT a.turn_month, a.turn_type, a.announced_on, a.source_ref, a.source_commit,
       a.loaded_at
  FROM core.nber_turn_announcement a;

COMMENT ON VIEW mart.v_nber_turn_announcement IS
    'When NBER announced each peak and trough (core.nber_turn_announcement). Grain: '
    '(turn_month, turn_type). As of T a turn is known when announced_on < T.';

GRANT SELECT ON mart.v_nber_turn_announcement TO fafnir_read, fafnir_app, fafnir_ops;

-- 0058's definition and comment, restored verbatim.
-- A label's value as known before p_before. v is the stored vintage read with
-- strict off. The two NBER labels follow FRED's definitions: USREC is 1 from the
-- month after the peak through the trough, USRECM from the peak through the
-- trough. As of T the turns known are those announced before T (the next-session
-- rule); the latest of them in or before the month decides it. With none, the
-- table cannot answer: the month's state rests on a turn before the file's first,
-- whose announcement date is the owner's open question (doc/indicators/
-- nber_turns.toml), and the value is hindsight.
CREATE OR REPLACE FUNCTION mart.fn_indicator_label_value(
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

COMMIT;
