#!/usr/bin/env bash
# daily_update.sh -- incremental daily maintenance. Wire this into cron.
#
# Order matters. The universe is reconciled before any data is pulled -- renames,
# then new listings, then delistings -- so the price step runs against a universe
# that matches what is actually trading today. Then prices (so dividend adjustment
# can value against fresh closes), actions, factors, marts.
#
# Data quality is not run here: it is the fafnir-dq unit's job, after this one
# (scripts/run_dq_checks.sh, ordered After=fafnir-daily). Running it here as well
# ran it twice a night, and the second dorq run replaced the first's shadow file.
#
# Each step is idempotent and incremental (watermark-driven), so a missed day is
# caught up automatically on the next run.
#
# Two modes, by [general] primary_price_vendor (#111):
#   fmp       -- FMP's night, below, unchanged since before Sharadar.
#   sharadar  -- `fafnir ingest sharadar` (universe, prices, actions for what
#                Sharadar feeds), the fundamentals from SF1's delta, then, while
#                [general] fmp_secondary is true, FMP's loaders for what FMP still
#                feeds (funds, unlinked names).
# Rolling back is the setting flipped to "fmp": FMP's loaders resume from their
# watermarks and, under precedence, never overwrite a row Sharadar wrote.
#
# Usage (cron): FAFNIR_DSN=... FMP_API_KEY=... SHARADAR_API_KEY=... scripts/daily_update.sh
set -euo pipefail

START=$(date -u +%Y-%m-%dT%H:%M:%SZ)
# A setting that does not validate stops the night here, before anything loads.
PRIMARY=$(fafnir config get primary_price_vendor)
case "${PRIMARY}" in
    fmp | sharadar) ;;
    *)
        echo "!! unknown primary vendor '${PRIMARY}'"
        exit 1
        ;;
esac
echo "==> daily_update started ${START} (primary vendor: ${PRIMARY})"

# Universe maintenance is upkeep, not the payload. A source outage on the rename
# feed or the screener must not cost the night's prices for every symbol, so these
# two steps warn and continue instead of tripping `set -e`. The failure is not
# swallowed: the loader still writes a failed ops.ingestion_run row, which is what
# doc/operations.md tells the operator to watch. A credential or connectivity
# problem serious enough to matter fails the price step below anyway, and that one
# is still fatal.
upkeep() {
    if ! "$@"; then
        echo "!! '$*' failed -- continuing so the data load still runs."
        echo "!! Check: SELECT * FROM ops.ingestion_run WHERE status = 'failed'"
        echo "!!        ORDER BY started_at DESC LIMIT 5;"
    fi
}

# A vendor outage is waited out, not reported in the morning. The payload step exits
# 75 (EX_TEMPFAIL) when what stopped it was the vendor's availability -- 429s, 5xx
# answers, timeouts or dropped connections outlasting the HTTP client's own retries
# (2026-10-31: Sharadar's SFP answered 503, and the night stopped at 02:31 UTC with
# no prices). Then it is run again after each delay, as long as the next attempt
# would start within FAFNIR_RETRY_WINDOW seconds of this script's start. Every step
# is idempotent and watermark-driven, so an attempt picks up where the last stopped.
# Any other failure is a fault that waiting cannot fix, and stops the night at once.
#
# Retrying here, inside the one unit, rather than with systemd's Restart=: the unit
# stays active across the attempts, so fafnir-dq and fafnir-dump, ordered
# After=fafnir-daily, wait for the night's final state instead of starting between
# two attempts. The crontab's chain behaves the same. Each attempt leaves its own
# failed ops.ingestion_run row. The defaults (15 min, 30 min, then hourly: about
# 3h45 of waiting; a 4 h window) end the night well inside fafnir-daily's
# TimeoutStartSec=6h.
RETRY_DELAYS=(${FAFNIR_RETRY_DELAYS:-900 1800 3600 3600 3600})
RETRY_WINDOW=${FAFNIR_RETRY_WINDOW:-14400}
START_EPOCH=$(date -u +%s)
EX_TEMPFAIL=75

