-- 0060_nber_stated_turns.up.sql
-- NBER's turns before 1980 are known from one stated date, and stay
-- distinguishable from the committee's dated announcements (the owner's decision of
-- 2026-12-07; ADR 0033 §6 amendment, ADR 0031 §4 amendment; refs #383, #387).
--
-- NBER's chronology dates 57 turns before the January 1980 peak, the first the
-- Business Cycle Dating Committee announced (June 3, 1980). None of them has an
-- announcement date. The owner decided that they are known from 1980-06-03: by the
-- committee's first announcement every earlier turn had been published in NBER's
-- chronology (UNVERIFIED per turn; a date too late only shortens what reads count
-- as known, never leaks). Such a turn is loaded with announced_on = 1980-06-03 and
-- basis 'stated', and a label month it decides is read like one an announced turn
-- decides, under announced_on < T, with label_basis 'stated'.
--
--   core.nber_turn_announcement.basis   'announced' (a dated committee
--                                       announcement) or 'stated' (the stated
--                                       known-from date). Every row already loaded
--                                       is 'announced'. No default: every insert
--                                       states it.
--   mart.v_nber_turn_announcement       gains basis (appended, so the view is
--                                       replaced in place and keeps its grants).
--   mart.fn_indicator_label_value       a month decided by a stated turn has
--                                       label_basis 'stated'; one decided by an
--                                       announced turn keeps 'announcement'.
--
-- The column is added with a constant default, which PostgreSQL records in the
-- catalogue without rewriting or updating a row, so the append-only trigger of
-- 0058 (BEFORE UPDATE OR DELETE, per row) does not fire; the default is then
-- dropped. core.nber_turn_event records each turn's fields in its change JSON,
-- which carries basis from now on; it has no column for any field but the key, so
-- it gains none. The Treasury objects are not touched (the Treasury regression test
-- holds their reads byte-identical across this migration).

BEGIN;

ALTER TABLE core.nber_turn_announcement
    ADD COLUMN basis TEXT NOT NULL DEFAULT 'announced'
        CONSTRAINT ck_nber_turn_basis CHECK (basis IN ('announced', 'stated'));
ALTER TABLE core.nber_turn_announcement ALTER COLUMN basis DROP DEFAULT;

COMMENT ON COLUMN core.nber_turn_announcement.basis IS
    'How announced_on is known. announced: the date of the Business Cycle Dating '
    'Committee''s announcement of the turn, read from its page. stated: the turn '
    'predates the committee''s announcements (before the January 1980 peak), and '
    'announced_on is the stated known-from date, 1980-06-03, the committee''s first '
    'announcement (the owner''s decision of 2026-12-07; ADR 0033 §6). Stated by '
    'every insert; no default.';
COMMENT ON COLUMN core.nber_turn_announcement.announced_on IS
    'The date the turn is known from. For basis announced, the date NBER announced '
    'it; for basis stated, the stated known-from date (1980-06-03). After '
    'turn_month: NBER announces months late.';

CREATE OR REPLACE VIEW mart.v_nber_turn_announcement AS
SELECT a.turn_month, a.turn_type, a.announced_on, a.source_ref, a.source_commit,
       a.loaded_at, a.basis
  FROM core.nber_turn_announcement a;

COMMENT ON VIEW mart.v_nber_turn_announcement IS
    'When each NBER peak and trough became known (core.nber_turn_announcement). '
    'Grain: (turn_month, turn_type). As of T a turn is known when announced_on < T. '
    'basis says how announced_on is known: announced (the committee''s dated '
    'announcement) or stated (a turn before 1980, known from the stated date '
    '1980-06-03).';

-- A label's value as known before p_before. v is the stored vintage read with
-- strict off. The two NBER labels follow FRED's definitions: USREC is 1 from the
-- month after the peak through the trough, USRECM from the peak through the
-- trough. As of T the turns known are those whose announced_on is before T (the
-- next-session rule), announced or stated alike; the latest of them in or before
-- the month decides it, and the label's basis says which kind decided it. With
-- none, the table cannot answer and the value is hindsight.
CREATE OR REPLACE FUNCTION mart.fn_indicator_label_value(
    p_code text, v mart.indicator_value, p_before date, p_strict boolean
) RETURNS mart.indicator_value
LANGUAGE plpgsql STABLE PARALLEL SAFE AS $$
DECLARE
    v_month  date;
    v_type   text;
    v_ann    date;
    v_basis  text;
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
        SELECT a.turn_month, a.turn_type, a.announced_on, a.basis
          INTO v_month, v_type, v_ann, v_basis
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
        v.label_basis := CASE v_basis WHEN 'stated' THEN 'stated'
                                      ELSE 'announcement' END;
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
    'its vintage where the vintage was current (label_basis vintage), else from the '
    'NBER turns known before p_before (announced_on < p_before): label_basis '
    'announcement when a dated committee announcement decides the month, stated when '
    'a turn before 1980 known from the stated date 1980-06-03 does; else hindsight '
    '(a gap under strict). A latest read of a label is hindsight.';

COMMIT;
