-- 0057_indicators.up.sql
-- The economic indicator registry and its storage (ADR 0031, ADR 0032; milestone
-- EI-2 of doc/plans/indicators-roadmap.md, rtrimble13/fafnir#333). R-IDs EI-R1,
-- EI-R2, EI-R4, EI-R7.
--
-- Numbered 0057: it merged as a second 0056 beside 0056_panel_bars, which fafnir
-- 3.23.0 had already released, and was renumbered before any release carried it
-- (fafnir 3.24.0). A database that recorded this file as 0056 is re-stamped as 0057
-- by the migration runner (fafnir.db.migrate.RENUMBERED), with no schema change.
--
-- fafnir is to hold the U.S. leading, coincident and lagging indicators with their
-- revision history. This migration creates where they go, and writes no row into
-- any of it: a series is added by editing doc/indicators/inventory.toml and running
-- `fafnir indicators sync` (ADR 0031 §2), never by a migration. The loader that
-- fills the vintage, landing and calendar tables is EI-3's.
--
--   core.indicator_release          a source's release (FRED's release id)
--   core.indicator_series           the registry: one row per series
--   core.indicator_event            append-only audit: one row per registry change
--   core.indicator_lifecycle        active / retired, effective-dated
--   core.indicator_classification   panel records, canonical and empirical,
--                                   effective-dated
--   landing.economic_payload        one row per dismal document, as landed
--   core.indicator_release_date     a release's dates (its calendar)
--   core.indicator_vintage          ALFRED's realtime periods: one row per value
--                                   as it was current from a date
--   core.nber_turn_announcement     when NBER announced each peak and trough
--   core.fn_indicator_purge(...)    the operator's purge: the one path that deletes
--
-- Beside the Treasury tables, not in them (ADR 0031 §1)
-- -----------------------------------------------------
-- Migration 0050's objects (core.economic_series, core.economic_observation, the
-- mart.v_treasury_rate* views, mart.fn_treasury_rate_as_of, mart.fn_risk_free) are
-- not altered, and nothing here reads or writes them. The rate loader and the rate
-- DQ checks read only those tables, so no indicator row can reach them. A test
-- (test/fafnir/test_indicators_treasury_regression.py) holds the Treasury reads,
-- `duk yc -S db` and the rate checks to byte-identical output before and after this
-- migration, with and without indicator rows present.
--
-- Append-only, by trigger (ADR 0032 §1)
-- -------------------------------------
-- The vintages, the landed documents, the lifecycle and classification records and
-- the event log are history. UPDATE is refused on all five. DELETE is refused on
-- all five, with one exception: core.fn_indicator_purge, the operator's purge
-- (ADR 0031 §3), sets the transaction-local setting fafnir.indicator_purge to the
-- id of the one series it deletes, and the triggers let that series' rows go and
-- no other. The event log is never deleted, not even by a purge: the purge's own
-- event is the record that the series existed. The setting is a guard against a
-- mistaken DELETE, not a security boundary: the boundary is the roles. Only
-- fafnir_ingest (the operator's CLI) can write here at all, and fafnir_ops, the
-- tier an agent connects as (ADR 0010), can only read. TRUNCATE is not granted to
-- any fafnir role.
--
-- Lifecycle and classification records are also appended in date order: a new
-- record must be effective after every record of its series (of its basis, for a
-- classification). A record dated between two others would change what an as-of
-- read in that interval already showed. The first records of a series are
-- effective from '-infinity': a classification is a choice of method that holds
-- for the series' whole history until a dated change says otherwise (doc/
-- operations.md, "The indicator registry").
--
-- Privileges
-- ----------
-- The tables take 0001's and 0021's default privileges, as 0050's did:
-- fafnir_ingest SELECT, INSERT, UPDATE, DELETE (the triggers above narrow the last
-- two); fafnir_read SELECT on core; fafnir_ops SELECT on core and landing;
-- fafnir_app nothing (it has no USAGE on core or landing: the indicator reads are
-- mart objects, EI-4). The trigger functions are callable by no role, and the
-- purge function by fafnir_ingest only.

BEGIN;

-- ---------------------------------------------------------------------------
-- core.indicator_release
-- ---------------------------------------------------------------------------
CREATE TABLE core.indicator_release (
    release_id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source             TEXT NOT NULL
                       CONSTRAINT ck_indicator_release_source
                           CHECK (source IN ('fred', 'bls', 'bea')),
    source_release_id  TEXT NOT NULL,
    name               TEXT,
    link               TEXT,
    press_release      BOOLEAN,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ux_indicator_release UNIQUE (source, source_release_id)
);

COMMENT ON TABLE core.indicator_release IS
    'A source''s release: the publication a series'' values come out in (FRED''s '
    'release, for example the Employment Situation). Grain: release_id (one row per '
    'source and source release id). Written by `fafnir indicators sync` from the '
    'inventory''s release_id, and by the loader from dismal''s series-release '
    'document (EI-3). ADR 0032 §1.';
COMMENT ON COLUMN core.indicator_release.release_id IS
    'fafnir''s id for the release. Not the source''s: see source_release_id.';
COMMENT ON COLUMN core.indicator_release.source IS 'Who publishes it: fred, bls or bea.';
COMMENT ON COLUMN core.indicator_release.source_release_id IS
    'The release''s id at the source, as text (FRED''s numeric release id: 50 is '
    'the Employment Situation).';
COMMENT ON COLUMN core.indicator_release.name IS
    'The release''s name, as the source gives it. NULL until a series-release '
    'document has been read for it (EI-3).';
COMMENT ON COLUMN core.indicator_release.link IS
    'The source''s link for the release, as given. NULL when it gives none or none '
    'has been read.';
COMMENT ON COLUMN core.indicator_release.press_release IS
    'FRED''s press_release flag: whether the release is a press release. NULL until '
    'read.';
COMMENT ON COLUMN core.indicator_release.created_at IS 'When the row was first written.';
COMMENT ON COLUMN core.indicator_release.updated_at IS
    'When the row last changed (its name or link read from the source).';