retry_transient() {
    local attempt=1 rc wait
    while :; do
        rc=0
        "$@" || rc=$?
        [ "${rc}" -eq 0 ] && return 0
        [ "${rc}" -ne "${EX_TEMPFAIL}" ] && return "${rc}"
        if [ "${attempt}" -gt "${#RETRY_DELAYS[@]}" ]; then
            echo "!! '$*': the vendor was still unavailable after ${attempt}" \
                "attempts -- the night stops here."
            return "${rc}"
        fi
        wait=${RETRY_DELAYS[$((attempt - 1))]}
        case "${wait}" in
            '' | *[!0-9]*)
                echo "!! FAFNIR_RETRY_DELAYS holds '${wait}', not seconds -- no retry."
                return "${rc}"
                ;;
        esac
        # Checked here, not left to `[`: a window that is not a number would make the
        # test below an error, which `if` reads as false, and the retries would go on
        # with no window at all.
        case "${RETRY_WINDOW}" in
            '' | *[!0-9]*)
                echo "!! FAFNIR_RETRY_WINDOW holds '${RETRY_WINDOW}', not seconds --" \
                    "no retry."
                return "${rc}"
                ;;
        esac
        if [ $(($(date -u +%s) + wait - START_EPOCH)) -gt "${RETRY_WINDOW}" ]; then
            echo "!! '$*': the vendor was unavailable; another attempt would start" \
                "past FAFNIR_RETRY_WINDOW (${RETRY_WINDOW}s) -- the night stops here."
            return "${rc}"
        fi
        echo "!! '$*' stopped on a vendor outage (attempt ${attempt}, exit" \
            "${EX_TEMPFAIL}); trying again in $((wait / 60)) min."
        sleep "${wait}"
        attempt=$((attempt + 1))
    done
}

# Keep partitions + trading calendar rolled forward to the horizon (auto-extends
# to current year + horizon_extra_years; no yearly config edits needed).
fafnir db ensure-horizon

fmp_night() {
    # FMP feeds every security it minted, so none of them is frozen (ADR 0020). A
    # rollback from Sharadar mode with fmp_secondary false leaves the markers `freeze
    # --unfed` stamped, and the freshness check would go on skipping fed securities:
    # a feed that broke would raise no stale flag. Clear them first. Most nights
    # there is nothing to clear, and then it writes nothing. Upkeep, as on the
    # Sharadar night's fmp_secondary branch: the next night tries again.
    echo "==> Frozen feeds (FMP feeds them)"
    upkeep fafnir security thaw --unfed --yes

    # Renames FIRST, before the security master reads the screener. A renamed ticker
    # is indistinguishable from a new listing on the screener side, so if the master
    # ran first it would mint a second security_id for a company fafnir already holds
    # -- stranding its price history, watermark and corporate actions on the old
    # ticker, which nothing would ever close (a rename is not a delisting).
    echo "==> Ticker renames"
    upkeep fafnir ingest symbol-changes

    # Then the universe itself: this is how an IPO, a spin-off or a new ETF enters
    # scope. A newly minted security has no price watermark, so the price step below
    # pulls its full available history on this same run -- nothing else to do.
    echo "==> Security master (new listings)"
    upkeep fafnir ingest securities

    # The declared universe (ref.tracked_symbol): mutual funds and anything else the
    # screener cannot reach, because it has no listing venue to be screened on. AFTER
    # the security master, not before -- both write on the same conflict key, and going
    # second is what makes the declared asset_type and venue the ones that stand. Same
    # upkeep treatment as the two steps above: a profile outage must not cost the
    # night's prices. See doc/adr/0006-curated-fund-universe.md.
    echo "==> Declared universe (tracked funds)"
    upkeep fafnir ingest tracked

    # Before prices: a name that stopped trading today should be marked before the
    # price step asks it for fresh bars. Retaining it (rather than dropping it) is
    # what keeps the accumulating history free of survivorship bias.
    echo "==> Delisting sweep"
    fafnir ingest delisted

    echo "==> Incremental prices (active universe)"
    fafnir ingest prices

    # Link tonight's new listings to their Sharadar identity (#62). AFTER prices, not
    # straight after the security master: the link is decided by comparing the
    # security's own bars with Sharadar's, and a security minted tonight has none until
    # the step above pulls its history. Upkeep: a missing Sharadar master or key costs
    # the link, never the night's load. Until the first full `fafnir vendor link` it
    # says so and does nothing.
    echo "==> Vendor links (new listings)"
    upkeep fafnir vendor link --vendor sharadar --new

    # Incremental once `actions_mode` is "auto" in the config: one market-wide calendar
    # sweep against a watermark, a full pull only for securities that have never had one,
    # and a 1/30 slice reconciled against the per-symbol feed so a vendor coverage gap
    # surfaces on a schedule rather than as a quietly wrong adjusted price. Until then it
    # is the original full refresh, minus the delisted names it could never learn anything
    # new about. Gate the switch on `fafnir source probe-actions`. See ADR 0007.
    echo "==> Corporate actions"
    fafnir ingest actions

    # Only the securities whose actions actually moved tonight. A full recompute walks
    # every security that has ever had an action and re-queries a prior close per dividend
    # -- a second full refresh chained onto the first. `fafnir adjust` with no flags stays
    # the backfill path and the way to rebuild after a schema or factor-logic change.
    echo "==> Recompute adjustment factors (changed securities only)"
    fafnir adjust --changed
}

