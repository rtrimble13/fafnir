-- 0073_security_cik_change.up.sql
-- Let a person correct a security's master CIK, and keep the loaders from undoing it.
--
-- core.security.cik is what the vendor profile said when the security was minted,
-- and the FMP security-master load writes `COALESCE(<FMP's CIK>, cik)` on every pass.
-- A ticker reused by another registrant leaves the old row with the new holder's
-- CIK: old Healthcare Realty (security 13189, EDGAR CIK 899749) carried today's
-- Healthcare Realty's (1360604, formerly Healthcare Trust of America) after the
-- 2022 merger moved the HR ticker. fafnir reads the Sharadar row's CIK where one is
-- linked (#319), but core.security.cik is what `duk ph cik:`, the MCP profile and
-- `security_cik_conflict` read, and no command could correct it.
--
--   ops.security_cik_change
--       One row per CIK a person set with `fafnir security set-cik`: the security,
--       the CIK it had and the one it was given, the note (the evidence) and who.
--       No foreign key, as ops.split_kind_change: a merge must not be blocked by
--       the record, nor take it with it.
--
--   Readers. A security with a row here keeps its CIK: the FMP security-master
--   upsert and a cross-vendor merge's identity adoption leave core.security.cik as
--   it is (fafnir.db.repository, _CIK_OPERATOR_HELD). That is code, not this
--   migration; until it is deployed with it, nothing writes the table.
--
-- Nothing here changes a row: the table starts empty.
--
-- Privileges: the table takes 0001's and 0021's default privileges, as every ops
-- table.

BEGIN;

CREATE TABLE ops.security_cik_change (
    change_id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    -- No foreign key, as ops.split_kind_change: a merge or a descope must not be
    -- blocked by the record, nor take it with them.
    security_id      BIGINT NOT NULL,
    old_cik          TEXT,
    new_cik          TEXT   NOT NULL,
    ingestion_run_id BIGINT,
    note             TEXT   NOT NULL,
    created_by       TEXT   NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_security_cik_change_cik CHECK (new_cik ~ '^[0-9]{10}$'),
    CONSTRAINT ck_security_cik_change_differs
        CHECK (old_cik IS NULL OR old_cik <> new_cik),
    CONSTRAINT ck_security_cik_change_note CHECK (btrim(note) <> ''),
    CONSTRAINT ck_security_cik_change_by CHECK (btrim(created_by) <> '')
);

CREATE INDEX ix_security_cik_change_security
    ON ops.security_cik_change (security_id, change_id);

COMMENT ON TABLE ops.security_cik_change IS
    'Every master CIK a person set (0073): `fafnir security set-cik`, with the CIK '
    'the security had, the note and who. Grain: change_id. A security with a row '
    'here keeps its CIK: the FMP security-master load and a cross-vendor merge do '
    'not overwrite it.';
COMMENT ON COLUMN ops.security_cik_change.new_cik IS
    'Ten digits, zero-padded, as written to core.security.cik.';
COMMENT ON COLUMN ops.security_cik_change.old_cik IS
    'core.security.cik before the change, as stored (NULL when it had none).';

COMMIT;