-- ---------------------------------------------------------------------------
-- core.indicator_series: the registry
-- ---------------------------------------------------------------------------
CREATE TABLE core.indicator_series (
    indicator_id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code                 TEXT NOT NULL
                         CONSTRAINT ck_indicator_series_code
                             CHECK (code ~ '^[A-Z][A-Z0-9_]{0,63}$'),
    source               TEXT NOT NULL
                         CONSTRAINT ck_indicator_series_source
                             CHECK (source IN ('fred', 'bls', 'bea', 'derived')),
    source_code          TEXT,
    title                TEXT NOT NULL,
    units                TEXT,
    frequency            TEXT NOT NULL
                         CONSTRAINT ck_indicator_series_frequency
                             CHECK (frequency IN ('D', 'W', 'M', 'Q')),
    seasonal_adjustment  TEXT,
    geography            TEXT NOT NULL
                         CONSTRAINT ck_indicator_series_geography
                             CHECK (geography ~ '^[A-Z]{2}$'),
    tier                 TEXT NOT NULL
                         CONSTRAINT ck_indicator_series_tier
                             CHECK (tier IN ('core', 'extended')),
    licence              TEXT NOT NULL
                         CONSTRAINT ck_indicator_series_licence
                             CHECK (licence IN ('public', 'third_party', 'derived')),
    licence_note         TEXT,
    release_id           BIGINT REFERENCES core.indicator_release (release_id),
    release_time_et      TIME,
    lag_rule_days        INTEGER
                         CONSTRAINT ck_indicator_series_lag_rule
                             CHECK (lag_rule_days IS NULL
                                    OR (lag_rule_days > 0 AND lag_rule_days % 7 = 0)),
    bound_low            NUMERIC,
    bound_high           NUMERIC,
    derivation           TEXT,
    derivation_version   INTEGER
                         CONSTRAINT ck_indicator_series_derivation_version
                             CHECK (derivation_version IS NULL OR derivation_version > 0),
    inputs               TEXT[],
    composite_of         TEXT
                         CONSTRAINT ck_indicator_series_composite_of
                             CHECK (composite_of IN ('leading', 'coincident', 'lagging')),
    base_year            INTEGER
                         CONSTRAINT ck_indicator_series_base_year
                             CHECK (base_year BETWEEN 1900 AND 2100),
    min_member_share     NUMERIC
                         CONSTRAINT ck_indicator_series_min_member_share
                             CHECK (min_member_share > 0 AND min_member_share <= 1),
    composite            TEXT
                         CONSTRAINT ck_indicator_series_composite
                             CHECK (composite IN ('leading', 'coincident', 'lagging')),
    composite_basis      TEXT
                         CONSTRAINT ck_indicator_series_composite_basis
                             CHECK (composite_basis IN ('level', 'yoy')),
    composite_change     TEXT
                         CONSTRAINT ck_indicator_series_composite_change
                             CHECK (composite_change IN ('sym_pct', 'diff')),
    sign                 SMALLINT
                         CONSTRAINT ck_indicator_series_sign CHECK (sign IN (1, -1)),
    note                 TEXT,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ux_indicator_series_code UNIQUE (code),
    -- A fetched series names its id at the source; a derived one has none.
    CONSTRAINT ck_indicator_series_source_code
        CHECK ((source = 'derived') = (source_code IS NULL)),
    CONSTRAINT ux_indicator_series_source_code UNIQUE (source, source_code),
    -- A derived series says how it is derived; nothing else carries a derivation.
    CONSTRAINT ck_indicator_series_derived
        CHECK ((source = 'derived') = (derivation IS NOT NULL)),
    CONSTRAINT ck_indicator_series_derived_parts
        CHECK (source = 'derived'
               OR (derivation_version IS NULL AND inputs IS NULL
                   AND composite_of IS NULL)),
    -- A composite carries its base year and minimum share of members, and only it.
    CONSTRAINT ck_indicator_series_composite_parts
        CHECK ((composite_of IS NULL) = (base_year IS NULL)
               AND (composite_of IS NULL) = (min_member_share IS NULL)),
    -- Bounds come as a pair, low below high.
    CONSTRAINT ck_indicator_series_bounds
        CHECK ((bound_low IS NULL) = (bound_high IS NULL)
               AND (bound_low IS NULL OR bound_low < bound_high)),
    -- A composite member says how it enters (basis, change, sign).
    CONSTRAINT ck_indicator_series_member
        CHECK ((composite IS NULL) = (composite_basis IS NULL)
               AND (composite IS NULL) = (composite_change IS NULL)
               AND (composite IS NULL OR sign IS NOT NULL)),
    CONSTRAINT ck_indicator_series_release_time
        CHECK (release_time_et IS NULL OR release_id IS NOT NULL)
);

COMMENT ON TABLE core.indicator_series IS
    'The economic indicator registry (ADR 0031). Grain: indicator_id (one row per '
    'series; code is its name). Its desired state is doc/indicators/inventory.toml; '
    '`fafnir indicators sync` applies it, one core.indicator_event per change. A '
    'migration never writes a row here (EI-R7). Separate from core.economic_series, '
    'which holds the Treasury rates (ADR 0027).';
COMMENT ON COLUMN core.indicator_series.indicator_id IS
    'fafnir''s id for the series. Stable for its life; a purged series'' id is not '
    'reused.';
COMMENT ON COLUMN core.indicator_series.code IS
    'fafnir''s code: PAYEMS, T10Y3M, EI_LEADING. Upper case, digits and underscores. '
    'Never changes, and never names a different series.';
COMMENT ON COLUMN core.indicator_series.source IS
    'Where the values come from: fred (FRED and ALFRED, through dismal), bls, bea '
    '(the agencies, through dismal, only where FRED lacks a series; ADR 0034), or '
    'derived (computed by fafnir: a spread, a ratio or a composite). One source per '
    'series. Never changes.';
COMMENT ON COLUMN core.indicator_series.source_code IS
    'The series id at the source (FRED''s PAYEMS). NULL for a derived series. Never '
    'changes.';
COMMENT ON COLUMN core.indicator_series.title IS
    'The title, as the source states it (for a derived series, fafnir''s), from the '
    'inventory.';
COMMENT ON COLUMN core.indicator_series.units IS
    'The units, as the source states them. A fetched series'' units are recorded '
    'from the source''s metadata by the loader and checked nightly '
    '(indicator_metadata_drift, EI-3/EI-5); a derived series'' are the inventory''s '
    '(pct_points, ratio). NULL until known.';
COMMENT ON COLUMN core.indicator_series.frequency IS
    'D, W, M or Q, as the source states it; M for a composite (ADR 0033 §5). Sets '
    'each value''s period_end. Never changes.';
COMMENT ON COLUMN core.indicator_series.seasonal_adjustment IS
    'The seasonal adjustment, as the source states it (FRED''s SA, NSA, SAAR). '
    'Recorded like units. NULL until known, and for a derived series.';
COMMENT ON COLUMN core.indicator_series.geography IS
    'The economy the series describes, ISO 3166 alpha-2: US for every series in v1 '
    '(ADR 0034 §6). Never changes.';
