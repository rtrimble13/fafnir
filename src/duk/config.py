"""
Configuration management for duk (fafnir edition).

duk reads from one of three sources:
  * ``db``       -- the fafnir warehouse (mart schema); the default. Reached by a
                    libpq DSN, or with no database connection at all through the
                    host's HTTP API and an API key (ADR 0021)
  * ``fmp``      -- the FMP API directly (``live`` is the older spelling)
  * ``sharadar`` -- the Sharadar API directly

The active source is chosen per invocation with ``--source`` or defaults to
``[general].default_source``, which itself defaults to ``db``: duk reads fafnir
unless told otherwise. A vendor source needs that vendor's key.

Config file: ``~/.dukrc`` (TOML). Reuses the original keys and adds:
  [api].sharadar_key, [api].sharadar_base_url
  [api].fafnir_url, [api].fafnir_key     (the warehouse's HTTP API)
  [database].dsn
  [general].default_source
  [general].console_format   ("auto" | "table" | "csv" | "json")
  [dismal].path              (the dismal command `-S fred|bls|bea macro` runs)

``-S fred``, ``-S bls`` and ``-S bea`` are not sources of the warehouse's commands:
they are the indicator vendor modes of ``duk macro`` alone, run through dismal,
and are never a default.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any, Optional

from duk.datasource.base import ApiAddress


class DukConfig:
    """Configuration manager for the duk CLI."""

    def __init__(self, config_path: Optional[str] = None):
        if config_path is None:
            config_path = os.path.expanduser("~/.dukrc")
        self.config_path = config_path
        self._data: dict[str, Any] = {}
        path = Path(config_path)
        if path.exists():
            with path.open("rb") as fh:
                self._data = tomllib.load(fh)

    def _get(self, section: str, key: str, default: Any = None) -> Any:
        return self._data.get(section, {}).get(key, default)

    # -- FMP (-S fmp) -------------------------------------------------------
    @property
    def fmp_key(self) -> str:
        env_key = os.environ.get("FMP_API_KEY", "").strip()
        if env_key:
            return env_key
        return (self._get("api", "fmp_key", "") or "").strip()

    # -- Sharadar (-S sharadar) ---------------------------------------------
    @property
    def sharadar_key(self) -> str:
        env_key = os.environ.get("SHARADAR_API_KEY", "").strip()
        if env_key:
            return env_key
        return (self._get("api", "sharadar_key", "") or "").strip()

    @property
    def sharadar_base_url(self) -> str:
        """Base of Sharadar's table API. Overridable because the endpoint shape is
        documented from the vendor's pages, not yet measured against a paid key
        (see duk.sharadar_api)."""
        env_url = os.environ.get("SHARADAR_BASE_URL", "").strip()
        if env_url:
            return env_url
        return (self._get("api", "sharadar_base_url", "") or "").strip()

    # -- the warehouse (-S db) ----------------------------------------------
    @property
    def fafnir_api_url(self) -> str:
        """Base URL of the warehouse's HTTP API (ADR 0021), e.g.
        ``https://fafnir.example.com``."""
        env_url = os.environ.get("FAFNIR_API_URL", "").strip()
        if env_url:
            return env_url
        return (self._get("api", "fafnir_url", "") or "").strip()

    @property
    def fafnir_api_key(self) -> str:
        env_key = os.environ.get("FAFNIR_API_KEY", "").strip()
        if env_key:
            return env_key
        return (self._get("api", "fafnir_key", "") or "").strip()

    @property
    def dsn(self) -> str:
        """Where the warehouse is: a libpq DSN, or an :class:`ApiAddress` when it
        is reached through its HTTP API. Empty when neither is configured.

        The environment beats the file, and at each level a DSN beats an API
        address: a machine that can open a database connection (the host, a laptop
        with the tunnel up) uses it, and ``FAFNIR_API_URL=... duk ...`` still
        overrides a DSN the file names.
        """
        env_dsn = os.environ.get("FAFNIR_DSN", "").strip()
        if env_dsn:
            return env_dsn
        env_url = os.environ.get("FAFNIR_API_URL", "").strip()
        if env_url:
            return ApiAddress(env_url, self.fafnir_api_key)
        file_dsn = (self._get("database", "dsn", "") or "").strip()
        if file_dsn:
            return file_dsn
        file_url = (self._get("api", "fafnir_url", "") or "").strip()
        if file_url:
            return ApiAddress(file_url, self.fafnir_api_key)
        return ""

    # -- dismal (-S fred|bls|bea macro) ----------------------------------------
    @property
    def dismal_path(self) -> str:
        """The ``dismal`` command the indicator vendor modes run:
        ``FAFNIR_DISMAL_PATH`` (the name the host's loader reads), else
        ``[dismal].path``, else ``dismal`` on PATH."""
        env_path = os.environ.get("FAFNIR_DISMAL_PATH", "").strip()
        if env_path:
            return env_path
        return (self._get("dismal", "path", "") or "").strip() or "dismal"

    @property
    def default_source(self) -> str:
        """'db', 'fmp' or 'sharadar'. Defaults to db: duk reads the warehouse
        unless the configuration or -S says otherwise. 'live' is accepted as the
        older name for 'fmp'. An unknown value falls back to db rather than
        failing here, so a typo surfaces as a clear source error at dispatch."""
        configured = (self._get("general", "default_source", "") or "").strip().lower()
        if configured == "live":
            return "fmp"
        if configured in ("db", "fmp", "sharadar"):
            return configured
        return "db"

    # -- output / logging ---------------------------------------------------
    @property
    def default_output_dir(self) -> str:
        return self._get("general", "default_output_dir", "var/duk")

    @property
    def default_output_type(self) -> str:
        return self._get("general", "default_output_type", "csv")

    @property
    def console_format(self) -> str:
        """How a command prints when no --table/--csv/--json is given: ``auto``
        (the default: a table on a terminal, CSV in a pipe), ``table``, ``csv`` or
        ``json``. ``DUK_FORMAT`` in the environment overrides it."""
        return (self._get("general", "console_format", "") or "auto").strip().lower()

    @property
    def log_level(self) -> str:
        return self._get("general", "log_level", "info")

    @property
    def log_dir(self) -> str:
        return self._get("general", "log_dir", "var/duk/log")

    def is_loaded(self) -> bool:
        return bool(self._data)


def get_config(config_path: Optional[str] = None) -> DukConfig:
    return DukConfig(config_path)
