"""
The ``dismal`` command and its contract documents (ADR 0027, ADR 0034; dismal's
ADR 0022).

fafnir keeps no client of its own for FRED, BLS or BEA: it runs the owner's
``dismal`` tool (rtrimble13/dismal) as a subprocess and reads what it prints.
This module is the part every source shares: running the command, mapping its
exit codes, and reading a **contract document**.

A contract document is a versioned JSON object dismal writes for a program to
land as it is. It names itself by ``contract`` and an integer
``contract_version``, carries the ``dismal_version`` that wrote it, and keeps
every value as the agency's text (dismal ADR 0022 §9). Within one version fields
are only added; a removed, renamed or retyped field is a new version. So the
reader's rule is simple, and it is the one :func:`read_document` applies: a
contract or a version fafnir has not been written against is refused, before
anything is landed or written (ADR 0035 §1, "a hard stop").

fafnir is written against **dismal v0.2.1**, the release milestone EI-3 pins
(:data:`DISMAL_RELEASE`), and parses exactly the contract versions in
:data:`CONTRACTS`. A later dismal that still emits these versions is read the
same way; one that emits a new version is refused until fafnir learns it.

Nothing here imports the warehouse (ADR 0017), and no key passes through it:
dismal reads ``FRED_API_KEY``, ``BLS_API_KEY`` and ``BEA_API_KEY`` from the
environment itself.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable, Optional, Sequence

from fafnir.logging_config import get_logger
from fafnir.sources.base import SourceError, TransientSourceError

logger = get_logger("sources.dismal")

#: The dismal release this fafnir is written and tested against (milestone EI-3).
#: Install it on the host pinned (doc/install_hetzner.md).
DISMAL_RELEASE = "0.2.1"

#: Every contract fafnir reads, and the versions of each it parses. Anything else
#: is refused (:class:`ContractRefused`).
FRED_VINTAGES = "dismal.fred.vintages"
FRED_SERIES_RELEASE = "dismal.fred.series_release"
FRED_RELEASE_CALENDAR = "dismal.fred.release_calendar"
BLS_VALUES = "dismal.bls.values"
BEA_VALUES = "dismal.bea.values"
CONTRACTS: dict[str, frozenset[int]] = {
    FRED_VINTAGES: frozenset({1}),
    FRED_SERIES_RELEASE: frozenset({1}),
    FRED_RELEASE_CALENDAR: frozenset({1}),
    BLS_VALUES: frozenset({1}),
    BEA_VALUES: frozenset({1}),
}

#: ``dismal``'s exit codes (``dismal.core.errors.ExitCode``), by what they mean here.
EXIT_USAGE = 2
EXIT_API = 3
EXIT_QUOTA = 4
EXIT_NETWORK = 5
EXIT_NO_DATA = 6
EXIT_CONFIG = 7

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class ContractRefused(SourceError):
    """dismal printed a document fafnir will not read: not a contract document,
    a contract it does not know, or a version of one it was not written for. A
    hard stop (ADR 0035 §1): nothing of it is landed or written."""


@dataclass(frozen=True)
class Document:
    """One contract document as dismal printed it.

    ``text`` is the bytes dismal wrote, decoded; ``sha256`` and ``nbytes`` are of
    those bytes, which is what ``landing.economic_payload`` records. ``payload``
    is the parsed object.
    """

    contract: str
    contract_version: int
    dismal_version: str
    payload: dict
    text: str
    sha256: str
    nbytes: int


def read_document(text: str, expected: str) -> Document:
    """Parse dismal's output as the ``expected`` contract, or refuse it.

    Refused (:class:`ContractRefused`): text that is not a JSON object, a document
    naming no contract or another contract than the one asked for, a contract
    fafnir does not know, and a ``contract_version`` it was not written against.
    """
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise ContractRefused(f"dismal's answer is not JSON: {exc}") from exc
    return check_document(payload, expected, text=text)


def check_document(
    payload: Any, expected: str, *, text: Optional[str] = None
) -> Document:
    """The contract checks of :func:`read_document` on an already-parsed object
    (a document read back from landing: ``text`` is then its canonical JSON)."""
    contract, version, dismal_version = check_head(payload, expected)
    if text is None:
        text = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    raw = text.encode("utf-8")
    return Document(
        contract=contract,
        contract_version=version,
        dismal_version=dismal_version,
        payload=payload,
        text=text,
        sha256=hashlib.sha256(raw).hexdigest(),
        nbytes=len(raw),
    )


def check_head(payload: Any, expected: str) -> tuple[str, int, str]:
    """Refuse ``payload`` unless it names the ``expected`` contract, a version of
    it fafnir reads, and the dismal that wrote it. Returns those three."""
    if not isinstance(payload, dict):
        raise ContractRefused(
            f"dismal's answer is not a contract document (a JSON object): {expected} "
            "was expected"
        )
    contract = payload.get("contract")
    version = payload.get("contract_version")
    if contract != expected:
        raise ContractRefused(
            f"dismal's answer names contract {contract!r}, not {expected!r}"
        )
    known = CONTRACTS.get(contract)
    if known is None:
        raise ContractRefused(f"fafnir does not read contract {contract!r}")
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version not in known
    ):
        raise ContractRefused(
            f"{contract} version {version!r} is not one this fafnir reads "
            f"(it reads {', '.join(str(v) for v in sorted(known))}; written against "
            f"dismal {DISMAL_RELEASE}). Upgrade fafnir, or install the pinned dismal"
        )
    dismal_version = payload.get("dismal_version")
    if not isinstance(dismal_version, str) or not dismal_version:
        raise ContractRefused(f"{contract}: the document names no dismal_version")
    return contract, version, dismal_version


def require(condition: bool, contract: str, what: str) -> None:
    """A shape check inside a document: a document that breaks its own contract
    is refused, never read around."""
    if not condition:
        raise ContractRefused(f"{contract}: {what}")


class DismalCommand:
    """Runs ``dismal`` and returns what it printed.

    ``dismal_path`` is the command (a name on PATH or an absolute path).
    ``runner`` is ``subprocess.run`` unless a test supplies a stand-in.
    ``vendor`` and ``key_env`` only shape the error messages.
    """

    vendor = "FRED"
    key_env = "FRED_API_KEY"

    def __init__(
        self,
        dismal_path: str = "dismal",
        *,
        runner: Optional[Runner] = None,
        timeout: float = 600.0,
    ) -> None:
        self.dismal_path = dismal_path
        self._run = runner or subprocess.run
        self.timeout = timeout
        self.requests = 0

    def _invoke(self, args: Sequence[str]) -> str:
        command = [self.dismal_path, *args]
        try:
            done = self._run(
                command,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise SourceError(
                f"the dismal command was not found ({self.dismal_path!r}). The "
                f"{self.vendor} loaders run rtrimble13/dismal (v{DISMAL_RELEASE}): "
                "install it on this host, or set [fred] dismal_path "
                "(FAFNIR_DISMAL_PATH) to where it is"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise TransientSourceError(
                f"dismal did not answer within {self.timeout:.0f}s: "
                f"{' '.join(command)}"
            ) from exc
        except OSError as exc:
            raise SourceError(f"could not run {self.dismal_path!r}: {exc}") from exc
        self.requests += 1
        if done.returncode == 0:
            return done.stdout
        said = (done.stderr or "").strip().splitlines()
        detail = said[0] if said else f"exit status {done.returncode}"
        if done.returncode == EXIT_CONFIG:
            raise SourceError(
                f"dismal has no usable {self.vendor} API key ({detail}). It reads "
                f"{self.key_env} from the environment: on the host that is "
                "/etc/fafnir/fafnir.env"
            )
        if done.returncode in (EXIT_NETWORK, EXIT_QUOTA):
            raise TransientSourceError(
                f"dismal could not reach {self.vendor}: {detail}"
            )
        raise SourceError(f"dismal failed (exit {done.returncode}): {detail}")

    def version(self) -> str:
        """What ``dismal --version`` prints, for the run record."""
        return self._invoke(["--version"]).strip()

    def document(self, args: Sequence[str], expected: str) -> Document:
        """Run ``dismal`` with ``args`` and read its output as ``expected``."""
        return read_document(self._invoke(args), expected)


@dataclass(frozen=True)
class PeriodValue:
    """One current value from an agency without vintages (BLS, BEA): the
    period's first day, its frequency (``M``, ``Q``, or ``A``/``S`` for the
    annual and semiannual rows a monthly series also carries), the period as the
    agency labels it, and the value exactly as the agency sent it."""

    obs_date: date
    frequency: str
    period: str
    value_text: str
