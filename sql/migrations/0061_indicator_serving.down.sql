-- 0061_indicator_serving.down.sql
-- Reverse of 0061: drops mart.v_indicator_release_calendar,
-- mart.v_indicator_licence and ops.api_key.serves_third_party.
--
-- A key that served third_party series loses the mark. That is the restrictive
-- direction: before 0061 nothing served an indicator over the API, and after 0061
-- is applied again such a key is withheld them until it is reissued with
-- --third-party. No key row is deleted.

BEGIN;

DROP VIEW mart.v_indicator_release_calendar;
DROP VIEW mart.v_indicator_licence;
ALTER TABLE ops.api_key DROP COLUMN serves_third_party;

COMMIT;
