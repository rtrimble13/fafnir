-- 0070_split_and_spin_factor_on_one_date.up.sql
-- A share split and a spin factor on the same ex-date (#392).
--
-- core.corporate_action held one row per (security_id, action_type, ex_date) since
-- 0006. A spin-off paired with a reverse split on its ex-date (Colfax 1-for-3 and
-- ESAB, ENOV 2022-04-05; DowDuPont 1-for-3 and Corteva; Hilton 1-for-3, PK and HGV;
-- MSI, LDOS, RRD) needs two split rows: the consolidation, a 'shares' row that the
-- share counts and adjusted volume read, and the spin-off's price factor, a
-- 'spin_factor' row (0048) that only the prices read. With one row, every encoding
-- was wrong somewhere: a share ratio marked spin_factor left the spun-off value out
-- of the adjusted series (ENOV -40% on the ex-date); FMP's combined ratio marked
-- spin_factor left volume and the share count unconsolidated; marked shares, it
-- scaled them by the spin as well.
--
-- The key becomes (security_id, action_type, ex_date, split_kind): one share split
-- and one spin factor at most per ex-date, and one dividend (a dividend's kind is
-- always 'shares', 0048's ck_corp_action_spin_factor_split).
--
-- Readers. The adjustment engine already multiplies every split on a date into the
-- price factor and skips a spin factor for volume and a same-day dividend's basis,
-- and the share-count readers (0048) skip it, so none changes here. The writers that
-- named the old key in ON CONFLICT name the new one (fafnir.db.repository); a loader
-- writes the row its own source holds on the date, or the 'shares' row.
--
-- ops.operator_override allowed one active edit of each operation per key
-- (ux_operator_override_active, 0025). An operator who replaces a vendor's combined
-- row (MSI's 400:1617 is 1-for-7 times the spin factor) deletes it and adds two
-- rows on its date, a share split and a spin factor, so an active 'add' is now one
-- per key and kind: the kind its row was written with (detail.row.split_kind, which
-- add_operator_action has recorded since 0048; 'shares' when absent). A 'delete'
-- stays one per key.
--
-- No row changes. Privileges: none; a constraint and an index are no objects to
-- grant.

BEGIN;

ALTER TABLE core.corporate_action
    DROP CONSTRAINT corporate_action_security_id_action_type_ex_date_key;

ALTER TABLE core.corporate_action
    ADD CONSTRAINT ux_corporate_action_key
        UNIQUE (security_id, action_type, ex_date, split_kind);

COMMENT ON TABLE core.corporate_action IS
    'Split and cash-dividend events. Grain: (security_id, action_type, ex_date, '
    'split_kind): a share split and a spin factor may share an ex-date (0070, #392). '
    'Feeds core.adjustment_factor.';

DROP INDEX ops.ux_operator_override_active;

-- One active edit of each kind per key, as 0025, and an 'add' per kind of row.
CREATE UNIQUE INDEX ux_operator_override_active
    ON ops.operator_override
       (security_id, target, COALESCE(action_type, ''), key_date, operation,
        (CASE WHEN operation = 'add'
              THEN COALESCE(detail->'row'->>'split_kind', 'shares')
              ELSE '' END))
    WHERE revoked_at IS NULL;

COMMIT;