COMMENT ON COLUMN core.indicator_series.tier IS
    'core (the v1 panels) or extended (later additions through the add-series '
    'workflow).';
COMMENT ON COLUMN core.indicator_series.licence IS
    'public (a U.S. government work or equivalent), third_party (a copyrighted series '
    'FRED redistributes: served to the owner''s own keys only, never exported), or '
    'derived (computed by fafnir; as restrictive as its most restrictive input). '
    'ADR 0034 §4.';
COMMENT ON COLUMN core.indicator_series.licence_note IS
    'What the licence allows, as the owner read the terms. NULL when none is '
    'recorded.';
COMMENT ON COLUMN core.indicator_series.release_id IS
    'The source release that publishes the series (core.indicator_release). NULL '
    'until known, and for a derived series.';
COMMENT ON COLUMN core.indicator_series.release_time_et IS
    'The release''s usual time of day, US Eastern (08:30 for the Employment '
    'Situation). Sets a vintage''s available_at. NULL where it is not known: '
    'available_at is then NULL too.';
COMMENT ON COLUMN core.indicator_series.lag_rule_days IS
    'The lag rule (ADR 0032 §2): days after period_end from which a back-history '
    'value is treated as available, set from the series'' longest first-release lag '
    'measured over ALFRED''s coverage plus seven days, rounded up to a week (so a '
    'multiple of 7). Required before a fetched series can be active; never read for '
    'a derived series, whose availability is its inputs''. NULL until set.';
COMMENT ON COLUMN core.indicator_series.bound_low IS
    'The hard lower bound, in the series'' units: a value below it raises '
    'indicator_out_of_range (EI-5). Set with bound_high; required before the series '
    'can be active. NULL until set.';
COMMENT ON COLUMN core.indicator_series.bound_high IS
    'The hard upper bound, in the series'' units. Set with bound_low, and above it.';
COMMENT ON COLUMN core.indicator_series.derivation IS
    'For a derived series, how it is derived: an expression over its inputs '
    '(DGS10 - DFF, TOTALSL / PI), or a composite''s method (cb_style_v1). NULL for a '
    'fetched series.';
COMMENT ON COLUMN core.indicator_series.derivation_version IS
    'The version of a derived spread''s or ratio''s derivation. A change of method is '
    'a new version, never a rewrite (ADR 0033). NULL for a fetched series and for a '
    'composite, whose method name carries its version (cb_style_v1).';
COMMENT ON COLUMN core.indicator_series.inputs IS
    'A derived series'' inputs, each as kind:code: treasury:DGS10 (a row of '
    'core.economic_series, read through mart.v_treasury_rate) or indicator:DFF (a '
    'series here). NULL for a fetched series and for a composite, whose members name '
    'it in their composite column.';
COMMENT ON COLUMN core.indicator_series.composite_of IS
    'For a composite (EI_LEADING, EI_COINCIDENT, EI_LAGGING), the panel it is the '
    'composite of. NULL for every other series.';
COMMENT ON COLUMN core.indicator_series.base_year IS
    'A composite''s base year: the index is 100 at that year''s average (2016; '
    'ADR 0033 §5). NULL for every other series.';
COMMENT ON COLUMN core.indicator_series.min_member_share IS
    'A composite''s minimum share of members with a value for a month to be computed '
    '(0.5; ADR 0033 §5). NULL for every other series.';
COMMENT ON COLUMN core.indicator_series.composite IS
    'The composite this series is a member of: leading, coincident or lagging. NULL '
    'for a series in no composite.';
COMMENT ON COLUMN core.indicator_series.composite_basis IS
    'How a member enters its composite: level, or yoy (year-on-year change). NULL '
    'for a series in no composite.';
COMMENT ON COLUMN core.indicator_series.composite_change IS
    'A member''s monthly change: sym_pct (the symmetric percent change, for a level) '
    'or diff (the difference, for a percent or an index of balance). NULL for a '
    'series in no composite.';
COMMENT ON COLUMN core.indicator_series.sign IS
    '+1 procyclical, -1 countercyclical (inverted in its composite: initial claims). '
    'NULL where the inventory states none (labels, inputs).';
COMMENT ON COLUMN core.indicator_series.note IS 'Free text from the inventory.';
COMMENT ON COLUMN core.indicator_series.created_at IS
    'When the series was added (its add event''s time).';
COMMENT ON COLUMN core.indicator_series.updated_at IS
    'When the row last changed (an update event).';

CREATE FUNCTION core.tg_indicator_series_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF current_setting('fafnir.indicator_purge', true) IS DISTINCT FROM
           OLD.indicator_id::text THEN
            RAISE EXCEPTION
                'indicator % cannot be deleted: retire it (fafnir indicators retire); '
                'only the operator''s purge deletes a series (ADR 0031 §3)', OLD.code
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN OLD;
    END IF;
    IF (NEW.code, NEW.source, NEW.source_code, NEW.frequency, NEW.geography)
       IS DISTINCT FROM
       (OLD.code, OLD.source, OLD.source_code, OLD.frequency, OLD.geography) THEN
        RAISE EXCEPTION
            'indicator %: its code, source, source code, frequency and geography '
            'never change; a different series is a new code (ADR 0031)', OLD.code
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER tg_indicator_series_guard
    BEFORE UPDATE OR DELETE ON core.indicator_series
    FOR EACH ROW EXECUTE FUNCTION core.tg_indicator_series_guard();

