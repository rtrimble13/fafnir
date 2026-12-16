-- 0058_indicator_mart.down.sql
-- Removes the indicator reads (mart) and the NBER announcement audit. The reads
-- hold nothing, so dropping them loses nothing. core.nber_turn_event is history:
-- the rollback refuses while it holds a row, as 0057's does for the registry.

BEGIN;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM core.nber_turn_event) THEN
        RAISE EXCEPTION
            '0058 cannot be rolled back: core.nber_turn_event holds the record of '
            'NBER announcement dates loaded from doc/indicators/nber_turns.toml. Take '
            'a dump first; nothing here deletes history';
    END IF;
END
$$;

DROP FUNCTION mart.fn_indicator_panel_members(text, date, boolean);
DROP FUNCTION mart.fn_indicator_transform(text[], date, boolean, text, text, text, date, date);
DROP FUNCTION mart.fn_indicator_vintages(text[], date, boolean, date, date);
DROP VIEW mart.v_indicator_latest;
DROP FUNCTION mart.fn_indicator_as_of(date, text[], text);
DROP FUNCTION mart.fn_indicator_read_codes(text[], date, boolean, text);
DROP FUNCTION mart.fn_indicator_last_obs(text, text, date, date);
DROP FUNCTION mart.fn_indicator_obs_dates(text, text, date, date, date);
DROP FUNCTION mart.fn_indicator_value(text, text, date, date, boolean);
DROP FUNCTION mart.fn_indicator_label_value(text, mart.indicator_value, date, boolean);
DROP FUNCTION mart.fn_indicator_is_label(text, date);
DROP FUNCTION mart.fn_indicator_derivation(text);
DROP FUNCTION mart.fn_indicator_treasury_value(text, date, date);
DROP FUNCTION mart.fn_indicator_stored_value(text, date, date, boolean);
DROP TYPE mart.indicator_value;

DROP VIEW mart.v_indicator_state;
DROP VIEW mart.v_nber_turn_announcement;
DROP VIEW mart.v_indicator_landing;
DROP VIEW mart.v_indicator_lifecycle;
DROP VIEW mart.v_indicator_classification;
DROP VIEW mart.v_indicator_vintage;
DROP VIEW mart.v_indicator_series;

DROP TRIGGER tg_nber_turn_event_append_only ON core.nber_turn_event;
DROP TRIGGER tg_nber_turn_announcement_append_only ON core.nber_turn_announcement;
DROP FUNCTION core.tg_nber_turn_append_only();
DROP TABLE core.nber_turn_event;

COMMIT;
