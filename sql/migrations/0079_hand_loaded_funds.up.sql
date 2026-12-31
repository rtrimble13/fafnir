-- 0079_hand_loaded_funds.up.sql
-- Funds the operator loads by hand (ADR 0047): a mutual fund no vendor feeds.
--
--   ref.manual_fund
--       The funds whose prices come from files the operator supplies, one row per
--       security. `fafnir fund add` writes it with the security itself.
--   core.fund_mix, core.fund_mix_weight
--       What a fund is made of, as its own published figures say: the shares of its
--       net assets by asset class, region, country or sector, as of a date. One mix
--       per fund, dimension, date and load; the newest load of a date is current and
--       the ones before it are kept. Any fund or ETF may have one, not only a
--       manual one: a commodity pool files no Form N-PORT (ADR 0045).
--
-- Prices and distributions need no table: they are core.daily_price and
-- core.corporate_action rows with source = 'operator'.
--
-- Nothing here changes a row or an object that exists. Every table starts empty.
--
-- Privileges: the core and ref tables take 0001's and 0021's default privileges. The
-- mart views have definer rights and no security_invoker, as 0078's.

BEGIN;

CREATE TABLE ref.manual_fund (
    security_id  BIGINT PRIMARY KEY REFERENCES core.security (security_id),
    note         TEXT,
    added_by     TEXT NOT NULL,
    added_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_manual_fund_by CHECK (btrim(added_by) <> '')
);

COMMENT ON TABLE ref.manual_fund IS
    'The funds whose prices the operator loads from files (ADR 0047). Grain: '
    'security_id. Written by fafnir fund add|remove; `fafnir fund prices` loads '
    'these funds and no others.';
COMMENT ON COLUMN ref.manual_fund.note IS 'Why the fund is here. Free text.';
COMMENT ON COLUMN ref.manual_fund.added_by IS 'Who added it.';

CREATE TABLE core.fund_mix (
    fund_mix_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    security_id       BIGINT NOT NULL REFERENCES core.security (security_id),
    dimension         TEXT NOT NULL,
    as_of_date        DATE NOT NULL,
    published_on      DATE,
    source            TEXT NOT NULL,
    source_sha256     TEXT NOT NULL,
    loaded_by         TEXT NOT NULL,
    ingestion_run_id  BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    loaded_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_fund_mix_dimension
        CHECK (dimension IN ('asset_class', 'region', 'country', 'sector')),
    CONSTRAINT ck_fund_mix_published
        CHECK (published_on IS NULL OR published_on >= as_of_date),
    CONSTRAINT ck_fund_mix_source CHECK (btrim(source) <> ''),
    CONSTRAINT ck_fund_mix_sha CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_fund_mix_by CHECK (btrim(loaded_by) <> '')
);

CREATE INDEX ix_fund_mix_fund
    ON core.fund_mix (security_id, dimension, as_of_date, fund_mix_id);

COMMENT ON TABLE core.fund_mix IS
    'One split of a fund''s net assets along one dimension, as of a date, from a file '
    'the operator supplied (ADR 0047). Grain: fund_mix_id. Of several for one '
    'security_id, dimension and as_of_date the highest fund_mix_id is current; the '
    'others are what it corrected.';
COMMENT ON COLUMN core.fund_mix.dimension IS
    'What the labels are: asset_class, region, country or sector.';
COMMENT ON COLUMN core.fund_mix.as_of_date IS 'The day the shares are of.';
COMMENT ON COLUMN core.fund_mix.published_on IS
    'The day the figures were published, where the operator gave it. A read as of an '
    'earlier day does not return the mix. NULL: as_of_date stands in.';
COMMENT ON COLUMN core.fund_mix.source IS
    'Where the figures came from, in the operator''s words: a fact sheet, a web page.';
COMMENT ON COLUMN core.fund_mix.source_sha256 IS 'SHA-256 of the file loaded.';

CREATE TABLE core.fund_mix_weight (
    fund_mix_id  BIGINT NOT NULL
                 REFERENCES core.fund_mix (fund_mix_id) ON DELETE CASCADE,
    label        TEXT NOT NULL,
    label_given  TEXT NOT NULL,
    weight       NUMERIC NOT NULL,
    PRIMARY KEY (fund_mix_id, label),
    CONSTRAINT ck_fund_mix_weight_label
        CHECK (btrim(label) <> '' AND btrim(label_given) <> ''),
    CONSTRAINT ck_fund_mix_weight_finite
        CHECK (weight BETWEEN -10 AND 10)
);

COMMENT ON TABLE core.fund_mix_weight IS
    'The shares of one core.fund_mix. Grain: (fund_mix_id, label). They may add up to '
    'less than 1: the rest is not known, and nothing is scaled.';
COMMENT ON COLUMN core.fund_mix_weight.label IS
    'fafnir''s label where it has one: a sector as the security master names it, a '
    'country by its two-letter ISO code. Otherwise as given.';
COMMENT ON COLUMN core.fund_mix_weight.label_given IS 'The label in the file.';
COMMENT ON COLUMN core.fund_mix_weight.weight IS
    'Share of net assets as a fraction: 0.35 is 35%. Negative for borrowing or a '
    'short position.';

-- ---------------------------------------------------------------------------
-- The mart read seam (ADR 0009)
-- ---------------------------------------------------------------------------
CREATE VIEW mart.v_fund_mix AS
SELECT m.fund_mix_id, m.security_id, s.primary_symbol AS symbol, m.dimension,
       m.as_of_date, m.published_on, m.source, m.source_sha256, m.loaded_at,
       m.fund_mix_id = max(m.fund_mix_id) OVER (
           PARTITION BY m.security_id, m.dimension, m.as_of_date) AS is_current,
       w.label, w.label_given, w.weight
  FROM core.fund_mix m
  JOIN core.security s USING (security_id)
  JOIN core.fund_mix_weight w USING (fund_mix_id);

CREATE VIEW mart.v_fund_mix_state AS
SELECT 'core.fund_mix'::text AS relation, count(*) AS row_count,
       max(ingestion_run_id) AS max_ingestion_run_id, max(loaded_at) AS latest_loaded_at
  FROM core.fund_mix;

COMMENT ON VIEW mart.v_fund_mix IS
    'Funds'' splits by asset class, region, country and sector, from files the '
    'operator supplied, every version. Grain: (fund_mix_id, label). is_current marks '
    'the newest load of a (security_id, dimension, as_of_date).';
COMMENT ON VIEW mart.v_fund_mix_state IS
    'core.fund_mix''s rows, highest ingestion run and latest load, for a read''s '
    'lineage block (ADR 0025).';

GRANT SELECT ON mart.v_fund_mix, mart.v_fund_mix_state
    TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
