"""
Configuration management for fafnir.

Loads ``~/.fafnirrc`` (TOML) and layers environment-variable overrides on top.
Secrets (the database password and API keys) are sourced from the environment
or a secrets manager in preference to the file -- they must never live in code
or logs.

Config sections
---------------
``[database]``
    dsn        -- full libpq connection string/URL (takes precedence if set)
    host, port, dbname, user, password  -- assembled into a DSN if dsn is unset
``[api]``
    fmp_key
    sharadar_base_url -- shared with duk; the Sharadar *key* is never read here
``[general]``
    log_level, log_dir, universe, request_rate_per_min, overlap_days,
    exclude_instruments, primary_price_vendor, fmp_secondary
``[sharadar]``
    rate_per_min, bulk_dir -- see :mod:`fafnir.sources.sharadar`; keep_days -- see
    :mod:`fafnir.ingest.sharadar_prune`
``[prices]``
    restatement_max_ratio, restatement_max_volume_ratio, restatement_min_volume --
    see :mod:`fafnir.ingest.daily_price`
``[dq]``
    engine, dorq_path, dorq_config, dorq_shadow, dorq_shadow_dir, dorq_work_dir,
    dorq_lookback_sessions, dorq_threads, dorq_backfill_max, dorq_market -- see
    :mod:`fafnir.dq.dorq`; dorq_statements, dorq_statements_config,
    dorq_statements_shadow, dorq_statements_info -- see
    :mod:`fafnir.dq.dorq_statements`; dorq_indicators, dorq_indicators_config --
    see :mod:`fafnir.dq.dorq_indicators`
``[factor]``
    store_dir, artifact_dir, artifact_retention_days -- the factor store and the
    run artifacts ``fu`` writes (ADR 0024, ADR 0026)
    nightly_model, fu_bin, fu_dsn, fu_state_dir, fu_sic_map, fu_industry_map,
    fu_config, fu_model_file, fu_diagnostics, nightly_max_sessions, nightly_min_bar_share -- the
    nightly factor step (ADR 0029 §3, :mod:`fafnir.factor.nightly`)
``[forecast]``
    store_dir, artifact_dir, norn_state_dir, norn_work_dir,
    artifact_retention_days -- the forecast store, the run artifacts norn writes,
    and norn's run state and scratch space (ADR 0038, ADR 0039);
    dorq_enabled, dorq_config, dq_output_dir, dorq_lookback_sessions -- dorq on
    the forecast outputs (ADR 0042 §5, :mod:`fafnir.dq.dorq_forecasts`);
    nightly_models, norn_bin, norn_dsn, norn_workers, norn_diagnostics,
    nightly_max_sessions, nightly_min_bar_share -- the nightly forecast step (ADR
    0043, :mod:`fafnir.forecast.nightly`)
``[regime]``
    model_file, artifact_dir, nightly_max_runs -- the nightly regime step (ADR 0036
    §4, :mod:`fafnir.regime.nightly`); it runs ``[factor] fu_bin`` against
    ``[factor] fu_dsn``
``[fred]``
    dismal_path -- the ``dismal`` command the FRED loader runs (ADR 0027); the
    FRED API key is ``dismal``'s, read by it from ``FRED_API_KEY``
``[edgar]``
    user_agent, rate_per_sec -- what SEC EDGAR is told the loader is (a name and
    a contact address; required) and how fast it reads (ADR 0028)

Environment overrides
---------------------
``FAFNIR_DSN``, ``FAFNIR_DB_PASSWORD``/``PGPASSWORD``, ``FMP_API_KEY``, ``FAFNIR_LOG_DIR``,
``FAFNIR_DORQ_PATH``, ``FAFNIR_EDGAR_USER_AGENT``, ``FAFNIR_FU_DSN``, ``FAFNIR_NORN_DSN``,
``SHARADAR_API_KEY`` (the only source of that key),
``SHARADAR_BASE_URL``.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any, Optional

from fafnir.instruments import INSTRUMENT_KINDS

DEFAULT_CONFIG_PATH = "~/.fafnirrc"

#: Named once so the connection error surface can describe precedence without
#: hard-coding the variable it is describing.
DSN_ENV_VAR = "FAFNIR_DSN"
PASSWORD_ENV_VARS = ("FAFNIR_DB_PASSWORD", "PGPASSWORD")

SHARADAR_KEY_ENV_VAR = "SHARADAR_API_KEY"
#: The vendors `[general] primary_price_vendor` may name.
PRICE_VENDORS = ("fmp", "sharadar")
#: What `fafnir config get` prints: the settings scripts branch on. None is a
#: secret; a key or a password is never printed.
SCRIPT_KEYS = (
    "primary_price_vendor",
    "fmp_secondary",
    "actions_mode",
    "dq_engine",
    "log_dir",
    "sharadar_bulk_dir",
    "factor_store_dir",
    "factor_artifact_dir",
    "forecast_store_dir",
    "forecast_artifact_dir",
    "forecast_dq_output_dir",
)


class FafnirConfig:
    """Configuration manager for the fafnir warehouse tooling."""

    def __init__(self, config_path: Optional[str] = None):
        if config_path is None:
            config_path = os.path.expanduser(DEFAULT_CONFIG_PATH)
        self.config_path = config_path
        self._data: dict[str, Any] = {}
        path = Path(config_path)
        if path.exists():
            with path.open("rb") as fh:
                self._data = tomllib.load(fh)

    # -- internal helpers ---------------------------------------------------
    def _get(self, section: str, key: str, default: Any = None) -> Any:
        return self._data.get(section, {}).get(key, default)

    # -- database -----------------------------------------------------------
    @property
    def dsn(self) -> str:
        """
        Return a libpq DSN.

        Resolution order:
          1. ``FAFNIR_DSN`` environment variable
          2. ``[database].dsn`` in the config file
          3. assembled from ``[database]`` host/port/dbname/user/password,
             with the password overridable by ``FAFNIR_DB_PASSWORD`` / ``PGPASSWORD``.
        """
        env_dsn = os.environ.get(DSN_ENV_VAR, "").strip()
        if env_dsn:
            return env_dsn

        file_dsn = (self._get("database", "dsn", "") or "").strip()
        if file_dsn:
            return file_dsn

        host = self._get("database", "host", "localhost")
        port = self._get("database", "port", 5432)
        dbname = self._get("database", "dbname", "fafnir")
        user = self._get("database", "user", "fafnir_ingest")
        password = (
            os.environ.get("FAFNIR_DB_PASSWORD")
            or os.environ.get("PGPASSWORD")
            or self._get("database", "password", "")
        )
        parts = [f"host={host}", f"port={port}", f"dbname={dbname}", f"user={user}"]
        if password:
            parts.append(f"password={password}")
        return " ".join(parts)

    @property
    def dsn_source(self) -> str:
        """Where :attr:`dsn` came from, in words, for diagnostics.

        A connection failure is nearly always a question about *which* of the
        three sources won, and the answer is invisible in the DSN itself: an
        assembled `host=localhost` and a `[database].dsn` of `host=localhost`
        look identical and are fixed in different files.
        """
        if os.environ.get(DSN_ENV_VAR, "").strip():
            return f"the {DSN_ENV_VAR} environment variable"
        if (self._get("database", "dsn", "") or "").strip():
            return f"[database].dsn in {self.config_path}"
        if not Path(self.config_path).exists():
            return f"built-in defaults ({self.config_path} does not exist)"
        return f"the [database] section of {self.config_path}"

    # -- api keys -----------------------------------------------------------
    @property
    def fmp_key(self) -> str:
        return (
            os.environ.get("FMP_API_KEY", "").strip()
            or (self._get("api", "fmp_key", "") or "").strip()
        )

    # -- sharadar -----------------------------------------------------------
    @property
    def sharadar_api_key(self) -> str:
        """The Sharadar key, from ``SHARADAR_API_KEY`` and nowhere else.

        Not from the rc file, unlike the FMP key: the Sharadar subscription is the
        warehouse's primary feed and its licence's, so it lives in the host's
        root-owned env file (``/etc/fafnir/fafnir.env``), never in a file a
        session or a backup might copy. ``[api].sharadar_key`` is duk's, for a
        laptop, and fafnir ignores it.
        """
        return os.environ.get(SHARADAR_KEY_ENV_VAR, "").strip()

    @property
    def sharadar_key_in_rc(self) -> bool:
        """Whether the rc file holds a Sharadar key fafnir will not use, so a
        missing-key error can say why."""
        return bool((self._get("api", "sharadar_key", "") or "").strip())

    @property
    def sharadar_base_url(self) -> str:
        """Base of Sharadar's table API: ``SHARADAR_BASE_URL``, then
        ``[api].sharadar_base_url`` (both shared with duk), then the client's
        default. Configurable because the endpoint is UNVERIFIED until the probe
        (#49) measures it."""
        from fafnir.sources.sharadar import DEFAULT_BASE_URL

        return (
            os.environ.get("SHARADAR_BASE_URL", "").strip()
            or (self._get("api", "sharadar_base_url", "") or "").strip()
            or DEFAULT_BASE_URL
        )

    @property
    def sharadar_rate_per_min(self) -> int:
        """Proactive throttle on Sharadar requests. The vendor's limit is not yet
        measured, so the default is cautious; a 429 is retried with backoff."""
        value = int(self._get("sharadar", "rate_per_min", 60))
        if value < 1:
            raise ValueError(f"[sharadar] rate_per_min must be at least 1, not {value}")
        return value

    @property
    def sharadar_bulk_dir(self) -> str:
        """Where bulk export files land, named by content (``<sha256>.<ext>``).

        Relative by default, like ``log_dir``, so a checkout writes inside the
        tree; a host sets an absolute path (install_hetzner.md §4.3).
        """
        return str(
            self._get("sharadar", "bulk_dir", "var/fafnir/landing/sharadar")
            or "var/fafnir/landing/sharadar"
        )

    @property
    def sharadar_keep_days(self) -> int:
        """How long `sharadar-prune` keeps a file nothing reads any more: a
        superseded full file or an applied delta, for triage (#118's follow-up).
        The newest superseded file of each table is kept whatever its age."""
        value = int(self._get("sharadar", "keep_days", 7))
        if value < 0:
            raise ValueError(f"[sharadar] keep_days must be 0 or more, not {value}")
        return value

    # -- factor platform ----------------------------------------------------
    @property
    def factor_store_dir(self) -> str:
        """The factor store: the directory of Parquet files fafnir owns, registered
        in ``factor.partition`` (ADR 0024 §2).

        Relative by default, like ``sharadar_bulk_dir``, so a checkout writes inside
        the tree; the host sets ``/mnt/fafnir-data/factor``.
        """
        return str(
            self._get("factor", "store_dir", "var/fafnir/factor") or "var/fafnir/factor"
        )

    @property
    def factor_artifact_dir(self) -> str:
        """Where ``fu`` writes a run's artifact directory and ``fafnir factor load``
        reads it (ADR 0026 §1). Beside the store by default, never inside it: the
        store holds only what a load has promoted."""
        return str(
            self._get("factor", "artifact_dir", "var/fafnir/factor-artifacts")
            or "var/fafnir/factor-artifacts"
        )

    @property
    def factor_artifact_retention_days(self) -> int:
        """Days a run's artifact directory is kept after its load, and a superseded
        run's Parquet files after they were superseded (ADR 0026 §7)."""
        value = int(self._get("factor", "artifact_retention_days", 30))
        if value < 0:
            raise ValueError(
                f"[factor] artifact_retention_days must be 0 or more, not {value}"
            )
        return value

    # -- the nightly regime step (ADR 0036 §4, EI-14) -------------------------
    @property
    def regime_model_file(self) -> str:
        """The published regime model file (fu's, ``fu regime publish``) the nightly
        regime step computes. Empty, the default, until the operator sets it after
        the owner publishes the version and its history is backfilled: until then
        the step does nothing and says so."""
        return str(self._get("regime", "model_file", "") or "")

    @property
    def regime_artifact_dir(self) -> str:
        """Where ``fu regime compute`` writes a run's artifact directory and the
        nightly regime step loads it from (ADR 0036 §3)."""
        return str(
            self._get("regime", "artifact_dir", "var/fafnir/regime-artifacts")
            or "var/fafnir/regime-artifacts"
        )

    @property
    def regime_nightly_max_runs(self) -> int:
        """The most as-of dates one night computes. More is a gap, caught up by the
        operator's backfill (``fu regime backfill``), not by a night."""
        value = int(self._get("regime", "nightly_max_runs", 10))
        if value < 1:
            raise ValueError(
                f"[regime] nightly_max_runs must be at least 1, not {value}"
            )
        return value

    # -- forecast platform (ADR 0038, ADR 0039) -----------------------------
    @property
    def forecast_store_dir(self) -> str:
        """The forecast store: the directory of Parquet files fafnir owns, registered
        in ``forecast.partition`` (ADR 0038 §2).

        Relative by default, like ``factor_store_dir``, so a checkout writes inside
        the tree; the host sets ``/mnt/fafnir-data/forecast``.
        """
        return str(
            self._get("forecast", "store_dir", "var/fafnir/forecast")
            or "var/fafnir/forecast"
        )

    @property
    def forecast_artifact_dir(self) -> str:
        """Where norn writes a run's artifact directory and ``fafnir forecast load``
        reads it (ADR 0039 §1). Beside the store, never inside it."""
        return str(
            self._get("forecast", "artifact_dir", "var/fafnir/forecast-artifacts")
            or "var/fafnir/forecast-artifacts"
        )

    @property
    def forecast_norn_state_dir(self) -> str:
        """norn's run state between runs (``--state-dir``; norn ADR 0006 §12)."""
        return str(
            self._get("forecast", "norn_state_dir", "var/fafnir/norn-state")
            or "var/fafnir/norn-state"
        )

    @property
    def forecast_norn_work_dir(self) -> str:
        """norn's scratch space, and its ``TMPDIR``: never the root disk."""
        return str(
            self._get("forecast", "norn_work_dir", "var/fafnir/norn-work")
            or "var/fafnir/norn-work"
        )

    @property
    def forecast_artifact_retention_days(self) -> int:
        """Days a run's artifact directory is kept after its load, and a superseded
        run's security-level files after they were superseded (ADR 0038 §5)."""
        value = int(self._get("forecast", "artifact_retention_days", 30))
        if value < 0:
            raise ValueError(
                f"[forecast] artifact_retention_days must be 0 or more, not {value}"
            )
        return value

    @property
    def forecast_score_keep_days(self) -> int:
        """Days after its last origin a model run's artifact is kept for ``norn
        score``, which reads forecasts from artifacts, whatever
        ``artifact_retention_days`` says (ADR 0038 §5, amended 2026-12-17). The
        default covers norn's longest scored horizon (63 sessions), the month
        scored whole and the refits it reads."""
        from fafnir.ingest.forecasts import SCORE_KEEP_DAYS

        value = int(self._get("forecast", "score_keep_days", SCORE_KEEP_DAYS))
        if value < 1:
            raise ValueError(
                f"[forecast] score_keep_days must be at least 1, not {value}"
            )
        return value

    @property
    def forecast_dorq_enabled(self) -> bool:
        """Whether the forecast nightly runs dorq on the night's daily volatility
        series (ADR 0042 §5; :mod:`fafnir.dq.dorq_forecasts`). False until the
        operator installs the profile."""
        return bool(self._get("forecast", "dorq_enabled", False))

    @property
    def forecast_dorq_config(self) -> str:
        """dorq's forecast profile, installed from ``etc/dorq-forecast.toml.example``.
        The pass runs ``--config`` with it, never ``--isolated``."""
        return str(
            self._get("forecast", "dorq_config", "/etc/fafnir/dorq-forecast.toml")
            or "/etc/fafnir/dorq-forecast.toml"
        )

    @property
    def forecast_dq_output_dir(self) -> str:
        """Where the forecast dorq pass writes ``<as-of>.jsonl``: never inside
        ``[dq] dorq_shadow_dir`` (ADR 0042 §5). The host sets
        ``/mnt/fafnir-data/forecast-dq``."""
        return str(
            self._get("forecast", "dq_output_dir", "var/fafnir/forecast-dq")
            or "var/fafnir/forecast-dq"
        )

    @property
    def forecast_dorq_lookback_sessions(self) -> int:
        """The NYSE sessions of history dorq judges each night's series with."""
        value = int(self._get("forecast", "dorq_lookback_sessions", 260))
        if value < 20:
            raise ValueError(
                f"[forecast] dorq_lookback_sessions must be at least 20, not {value}"
            )
        return value

    # -- the nightly forecast step (ADR 0043, VM-A12) --------------------------
    @property
    def forecast_nightly_models(self) -> list[str]:
        """The model names the nightly computes: each one's production version,
        whichever that is. A name with no production version is skipped, said in
        the plan."""
        value = self._get(
            "forecast", "nightly_models", ["us_vol_v1", "us_ret_v1", "us_cma_v1"]
        )
        if isinstance(value, str):
            value = [v.strip() for v in value.split(",")]
        names = [str(v).strip() for v in value or [] if str(v).strip()]
        if len(set(names)) != len(names):
            raise ValueError(f"[forecast] nightly_models names a model twice: {names}")
        return names

    @property
    def norn_bin(self) -> str:
        """The ``norn`` executable the nightly runs: its own virtual environment in
        the release checkout at ``/opt/norn``, installed from the released tag
        (releasing.md, "Deploying norn"; ADR 0043 amendment of 2026-12-18)."""
        default = "/opt/norn/.venv/bin/norn"
        return str(self._get("forecast", "norn_bin", default) or default)

    @property
    def norn_dsn(self) -> str:
        """The connection ``norn`` reads the warehouse through, ``norn_app``: a
        read-only member of ``fafnir_app`` (ADR 0037). ``FAFNIR_NORN_DSN`` wins over
        the file. Empty means not configured, and the nightly refuses to compute."""
        env = os.environ.get("FAFNIR_NORN_DSN", "").strip()
        if env:
            return env
        return str(self._get("forecast", "norn_dsn", "") or "")

    @property
    def norn_workers(self) -> int:
        """norn's worker processes (``--workers``): at most the host's cores. The
        default is four, or the cores when there are fewer."""
        value = int(self._get("forecast", "norn_workers", min(4, os.cpu_count() or 1)))
        if not 1 <= value <= (os.cpu_count() or 1):
            raise ValueError(
                f"[forecast] norn_workers must be 1 to the host's {os.cpu_count()} "
                f"cores, not {value}"
            )
        return value

    @property
    def norn_diagnostics(self) -> str:
        """A diagnostics thresholds file (JSON) for ``norn score`` and ``norn
        diagnose``, or empty for norn's defaults. Never part of a model's hash."""
        return str(self._get("forecast", "norn_diagnostics", "") or "")

    @property
    def forecast_nightly_max_sessions(self) -> int:
        """The most origins one night computes per model. A longer gap is a
        backfill, run by hand from its runbook (ADR 0043 §3)."""
        value = int(self._get("forecast", "nightly_max_sessions", 10))
        if value < 1:
            raise ValueError(
                f"[forecast] nightly_max_sessions must be at least 1, not {value}"
            )
        return value

    @property
    def forecast_nightly_min_bar_share(self) -> float:
        """A session's price load counts as complete when it holds at least this
        share of the median bar count of the five sessions before it: the factor
        step's measured rule, under the forecast step's own setting."""
        value = float(self._get("forecast", "nightly_min_bar_share", 0.95))
        if not 0 < value <= 1:
            raise ValueError(
                f"[forecast] nightly_min_bar_share must be in (0, 1], not {value}"
            )
        return value

    # -- the nightly factor step (ADR 0029 §3, M10) ---------------------------
    @property
    def factor_nightly_model(self) -> str:
        """The model name the nightly computes: its production version, whichever
        that is. One name per host; a second production model is computed by hand."""
        return str(
            self._get("factor", "nightly_model", "us_equity_v1") or "us_equity_v1"
        )

    @property
    def fu_bin(self) -> str:
        """The ``fu`` executable the nightly runs: the host's own virtual
        environment, installed from a checkout of the released tag
        (releasing.md, "Deploying fu")."""
        return str(
            self._get("factor", "fu_bin", "/opt/fu/.venv/bin/fu")
            or "/opt/fu/.venv/bin/fu"
        )

    @property
    def fu_dsn(self) -> str:
        """The connection ``fu`` reads the warehouse through: a ``fafnir_app``
        member, never a writable role (ADR 0029 §1). ``FAFNIR_FU_DSN`` wins over
        the file. Empty means not configured, and the nightly refuses to compute."""
        env = os.environ.get("FAFNIR_FU_DSN", "").strip()
        if env:
            return env
        return str(self._get("factor", "fu_dsn", "") or "")

    @property
    def fu_state_dir(self) -> str:
        """Where ``fu`` keeps the state one run leaves for the next. Relative by
        default, like the store; the host sets the data volume."""
        return str(
            self._get("factor", "fu_state_dir", "var/fafnir/fu-state")
            or "var/fafnir/fu-state"
        )

    @property
    def fu_sic_map(self) -> str:
        """The SIC to Fama-French file ``fu`` is given. No default: it is part of
        the model's hash, so a guessed file would compute another model."""
        return str(self._get("factor", "fu_sic_map", "") or "")

    @property
    def fu_industry_map(self) -> str:
        """The Fama-French to model-industry file ``fu`` is given. No default, for
        the same reason as ``fu_sic_map``."""
        return str(self._get("factor", "fu_industry_map", "") or "")

    @property
    def fu_config(self) -> str:
        """A JSON file of model settings ``fu`` is given with ``--config``, or empty
        for fu's own defaults. Part of the model's hash."""
        return str(self._get("factor", "fu_config", "") or "")

    @property
    def fu_model_file(self) -> str:
        """The model file the production version was published from, given to ``fu``
        with ``--model-file``, or empty for fu's built-in version. ``fu_config``
        holds scalar settings only and cannot name a version."""
        return str(self._get("factor", "fu_model_file", "") or "")

    @property
    def fu_diagnostics(self) -> str:
        """A diagnostics configuration (JSON) for ``fu``'s thresholds, or empty for
        fu's defaults. Not part of the model's hash (fu ADR 0008, amendment)."""
        return str(self._get("factor", "fu_diagnostics", "") or "")

    @property
    def factor_nightly_max_sessions(self) -> int:
        """The most sessions one night computes. A longer gap is a backfill, run by
        hand from its runbook, not squeezed into the nightly's ten minutes."""
        value = int(self._get("factor", "nightly_max_sessions", 10))
        if value < 1:
            raise ValueError(
                f"[factor] nightly_max_sessions must be at least 1, not {value}"
            )
        return value

    @property
    def factor_nightly_min_bar_share(self) -> float:
        """A session's price load counts as complete when it holds at least this
        share of the median bar count of the five sessions before it. 2026-12-02's
        night was killed inside the price load and left bars for 1 of 5,826 ETFs;
        computing factors on such a session would be a silently wrong number."""
        value = float(self._get("factor", "nightly_min_bar_share", 0.95))
        if not 0 < value <= 1:
            raise ValueError(
                f"[factor] nightly_min_bar_share must be in (0, 1], not {value}"
            )
        return value

    @property
    def primary_price_vendor(self) -> str:
        """The night's primary vendor: ``fmp`` until the Sharadar cutover (plan v2,
        P3), ``sharadar`` after. ``daily_update.sh`` picks its sequence by it, and
        FMP's loaders refuse to write under ``sharadar`` unless told they are the
        secondary (#111). A typo fails rather than picking a mode."""
        value = str(self._get("general", "primary_price_vendor", "fmp")).strip().lower()
        if value not in PRICE_VENDORS:
            raise ValueError(
                f"[general] primary_price_vendor: {value!r} is not one of "
                f"{', '.join(repr(v) for v in PRICE_VENDORS)}"
            )
        return value

    @property
    def fmp_secondary(self) -> bool:
        """Whether the Sharadar night also runs FMP's loaders for what FMP still
        feeds: the funds and the securities with no Sharadar link (#111). True by
        default, while the reduced FMP tier serves them (#128); false once it
        does not. Read only when ``primary_price_vendor`` is ``sharadar``."""
        value = self._get("general", "fmp_secondary", True)
        if not isinstance(value, bool):
            raise ValueError(f"[general] fmp_secondary: {value!r} is not true or false")
        return value

    # -- general ------------------------------------------------------------
    @property
    def log_level(self) -> str:
        return self._get("general", "log_level", "info")

    @property
    def log_dir(self) -> str:
        """Where the rotating ``fafnir.log`` is written.

        ``FAFNIR_LOG_DIR`` wins over the file, matching how ``FAFNIR_DSN`` and
        ``FAFNIR_SQL_DIR`` already behave. It exists because the deployment that
        most needs an absolute path -- the systemd units, which source
        ``/etc/fafnir/fafnir.env`` -- had no way to set one without editing the
        service user's ``~/.fafnirrc``.

        The default is **relative**, and deliberately kept that way: a developer
        running from the checkout gets ``./var/fafnir/log`` and nothing writes
        outside the tree. On a host that is the wrong answer, which is why
        install_hetzner.md §4.3 sets an absolute path and
        :func:`fafnir.logging_config.setup_logging` says so by name when the
        relative default cannot be created.
        """
        env = os.environ.get("FAFNIR_LOG_DIR", "").strip()
        if env:
            return env
        return self._get("general", "log_dir", "var/fafnir/log")

    @property
    def universe(self) -> str:
        """Target universe identifier, e.g. 'us-equity-etf'."""
        return self._get("general", "universe", "us-equity-etf")

    @property
    def request_rate_per_min(self) -> int:
        """Proactive FMP throttle ceiling (Professional plan ~300 req/min)."""
        return int(self._get("general", "request_rate_per_min", 280))

    @property
    def overlap_days(self) -> int:
        """Re-pull overlap window (days) to absorb late corrections/re-adjustments."""
        return int(self._get("general", "overlap_days", 5))

    @property
    def restatement_max_ratio(self) -> float:
        """How far a nightly re-read may move a stored close, either way, before the
        loader keeps the stored bar and flags the conflict
        (``price_restatement_conflict``)."""
        return self._ratio_setting("restatement_max_ratio", 1.25)

    @property
    def restatement_max_volume_ratio(self) -> float:
        """The same, for volume."""
        return self._ratio_setting("restatement_max_volume_ratio", 3.0)

    @property
    def restatement_min_volume(self) -> int:
        """Volumes at or below this on both sides differ only as a round lot's
        rounding, never a restatement: FMP re-reads an odd-lot day as 100 shares."""
        value = int(self._get("prices", "restatement_min_volume", 100))
        if value < 0:
            raise ValueError(
                f"[prices] restatement_min_volume must be 0 or more, not {value}"
            )
        return value

    def _ratio_setting(self, key: str, default: float) -> float:
        value = float(self._get("prices", key, default))
        if value <= 1:
            raise ValueError(f"[prices] {key} must be above 1, not {value}")
        return value

    @property
    def actions_overlap_days(self) -> int:
        """Re-sweep window (days) on the corporate-actions calendar.

        Wider than ``overlap_days`` because a dividend is amended later than a price
        is corrected: the declared amount, the record date and the payment date can
        all move after the event first appears on the feed.
        """
        return int(self._get("general", "actions_overlap_days", 7))

    @property
    def actions_mode(self) -> str:
        """How `fafnir ingest actions` fetches: ``symbol``, ``calendar`` or ``auto``.

        Defaults to ``symbol`` -- the pre-ADR-0007 behaviour -- because adopting the
        market-wide calendar is gated on `fafnir source probe-actions` passing
        against a live key, which only the operator has. Flip to ``auto`` once it does.
        """
        value = str(self._get("general", "actions_mode", "symbol")).strip().lower()
        return value if value in ("symbol", "calendar", "auto") else "symbol"

    @property
    def actions_reconcile_buckets(self) -> int:
        """Reconcile 1/N of the universe per night against the per-symbol feed.

        0 disables the rotation. The default 30 reaches every security monthly at
        roughly 1.3% of a full nightly refresh.
        """
        return max(0, int(self._get("general", "actions_reconcile_buckets", 30)))

    @property
    def excluded_instruments(self) -> tuple[str, ...]:
        """Instrument kinds kept out of the universe (ADR 0012).

        ``[general] exclude_instruments`` -- any of ``warrant``, ``right``, ``unit``;
        all three by default, ``[]`` to admit everything again. An unknown kind is
        an error rather than ignored: a misspelt ``"warants"`` would otherwise
        quietly put every warrant back into scope.
        """
        raw = self._get("general", "exclude_instruments", list(INSTRUMENT_KINDS))
        if isinstance(raw, str):
            raw = [raw]
        kinds = tuple(dict.fromkeys(str(k).strip().lower() for k in raw))
        unknown = [k for k in kinds if k not in INSTRUMENT_KINDS]
        if unknown:
            raise ValueError(
                f"[general] exclude_instruments: unknown kind(s) {unknown}; "
                f"expected any of {list(INSTRUMENT_KINDS)}"
            )
        return kinds

    @property
    def calendar_start_year(self) -> int:
        return int(self._get("general", "calendar_start_year", 2015))

    @property
    def calendar_end_year(self) -> int:
        """Minimum/initial horizon for the calendar + partitions. The daily job
        (`fafnir db ensure-horizon`) auto-extends beyond this to a rolling
        `current_year + horizon_extra_years`, so this rarely needs changing."""
        return int(self._get("general", "calendar_end_year", 2027))

    @property
    def horizon_extra_years(self) -> int:
        """How many years past the current year the rolling horizon stays ahead."""
        return int(self._get("general", "horizon_extra_years", 2))

    # -- fred: Treasury rates, through dismal (ADR 0027) --------------------
    @property
    def dismal_path(self) -> str:
        """The ``dismal`` command ``fafnir ingest rates`` runs. ``FAFNIR_DISMAL_PATH``
        wins over the file. A bare name is looked up on PATH."""
        env = os.environ.get("FAFNIR_DISMAL_PATH", "").strip()
        if env:
            return env
        return str(self._get("fred", "dismal_path", "dismal") or "dismal")

    # -- edgar: SEC EDGAR filing headers, for classification (ADR 0028) -------
    @property
    def edgar_user_agent(self) -> str:
        """What the EDGAR loader declares itself as. The SEC asks for a name and a
        contact address (``fafnir-warehouse ops@yourdomain``) and refuses clients
        that send none. ``FAFNIR_EDGAR_USER_AGENT`` wins over the file. Empty when
        unset: the loader then refuses to start."""
        env = os.environ.get("FAFNIR_EDGAR_USER_AGENT", "").strip()
        if env:
            return env
        return str(self._get("edgar", "user_agent", "") or "").strip()

    @property
    def edgar_rate_per_sec(self) -> int:
        """Requests a second to EDGAR: 8 by default, at most 10 (the SEC's limit)."""
        return int(self._get("edgar", "rate_per_sec", 8))

    # -- dq: the dorq engine (plan DR-0702; doc/dorq.md) -------------------
    @property
    def dq_engine(self) -> str:
        """Which engine `fafnir dq run` uses by default: ``sql``, ``dorq`` or ``both``.

        ``sql`` -- the checks in :mod:`fafnir.dq.checks`, and nothing else -- until
        an operator opts in. dorq is a second binary, so a host that has not
        installed it must keep working exactly as before.
        """
        value = str(self._get("dq", "engine", "sql")).strip().lower()
        if value not in ("sql", "dorq", "both"):
            raise ValueError(
                f"[dq] engine: {value!r} is not one of 'sql', 'dorq' or 'both'"
            )
        return value

    @property
    def dorq_path(self) -> str:
        """The dorq binary. ``FAFNIR_DORQ_PATH`` wins over the file."""
        env = os.environ.get("FAFNIR_DORQ_PATH", "").strip()
        if env:
            return env
        return str(self._get("dq", "dorq_path", "/opt/dorq/bin/dorq"))

    @property
    def dorq_config(self) -> str:
        """dorq's own config file (``priors/fafnir.toml`` and the calibration it
        includes). Empty runs dorq ``--isolated``: its defaults, and never a
        ``dorq.toml`` that happens to sit in the working directory."""
        return str(self._get("dq", "dorq_config", "") or "")

    @property
    def dorq_shadow(self) -> bool:
        """Whether dorq's flags go to ``dorq_shadow_dir`` instead of the queue.

        True by default: dorq writes to the queue only once the shadow period has
        met the plan's cutover criteria and an operator turns this off (plan §7.4).
        """
        return bool(self._get("dq", "dorq_shadow", True))

    @property
    def dorq_shadow_dir(self) -> str:
        return str(self._get("dq", "dorq_shadow_dir", "var/dorq-shadow"))

    @property
    def dorq_work_dir(self) -> str:
        """Where a dorq run keeps its working files: the files beside its input and
        dorq's output, before fafnir reads it. Empty (the default) is ``dorq-work``
        beside ``dorq_shadow_dir``. On disk, never the system temporary directory:
        under a unit's ``PrivateTmp`` on a tmpfs ``/tmp``, a file there is memory
        (:func:`fafnir.dq.dorq.work_root`)."""
        return str(self._get("dq", "dorq_work_dir", "") or "")

    @property
    def dorq_lookback_sessions(self) -> int:
        """Sessions of history the nightly dorq run reads per security (plan §7.2)."""
        return max(20, int(self._get("dq", "dorq_lookback_sessions", 260)))

    @property
    def dorq_threads(self) -> int:
        """dorq worker threads; 0 is one per core. The output does not depend on it."""
        return max(0, int(self._get("dq", "dorq_threads", 0)))

    @property
    def dorq_backfill_max(self) -> int:
        """The most securities a nightly run judges the whole history of, for history
        that is new or was rewritten before its window. Above it the pass judges
        this many, deliberate rewrites first, and records the rest as left out: that
        many is a universe rebuild, which wants ``--full``."""
        return max(0, int(self._get("dq", "dorq_backfill_max", 500)))

    @property
    def dorq_market(self) -> str:
        """The ticker whose raw bars a bars run sends dorq as ``--market`` (DE-25):
        ``SPY`` by default; empty sends none."""
        from fafnir.dq.dorq import DEFAULT_MARKET

        return str(self._get("dq", "dorq_market", DEFAULT_MARKET) or "").strip()

    # -- dq: dorq on the statements (dorq plan DR-0912; doc/dorq.md) --------
    @property
    def dorq_statements(self) -> bool:
        """Whether `fafnir dq run` also runs dorq on the three statement tables,
        when its engine includes dorq. False by default: the statements run is
        turned on by an operator, as dorq itself was."""
        return bool(self._get("dq", "dorq_statements", False))

    @property
    def dorq_statements_config(self) -> str:
        """dorq's config for the statements run (one that includes dorq's
        ``priors/fafnir-statements.toml``). Empty runs dorq ``--isolated``."""
        return str(self._get("dq", "dorq_statements_config", "") or "")

    @property
    def dorq_statements_info(self) -> bool:
        """Whether the statements nightly reports info too (dorq's
        ``--show-info``). False by default (DE-15): about 283k info reports a
        night, 87k of them DQ919's, which nothing reads at warn and above. A
        run with ``fafnir dq run --statements-info`` judges with them on
        demand, and ``dq recheck`` always does."""
        return bool(self._get("dq", "dorq_statements_info", False))

    @property
    def dorq_statements_shadow(self) -> bool:
        """Whether the statements run's flags go to ``<dorq_shadow_dir>/statements``
        instead of the queue. True by default, and apart from ``dorq_shadow``: the
        statements have a shadow period and a cutover of their own (DR-0914)."""
        return bool(self._get("dq", "dorq_statements_shadow", True))

    @property
    def dorq_indicators(self) -> bool:
        """Whether `fafnir dq run` also runs dorq on the economic indicators, when
        its engine includes dorq (ADR 0035 §4). False by default: turned on by an
        operator once the indicators load. Always in shadow: there is no key that
        sends its findings to the queue."""
        return bool(self._get("dq", "dorq_indicators", False))

    @property
    def dorq_indicators_config(self) -> str:
        """The base profile for the indicator run. Empty, the default, is the
        repository's ``etc/dorq/indicators/dorq.toml``."""
        return str(self._get("dq", "dorq_indicators_config", "") or "")

    def is_loaded(self) -> bool:
        return bool(self._data)


def get_config(config_path: Optional[str] = None) -> FafnirConfig:
    """Return a FafnirConfig instance."""
    return FafnirConfig(config_path)