sharadar_night() {
    # TICKERS and ACTIONS downloaded whole, the SEP/SFP/SF1 deltas, the vendor master,
    # renames/delistings/listings, then bars and actions for what Sharadar feeds. The
    # payload, so fatal, as `ingest prices` is in FMP's night -- after a vendor outage
    # has been waited out (retry_transient). It recomputes the factors it changes
    # itself. See doc/ingestion.md, "Sharadar as primary".
    echo "==> Sharadar night"
    retry_transient fafnir ingest sharadar

    # The statements from the SF1 delta the step above fetched (#106). Upkeep: a
    # fundamentals failure never costs the night's prices, and the deltas it did
    # not apply stay pending for the next night. Until the backfill has run
    # (doc/backfill.md) it says so and loads nothing. The factor panel it feeds is
    # refreshed with the other marts below.
    echo "==> Fundamentals (SF1 delta)"
    upkeep fafnir ingest fundamentals

    # FMP as the secondary vendor: only what it still feeds (repo.fmp_fed -- the funds
    # and the securities with no Sharadar link), while the reduced tier serves them
    # (#128). No universe sweep and no `vendor link --new`: Sharadar's universe step
    # replaces them. Upkeep throughout: an FMP outage must not cost the marts the
    # Sharadar night's data.
    # Read first: a value that does not validate stops the night, not reads as off.
    local secondary
    secondary=$(fafnir config get fmp_secondary)
    if [ "${secondary}" = "true" ]; then
        echo "==> FMP as secondary (funds, unlinked securities)"
        # FMP feeds them again: clear the markers `freeze --unfed` stamped.
        upkeep fafnir security thaw --unfed --yes
        upkeep fafnir ingest tracked --allow-secondary
        upkeep fafnir ingest prices --allow-secondary
        upkeep fafnir ingest actions --allow-secondary
        upkeep fafnir adjust --changed
    else
        echo "==> FMP as secondary: off ([general] fmp_secondary = false)"
        # Nothing feeds what only FMP fed: mark them frozen, not stale (ADR 0020).
        # Idempotent; stamps only what is not marked yet.
        upkeep fafnir security freeze --unfed --yes
    fi
}

if [ "${PRIMARY}" = "sharadar" ]; then
    sharadar_night
else
    fmp_night
fi

# Treasury rates from FRED, through dismal (ADR 0027). Whichever vendor ran the
# night: the rates are neither's. Upkeep: a FRED outage or a missing key must not
# cost the night its marts; the run it leaves, and the rate_stale check, say so.
# The rates published today describe the last business day, which is what the next
# session's risk-free return reads.
echo "==> Treasury rates (FRED)"
upkeep fafnir ingest rates