-- ---------------------------------------------------------------------------
-- core.indicator_event: the audit log
-- ---------------------------------------------------------------------------
CREATE TABLE core.indicator_event (
    event_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    occurred_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor             TEXT NOT NULL
                      CONSTRAINT ck_indicator_event_actor CHECK (btrim(actor) <> ''),
    authorisation     TEXT,
    command           TEXT NOT NULL
                      CONSTRAINT ck_indicator_event_command
                          CHECK (command IN ('sync', 'add', 'retire', 'reclassify',
                                             'purge')),
    action            TEXT NOT NULL
                      CONSTRAINT ck_indicator_event_action
                          CHECK (action IN ('add', 'update', 'retire', 'reactivate',
                                            'reclassify', 'purge')),
    code              TEXT NOT NULL,
    indicator_id      BIGINT,
    change            JSONB NOT NULL,
    reason            TEXT NOT NULL
                      CONSTRAINT ck_indicator_event_reason CHECK (btrim(reason) <> ''),
    pull_request      INTEGER
                      CONSTRAINT ck_indicator_event_pull_request
                          CHECK (pull_request > 0),
    inventory_commit  TEXT
                      CONSTRAINT ck_indicator_event_inventory_commit
                          CHECK (inventory_commit ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'),
    -- A sync applies a committed file, and says which commit.
    CONSTRAINT ck_indicator_event_sync_commit
        CHECK (command <> 'sync' OR inventory_commit IS NOT NULL)
);

CREATE INDEX ix_indicator_event_code ON core.indicator_event (code, event_id);

COMMENT ON TABLE core.indicator_event IS
    'Every change to the indicator registry, append-only (ADR 0031 §1, EI-R4). '
    'Grain: event_id. One row per change to one series: its add, an update of its '
    'fields, a retirement or reactivation, a reclassification, or its purge. Never '
    'updated or deleted, not even by a purge, so "why is this series here, and since '
    'when" always has an answer.';
COMMENT ON COLUMN core.indicator_event.event_id IS 'The event''s id, in the order written.';
COMMENT ON COLUMN core.indicator_event.occurred_at IS 'When the change was written.';
COMMENT ON COLUMN core.indicator_event.actor IS
    'Who ran the command: the operator''s login, or the agent''s (ADR 0010).';
COMMENT ON COLUMN core.indicator_event.authorisation IS
    'For a change an agent made, the owner''s authorisation for it, as stated with '
    '--authorised-by. NULL for the operator''s own change.';
COMMENT ON COLUMN core.indicator_event.command IS
    'The command that wrote it: sync (from the inventory file), add, retire, '
    'reclassify (an operator''s single change, which the inventory must then follow), '
    'or purge.';
COMMENT ON COLUMN core.indicator_event.action IS
    'What changed: add (the series, its first lifecycle and classification records), '
    'update (fields of core.indicator_series), retire, reactivate (a lifecycle '
    'record), reclassify (classification records), purge (the series'' rows '
    'deleted).';
COMMENT ON COLUMN core.indicator_event.code IS
    'The series'' code. Kept as text so that the event outlives a purge.';
COMMENT ON COLUMN core.indicator_event.indicator_id IS
    'The series'' indicator_id when the event was written. No foreign key: a purged '
    'series'' events stay.';
COMMENT ON COLUMN core.indicator_event.change IS
    'The change as JSON: for an add the fields written; for an update each changed '
    'field''s before and after; for a lifecycle or classification change the record '
    'written; for a purge the rows deleted per table.';
COMMENT ON COLUMN core.indicator_event.reason IS 'Why, as given with --reason. Never empty.';
COMMENT ON COLUMN core.indicator_event.pull_request IS
    'The pull request that reviewed the inventory change, as given with --pr. NULL '
    'for a single change made ahead of its pull request.';
COMMENT ON COLUMN core.indicator_event.inventory_commit IS
    'The git commit of doc/indicators/inventory.toml that a sync applied (40 or 64 '
    'hex digits). Required for a sync; NULL for a single change, which the file '
    'does not yet hold.';

CREATE FUNCTION core.tg_indicator_event_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION
        'core.indicator_event is append-only: an event is never % (ADR 0031)',
        CASE TG_OP WHEN 'UPDATE' THEN 'updated' ELSE 'deleted' END
        USING ERRCODE = 'restrict_violation';
END
$$;

CREATE TRIGGER tg_indicator_event_immutable
    BEFORE UPDATE OR DELETE ON core.indicator_event
    FOR EACH ROW EXECUTE FUNCTION core.tg_indicator_event_immutable();

-- The shared rule of the append-only tables below: no UPDATE, and a DELETE only of
-- the series core.fn_indicator_purge is purging. Each of those tables has an
-- indicator_id column; a landed document with none (a release calendar) can never
-- be deleted.
CREATE FUNCTION core.tg_indicator_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION
            '%.% is append-only: a row is never updated (ADR 0032 §1). A correction '
            'is a new row', TG_TABLE_SCHEMA, TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.indicator_id IS NULL
       OR current_setting('fafnir.indicator_purge', true) IS DISTINCT FROM
          OLD.indicator_id::text THEN
        RAISE EXCEPTION
            '%.% is append-only: a row is deleted only by the operator''s purge of '
            'its series (fafnir indicators purge; ADR 0031 §3)',
            TG_TABLE_SCHEMA, TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN OLD;
END
$$;

-- ---------------------------------------------------------------------------
-- core.indicator_lifecycle
-- ---------------------------------------------------------------------------
CREATE TABLE core.indicator_lifecycle (
    lifecycle_id    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    indicator_id    BIGINT NOT NULL REFERENCES core.indicator_series (indicator_id),
    state           TEXT NOT NULL
                    CONSTRAINT ck_indicator_lifecycle_state
                        CHECK (state IN ('active', 'retired')),
    effective_from  DATE NOT NULL
                    CONSTRAINT ck_indicator_lifecycle_effective
                        CHECK (effective_from <> 'infinity'::date),
    event_id        BIGINT NOT NULL REFERENCES core.indicator_event (event_id),
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ux_indicator_lifecycle UNIQUE (indicator_id, effective_from)
);

COMMENT ON TABLE core.indicator_lifecycle IS
    'Each series'' lifecycle, append-only (ADR 0031 §3). Grain: (indicator_id, '
    'effective_from). The state on a date is the latest row on or before it. Retire '
    'is a row: loading stops from its date, and the series'' vintages, '
    'classification history and past panel membership stay. Reactivate is a new '
    'active row.';
COMMENT ON COLUMN core.indicator_lifecycle.lifecycle_id IS 'The record''s id.';
COMMENT ON COLUMN core.indicator_lifecycle.indicator_id IS 'The series.';
COMMENT ON COLUMN core.indicator_lifecycle.state IS 'active or retired.';
COMMENT ON COLUMN core.indicator_lifecycle.effective_from IS
    'The first date the state holds. ''-infinity'' for a series'' first record, which '
    'holds over its whole history; a later record is effective after every earlier '
    'one of its series (trigger).';
COMMENT ON COLUMN core.indicator_lifecycle.event_id IS
    'The event that wrote the record (core.indicator_event).';
COMMENT ON COLUMN core.indicator_lifecycle.recorded_at IS 'When the record was written.';

CREATE FUNCTION core.tg_indicator_lifecycle_in_order() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_latest DATE;
BEGIN
    SELECT max(effective_from) INTO v_latest
      FROM core.indicator_lifecycle WHERE indicator_id = NEW.indicator_id;
    IF v_latest IS NOT NULL AND NEW.effective_from <= v_latest THEN
        RAISE EXCEPTION
            'indicator % lifecycle: a record effective % is not after the latest '
            '(%); history is appended in date order, never rewritten (ADR 0031)',
            NEW.indicator_id, NEW.effective_from, v_latest
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER tg_indicator_lifecycle_in_order
    BEFORE INSERT ON core.indicator_lifecycle
    FOR EACH ROW EXECUTE FUNCTION core.tg_indicator_lifecycle_in_order();
CREATE TRIGGER tg_indicator_lifecycle_append_only
    BEFORE UPDATE OR DELETE ON core.indicator_lifecycle
    FOR EACH ROW EXECUTE FUNCTION core.tg_indicator_append_only();

-- ---------------------------------------------------------------------------
-- core.indicator_classification
-- ---------------------------------------------------------------------------
CREATE TABLE core.indicator_classification (
    classification_id  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    indicator_id       BIGINT NOT NULL REFERENCES core.indicator_series (indicator_id),
    basis              TEXT NOT NULL
                       CONSTRAINT ck_indicator_classification_basis
                           CHECK (basis IN ('canonical', 'empirical')),
    panel              TEXT
                       CONSTRAINT ck_indicator_classification_panel
                           CHECK (panel IN ('leading', 'coincident', 'lagging', 'none',
                                            'label')),
    source             TEXT NOT NULL,
    method             TEXT,
    evidence           JSONB,
    is_record_of_use   BOOLEAN NOT NULL,
    effective_from     DATE NOT NULL
                       CONSTRAINT ck_indicator_classification_effective
                           CHECK (effective_from <> 'infinity'::date),
    event_id           BIGINT NOT NULL REFERENCES core.indicator_event (event_id),
    recorded_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ux_indicator_classification UNIQUE (indicator_id, basis, effective_from),
    -- A canonical record states a panel and carries no measurement.
    CONSTRAINT ck_indicator_classification_canonical
        CHECK (basis <> 'canonical'
               OR (panel IS NOT NULL AND method IS NULL AND evidence IS NULL)),
    -- An empirical record names its method and carries its evidence.
    CONSTRAINT ck_indicator_classification_empirical
        CHECK (basis <> 'empirical' OR (method IS NOT NULL AND evidence IS NOT NULL)),
    -- The record a panel read uses states a panel.
    CONSTRAINT ck_indicator_classification_of_use
        CHECK (NOT is_record_of_use OR panel IS NOT NULL)
);

COMMENT ON TABLE core.indicator_classification IS
    'Each series'' classification records, append-only (ADR 0031 §4). Grain: '
    '(indicator_id, basis, effective_from). A series carries a canonical record (the '
    'Conference Board''s list, a paper) and, where measured, an empirical one '
    '(fafnir''s turning-point measurement). A panel read as of T uses the record of '
    'use in force at T: the latest with effective_from on or before T. '
    'Reclassification is a new record from a date and never edits an old one. A '
    'composite has no record: it is the composite of its panel (composite_of).';
COMMENT ON COLUMN core.indicator_classification.classification_id IS 'The record''s id.';
COMMENT ON COLUMN core.indicator_classification.indicator_id IS 'The series.';
COMMENT ON COLUMN core.indicator_classification.basis IS
    'canonical (a published list or paper) or empirical (fafnir''s measurement).';
COMMENT ON COLUMN core.indicator_classification.panel IS
    'leading, coincident or lagging; none for a supporting input (PI, DFF); label '
    'for an evaluation-only series (USREC), which panel reads exclude unless it is '
    'named. One panel at a time. NULL only on an empirical record that concludes no '
    'panel: the inventory records the evidence and not a panel drawn from it.';
COMMENT ON COLUMN core.indicator_classification.source IS
    'Where the classification comes from: for a canonical record the inventory''s '
    'canonical field (CB LEI, literature, substitute for ISM new orders); for an '
    'empirical record, fafnir.';
COMMENT ON COLUMN core.indicator_classification.method IS
    'For an empirical record, the method and its version as one name (tp-phase0, '
    'doc/plans/indicators-current-state.md). NULL for a canonical record.';
COMMENT ON COLUMN core.indicator_classification.evidence IS
    'For an empirical record, the measurement as the inventory states it: the median '
    'turn in months at NBER peaks and troughs (negative a lead) and the number of '
    'turns found (peaks_median, peaks_n, troughs_median, troughs_n). Measured on '
    'revised data; evidence for a classification, not a dating rule. NULL for a '
    'canonical record.';
COMMENT ON COLUMN core.indicator_classification.is_record_of_use IS
    'Whether panel reads use this record. In v1 the canonical record is the record '
    'of use; the owner chooses otherwise where the two disagree (ADR 0031 §4).';
COMMENT ON COLUMN core.indicator_classification.effective_from IS
    'The first date the record holds. ''-infinity'' for a series'' first records; a '
    'later record is effective after every earlier one of its series and basis '
    '(trigger), so a reclassification at D leaves every read before D unchanged.';
COMMENT ON COLUMN core.indicator_classification.event_id IS
    'The event that wrote the record (core.indicator_event).';
COMMENT ON COLUMN core.indicator_classification.recorded_at IS 'When the record was written.';

CREATE FUNCTION core.tg_indicator_classification_in_order() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_latest DATE;
BEGIN
    SELECT max(effective_from) INTO v_latest
      FROM core.indicator_classification
     WHERE indicator_id = NEW.indicator_id AND basis = NEW.basis;
    IF v_latest IS NOT NULL AND NEW.effective_from <= v_latest THEN
        RAISE EXCEPTION
            'indicator % % classification: a record effective % is not after the '
            'latest (%); history is appended in date order, never rewritten '
            '(ADR 0031 §4)', NEW.indicator_id, NEW.basis, NEW.effective_from, v_latest
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER tg_indicator_classification_in_order
    BEFORE INSERT ON core.indicator_classification
    FOR EACH ROW EXECUTE FUNCTION core.tg_indicator_classification_in_order();
CREATE TRIGGER tg_indicator_classification_append_only
    BEFORE UPDATE OR DELETE ON core.indicator_classification
    FOR EACH ROW EXECUTE FUNCTION core.tg_indicator_append_only();

-- ---------------------------------------------------------------------------
-- landing.economic_payload
-- ---------------------------------------------------------------------------
CREATE TABLE landing.economic_payload (
    landing_id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source            TEXT NOT NULL
                      CONSTRAINT ck_economic_payload_source
                          CHECK (source IN ('fred', 'bls', 'bea')),
    contract          TEXT NOT NULL,
    contract_version  INTEGER NOT NULL
                      CONSTRAINT ck_economic_payload_contract_version
                          CHECK (contract_version > 0),
    dismal_version    TEXT NOT NULL,
    indicator_id      BIGINT REFERENCES core.indicator_series (indicator_id),
    release_id        BIGINT REFERENCES core.indicator_release (release_id),
    subject           TEXT NOT NULL,
    payload           JSONB NOT NULL,
    payload_sha256    TEXT NOT NULL
                      CONSTRAINT ck_economic_payload_sha256
                          CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    bytes             BIGINT NOT NULL
                      CONSTRAINT ck_economic_payload_bytes CHECK (bytes > 0),
    ingestion_run_id  BIGINT NOT NULL REFERENCES ops.ingestion_run (ingestion_run_id),
    landed_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- A document is about a series (its vintages, its release) or a release (its
    -- calendar).
    CONSTRAINT ck_economic_payload_subject
        CHECK (indicator_id IS NOT NULL OR release_id IS NOT NULL)
);

CREATE INDEX ix_economic_payload_indicator
    ON landing.economic_payload (indicator_id, landed_at DESC)
    WHERE indicator_id IS NOT NULL;
CREATE INDEX ix_economic_payload_release
    ON landing.economic_payload (release_id, landed_at DESC)
    WHERE release_id IS NOT NULL;
CREATE INDEX ix_economic_payload_sha256 ON landing.economic_payload (payload_sha256);

COMMENT ON TABLE landing.economic_payload IS
    'Every document dismal returned for an indicator load, as landed, append-only '
    '(ADR 0032 §1, ADR 0035 §1). Grain: landing_id (one row per dismal response). '
    'Core rows are parsed from the landed document, never from the live response, '
    'so a re-parse needs no vendor call (EI-R4). Written by the loader (EI-3); '
    'deleted only by the purge of its series.';
COMMENT ON COLUMN landing.economic_payload.landing_id IS
    'The document''s id. A vintage names the document it came from by it.';
COMMENT ON COLUMN landing.economic_payload.source IS 'Who dismal read: fred, bls or bea.';
COMMENT ON COLUMN landing.economic_payload.contract IS
    'The document''s contract, as it names it: dismal.fred.vintages, '
    'dismal.fred.series_release or dismal.fred.release_calendar (dismal ADR 0022).';
COMMENT ON COLUMN landing.economic_payload.contract_version IS
    'The contract''s version, as the document names it. The loader refuses one it '
    'does not know (ADR 0035 §1).';
COMMENT ON COLUMN landing.economic_payload.dismal_version IS
    'The dismal release that wrote the document, as the document names it.';
COMMENT ON COLUMN landing.economic_payload.indicator_id IS
    'The series the document is about (a vintages or series-release document). NULL '
    'for a release calendar.';
COMMENT ON COLUMN landing.economic_payload.release_id IS
    'The release the document is about (a release calendar). NULL for a series''s '
    'vintages.';
COMMENT ON COLUMN landing.economic_payload.subject IS
    'The id the document names its subject by at the source: the series id (PAYEMS) '
    'or the release id (50).';
COMMENT ON COLUMN landing.economic_payload.payload IS
    'The document, as dismal wrote it. Values are the source''s text, exactly as '
    'sent: FRED''s missing-value marker "." stays ".". JSONB keeps every value and '
    'not the bytes'' whitespace or key order: payload_sha256 is the bytes'' hash.';
COMMENT ON COLUMN landing.economic_payload.payload_sha256 IS
    'SHA-256 of the document''s bytes as dismal wrote them (dismal writes the same '
    'bytes for the same answer: fixed key order, UTF-8, one trailing newline).';
COMMENT ON COLUMN landing.economic_payload.bytes IS 'The document''s size in bytes, as received.';
COMMENT ON COLUMN landing.economic_payload.ingestion_run_id IS
    'The load that landed it (ops.ingestion_run).';
COMMENT ON COLUMN landing.economic_payload.landed_at IS 'When it was written.';

CREATE TRIGGER tg_economic_payload_append_only
    BEFORE UPDATE OR DELETE ON landing.economic_payload
    FOR EACH ROW EXECUTE FUNCTION core.tg_indicator_append_only();

-- ---------------------------------------------------------------------------
-- core.indicator_release_date: the release calendar
-- ---------------------------------------------------------------------------
CREATE TABLE core.indicator_release_date (
    release_date_id   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    release_id        BIGINT NOT NULL REFERENCES core.indicator_release (release_id),
    release_date      DATE NOT NULL,
    kind              TEXT
                      CONSTRAINT ck_indicator_release_date_kind
                          CHECK (kind IN ('regular', 'annual', 'benchmark')),
    kind_source       TEXT,
    landing_id        BIGINT REFERENCES landing.economic_payload (landing_id),
    ingestion_run_id  BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    loaded_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ux_indicator_release_date UNIQUE (release_id, release_date),
    -- A kind is somebody's statement, so it says whose.
    CONSTRAINT ck_indicator_release_date_kind_source
        CHECK ((kind IS NULL) = (kind_source IS NULL))
);

COMMENT ON TABLE core.indicator_release_date IS
    'A release''s dates: its calendar (ADR 0032 §1). Grain: (release_id, '
    'release_date). From dismal''s release-calendar document (EI-3); FRED lists '
    'scheduled future dates too, and by its own note a date is a schedule, not a '
    'guarantee that data is available on it. A vintage matched to a date names it.';
COMMENT ON COLUMN core.indicator_release_date.release_date_id IS
    'The date''s id. A vintage names its release date by it.';
COMMENT ON COLUMN core.indicator_release_date.release_id IS 'The release.';
COMMENT ON COLUMN core.indicator_release_date.release_date IS
    'The date, as the source lists it. No time of day: that is the series'' '
    'release_time_et.';
COMMENT ON COLUMN core.indicator_release_date.kind IS
    'regular, annual or benchmark, from a reviewed file. NULL where nobody has said: '
    'FRED does not supply it. indicator_revision_outlier ignores a revision on an '
    'annual or benchmark date (ADR 0035 §4).';
COMMENT ON COLUMN core.indicator_release_date.kind_source IS
    'Who said what kind it is: the reviewed file and its commit. NULL with kind.';
COMMENT ON COLUMN core.indicator_release_date.landing_id IS
    'The calendar document the date came from (landing.economic_payload).';
COMMENT ON COLUMN core.indicator_release_date.ingestion_run_id IS
    'The load that wrote the date (ops.ingestion_run).';
COMMENT ON COLUMN core.indicator_release_date.loaded_at IS 'When the date was first written.';
COMMENT ON COLUMN core.indicator_release_date.updated_at IS
    'When the row last changed (its kind set).';

-- ---------------------------------------------------------------------------
-- core.indicator_vintage
-- ---------------------------------------------------------------------------
CREATE TABLE core.indicator_vintage (
    vintage_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    indicator_id        BIGINT NOT NULL REFERENCES core.indicator_series (indicator_id),
    obs_date            DATE NOT NULL,
    period_end          DATE NOT NULL,
    realtime_start      DATE NOT NULL,
    value_text          TEXT NOT NULL,
    value               NUMERIC,
    vintage_source      TEXT NOT NULL
                        CONSTRAINT ck_indicator_vintage_source
                            CHECK (vintage_source IN ('alfred', 'observed', 'calendar',
                                                      'lag_rule', 'derived')),
    available_on        DATE NOT NULL,
    available_at        TIMESTAMPTZ,
    release_date_id     BIGINT
                        REFERENCES core.indicator_release_date (release_date_id),
    derivation_version  INTEGER,
    landing_id          BIGINT REFERENCES landing.economic_payload (landing_id),
    ingestion_run_id    BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    loaded_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_indicator_vintage_period CHECK (period_end >= obs_date),
    -- Never dated as known later than it became current.
    CONSTRAINT ck_indicator_vintage_available CHECK (available_on <= realtime_start),
    CONSTRAINT ck_indicator_vintage_available_at
        CHECK (available_at IS NULL
               OR (available_at AT TIME ZONE 'America/New_York')::date = available_on),
    -- A fetched value names the document it came from; a derived one has none.
    CONSTRAINT ck_indicator_vintage_landing
        CHECK ((vintage_source = 'derived') = (landing_id IS NULL)),
    CONSTRAINT ck_indicator_vintage_derivation
        CHECK (derivation_version IS NULL
               OR (vintage_source = 'derived' AND derivation_version > 0)),
    -- One row per (series, observation, realtime start), as ADR 0032 §1 has it; a
    -- derived row's derivation version extends the key, so a new version's rows
    -- never collide with the old version's (ADR 0033 §5: never a rewrite).
    CONSTRAINT ux_indicator_vintage UNIQUE NULLS NOT DISTINCT
        (indicator_id, obs_date, realtime_start, derivation_version)
);

CREATE INDEX ix_indicator_vintage_available
    ON core.indicator_vintage (indicator_id, available_on);
CREATE INDEX ix_indicator_vintage_landing
    ON core.indicator_vintage (landing_id) WHERE landing_id IS NOT NULL;

COMMENT ON TABLE core.indicator_vintage IS
    'Every vintage of every indicator value, append-only (ADR 0032). Grain: '
    '(indicator_id, obs_date, realtime_start), extended by derivation_version for a '
    'derived row. A row is ALFRED''s realtime period: a value as it was current from '
    'realtime_start. A period ends where the next row of the same observation '
    'begins, so no realtime_end is stored and nothing is ever updated. A re-pull '
    'that returns a stored row inserts nothing; one that differs under the same key '
    'is quarantined as indicator_rejected, not written (EI-3).';
COMMENT ON COLUMN core.indicator_vintage.vintage_id IS
    'The row''s id: how a composite''s lineage names the member vintages it read '
    '(EI-13).';
COMMENT ON COLUMN core.indicator_vintage.indicator_id IS 'The series.';
COMMENT ON COLUMN core.indicator_vintage.obs_date IS
    'The period, as the source dates it: FRED dates a period by its first day '
    '(November''s payrolls are 2026-11-01).';
COMMENT ON COLUMN core.indicator_vintage.period_end IS
    'The period''s last day, from the series'' frequency. Availability is checked '
    'against it (indicator_vintage_chain, EI-5).';
COMMENT ON COLUMN core.indicator_vintage.realtime_start IS
    'The date the source says this value became current (ALFRED''s realtime_start); '
    'see vintage_source for the other ways it is known.';
COMMENT ON COLUMN core.indicator_vintage.value_text IS
    'The source''s value as text, exactly as sent: FRED''s "." (no value) is kept '
    'as ".". For a derived row, fafnir''s value as decimal text.';
COMMENT ON COLUMN core.indicator_vintage.value IS
    'value_text parsed as NUMERIC, in the series'' units. NULL where the source sent '
    'its missing marker (a withdrawn value is a row, and as-of reads return the '
    'gap). Never a float, and never a zero standing in for a missing value.';
COMMENT ON COLUMN core.indicator_vintage.vintage_source IS
    'How realtime_start and available_on are known (ADR 0032 §2): alfred (ALFRED''s '
    'realtime period), observed (a source with no vintages: the date fafnir first '
    'saw the value), calendar (a release date earlier than the observation), '
    'lag_rule (back history in ALFRED''s first vintage, dated period_end plus the '
    'series'' lag rule: right in time, a revised value until realtime_start, and '
    'excluded by strict reads before it), derived (a composite: realtime_start is '
    'the as-of date it was computed for).';
COMMENT ON COLUMN core.indicator_vintage.available_on IS
    'The date fafnir treats the value as known. It is used on NYSE sessions after '
    'this date, never on it (ADR 0032 §3). Never after realtime_start.';
COMMENT ON COLUMN core.indicator_vintage.available_at IS
    'available_on at the release''s time of day, US Eastern, where the series'' '
    'release_time_et is known; otherwise NULL. Read only by a same-session option, '
    'which is never a default.';
COMMENT ON COLUMN core.indicator_vintage.release_date_id IS
    'The release date the value came out on (core.indicator_release_date), where '
    'one matches; otherwise NULL.';
COMMENT ON COLUMN core.indicator_vintage.derivation_version IS
    'For a derived row, the version of the derivation that computed it (a new '
    'version''s rows sit beside the old one''s, never over them). NULL for a fetched '
    'value.';
COMMENT ON COLUMN core.indicator_vintage.landing_id IS
    'The landed document the value was parsed from (landing.economic_payload). NULL '
    'only for a derived row.';
COMMENT ON COLUMN core.indicator_vintage.ingestion_run_id IS
    'The load that wrote the row (ops.ingestion_run).';
COMMENT ON COLUMN core.indicator_vintage.loaded_at IS 'When the row was written.';

CREATE TRIGGER tg_indicator_vintage_append_only
    BEFORE UPDATE OR DELETE ON core.indicator_vintage
    FOR EACH ROW EXECUTE FUNCTION core.tg_indicator_append_only();

-- ---------------------------------------------------------------------------
-- core.nber_turn_announcement
-- ---------------------------------------------------------------------------
CREATE TABLE core.nber_turn_announcement (
    turn_month     DATE NOT NULL
                   CONSTRAINT ck_nber_turn_month CHECK (extract(day FROM turn_month) = 1),
    turn_type      TEXT NOT NULL
                   CONSTRAINT ck_nber_turn_type CHECK (turn_type IN ('peak', 'trough')),
    announced_on   DATE NOT NULL,
    source_ref     TEXT NOT NULL,
    source_commit  TEXT
                   CONSTRAINT ck_nber_turn_source_commit
                       CHECK (source_commit ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'),
    loaded_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (turn_month, turn_type),
    CONSTRAINT ck_nber_turn_announced CHECK (announced_on > turn_month)
);

COMMENT ON TABLE core.nber_turn_announcement IS
    'When NBER''s Business Cycle Dating Committee announced each monthly peak and '
    'trough (ADR 0031 §4). Grain: (turn_month, turn_type). A turn is known only once '
    'it is announced, so a recession label read as of T shows only the turns '
    'announced by T; an earlier label is flagged hindsight (ADR 0033 §6). Filled '
    'from a reviewed file checked by a person against NBER''s page, never by a test. '
    'Empty until that file exists: NBER''s page was not readable when this table was '
    'made (UNVERIFIED source).';
COMMENT ON COLUMN core.nber_turn_announcement.turn_month IS
    'The month of the peak or trough, as its first day (NBER dates turns by month).';
COMMENT ON COLUMN core.nber_turn_announcement.turn_type IS 'peak or trough.';
COMMENT ON COLUMN core.nber_turn_announcement.announced_on IS
    'The date NBER announced the turn. After turn_month: NBER announces months '
    'late.';
COMMENT ON COLUMN core.nber_turn_announcement.source_ref IS
    'Where the announcement date was read: NBER''s announcement or page, as cited in '
    'the reviewed file.';
COMMENT ON COLUMN core.nber_turn_announcement.source_commit IS
    'The git commit of the reviewed file the row was loaded from.';
COMMENT ON COLUMN core.nber_turn_announcement.loaded_at IS 'When the row was written.';

-- ---------------------------------------------------------------------------
-- core.fn_indicator_purge: the operator's purge (ADR 0031 §3)
-- ---------------------------------------------------------------------------
-- `fafnir indicators purge CODE --confirm CODE` calls it after checking that a
-- logical dump taken after the series' last write exists. The function does not
-- look for the dump (it cannot see the file system); it refuses what the database
-- can judge: an unknown code, a series not retired, and a series another series
-- names as an input.
CREATE FUNCTION core.fn_indicator_purge(
    p_code text, p_actor text, p_reason text, p_authorisation text DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    v_id       BIGINT;
    v_state    TEXT;
    v_users    TEXT;
    v_vintage  BIGINT;
    v_landing  BIGINT;
    v_class    BIGINT;
    v_life     BIGINT;
    v_counts   JSONB;
BEGIN
    SELECT indicator_id INTO v_id FROM core.indicator_series WHERE code = p_code;
    IF v_id IS NULL THEN
        RAISE EXCEPTION 'no indicator series %', p_code
            USING ERRCODE = 'no_data_found';
    END IF;
    SELECT state INTO v_state FROM core.indicator_lifecycle
     WHERE indicator_id = v_id ORDER BY effective_from DESC LIMIT 1;
    IF v_state IS DISTINCT FROM 'retired' THEN
        RAISE EXCEPTION
            'indicator % is %, not retired: retire it first (ADR 0031 §3)',
            p_code, coalesce(v_state, 'without a lifecycle')
            USING ERRCODE = 'restrict_violation';
    END IF;
    SELECT string_agg(code, ', ' ORDER BY code) INTO v_users
      FROM core.indicator_series
     WHERE ('indicator:' || p_code) = ANY (inputs);
    IF v_users IS NOT NULL THEN
        RAISE EXCEPTION
            'indicator % is an input of %: purge or re-derive those first', p_code, v_users
            USING ERRCODE = 'restrict_violation';
    END IF;

    PERFORM set_config('fafnir.indicator_purge', v_id::text, true);
    DELETE FROM core.indicator_vintage WHERE indicator_id = v_id;
    GET DIAGNOSTICS v_vintage = ROW_COUNT;
    DELETE FROM landing.economic_payload WHERE indicator_id = v_id;
    GET DIAGNOSTICS v_landing = ROW_COUNT;
    DELETE FROM core.indicator_classification WHERE indicator_id = v_id;
    GET DIAGNOSTICS v_class = ROW_COUNT;
    DELETE FROM core.indicator_lifecycle WHERE indicator_id = v_id;
    GET DIAGNOSTICS v_life = ROW_COUNT;
    DELETE FROM core.indicator_series WHERE indicator_id = v_id;
    PERFORM set_config('fafnir.indicator_purge', '', true);

    v_counts := jsonb_build_object(
        'core.indicator_vintage', v_vintage,
        'landing.economic_payload', v_landing,
        'core.indicator_classification', v_class,
        'core.indicator_lifecycle', v_life,
        'core.indicator_series', 1);
    INSERT INTO core.indicator_event
        (actor, authorisation, command, action, code, indicator_id, change, reason)
    VALUES
        (p_actor, p_authorisation, 'purge', 'purge', p_code, v_id,
         jsonb_build_object('deleted', v_counts), p_reason);
    RETURN v_counts;
END
$$;

COMMENT ON FUNCTION core.fn_indicator_purge(text, text, text, text) IS
    'The operator''s purge of one retired indicator series (ADR 0031 §3): deletes '
    'its vintages, landed documents, classification and lifecycle records and its '
    'registry row, writes a purge event, and returns the rows deleted per table. '
    'The only path that deletes from the append-only tables. Called by `fafnir '
    'indicators purge`, which first requires a logical dump taken after the '
    'series'' last write. EXECUTE: fafnir_ingest only; never an agent''s role.';

-- Trigger functions are called by their triggers, never by a role. PostgreSQL
-- grants EXECUTE on a new function to PUBLIC; take it back (as 0049 does).
REVOKE ALL ON FUNCTION core.tg_indicator_series_guard() FROM PUBLIC;
REVOKE ALL ON FUNCTION core.tg_indicator_event_immutable() FROM PUBLIC;
REVOKE ALL ON FUNCTION core.tg_indicator_append_only() FROM PUBLIC;
REVOKE ALL ON FUNCTION core.tg_indicator_lifecycle_in_order() FROM PUBLIC;
REVOKE ALL ON FUNCTION core.tg_indicator_classification_in_order() FROM PUBLIC;
REVOKE ALL ON FUNCTION core.fn_indicator_purge(text, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION core.fn_indicator_purge(text, text, text, text)
    TO fafnir_ingest;

COMMIT;