# TIPS from Treasury's open data (ADR 0046): new issues and reopenings, and on the
# night of a CPI release the next month's reference CPI. Upkeep, as the rates are: a
# failed night asks again the next, and tips_stale says so if the reference CPI runs
# short. Its prices are estimated below, after the indicators they read.
echo "==> TIPS (Treasury)"
upkeep fafnir ingest tips

# Economic indicators from FRED, through dismal (ADR 0035 §3): the new vintages of
# every active registered series, from each one's watermark. The release calendar
# is re-read first, over a window from five weeks back to about a year ahead: FRED
# lists a release's dates only to the end of the current year, and the checks that
# expect a release (indicator_release_missed, the report's "expected" column) read
# the calendar, so it must keep moving with the nights. A date already held stays;
# nothing is deleted. Upkeep: a FRED outage or a missing key must not cost the night
# its marts; the runs they leave, indicator_stale and the report's INDICATORS
# section say so, and the next night resumes from the watermarks.
echo "==> Economic indicators (FRED)"
upkeep fafnir indicators calendar --start "$(date -u -d '35 days ago' +%F)" \
    --end "$(date -u -d '400 days' +%F)"
upkeep fafnir ingest indicators
# The composites (ADR 0033 §5, EI-13): each one as of every date on which a member
# gained a vintage since its last computation, from the vintages available before
# that date, so the night's new vintages reach them before fafnir-regime reads the
# coincident one. Incremental: a few seconds on a night. Upkeep, like the load before
# it: a failed update leaves the composites a night older, and the next night
# computes the dates it missed. With no composite registered it does nothing.
upkeep fafnir indicators composite update

# An estimated price for every TIPS (ADR 0046): from the Federal Reserve Board's
# fitted real yield curve, which it posts about weekly, and until then from the daily
# real yields just loaded. Upkeep: a failed night is computed the next.
echo "==> TIPS price estimates (Federal Reserve Board)"
upkeep fafnir ingest tips-estimates

# Industry classification from SEC EDGAR filing headers (ADR 0028): the day's
# index, and the header of each new filing by a known CIK that its quarter does
# not have yet. Upkeep: an EDGAR outage or a missing [edgar] user_agent must not
# cost the night its marts; the run it leaves, and classification_stale, say so.
echo "==> Classification (EDGAR)"
upkeep fafnir ingest classification --nightly

# The attributes fafnir holds only as of today (exchange, vendor category, trading
# currency, fund and ETF flags), recorded as they change (ADR 0030), so the history
# fu's estimation universe cannot read today accrues from the first snapshot on.
# After the universe steps of the vendor night, so it records the night's state.
# Upkeep: a failure must not cost the night its marts; attribute_snapshot_stale
# says so.
echo "==> Attribute snapshot"
upkeep fafnir ingest attribute-snapshot

# FINRA's short interest (factor library FL-0): the file of a new settlement date,
# twice a month, and a replacement of a recent one. FINRA drops old files, and a
# position counts as known from the day its file is first seen, so it asks every
# night. Upkeep: FINRA being down must not cost the night its marts; the next night
# asks again, and short_interest_missing says so when a file is late. An empty archive
# is loaded whole, about ten minutes.
echo "==> Short interest (FINRA)"
upkeep fafnir ingest short-interest

# The factor store's retention (ADR 0026 §7): the files of runs superseded more
# than 30 days ago, and loaded run artifacts older than [factor]
# artifact_retention_days. Footers only (--quick): the checksums are `fafnir factor
# verify`'s, by hand. Upkeep: a store problem must not cost the night its marts;
# it exits 4, and the nightly dq run's factor_store_register flags it.
echo "==> Factor store retention"
upkeep fafnir factor verify --prune-superseded --quick

echo "==> Refresh marts"
fafnir db refresh-marts

echo "==> daily_update finished"
fafnir status
