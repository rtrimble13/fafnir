"""dismal's documents, checked against the schemas they were released with.

:mod:`fafnir.sources.dismal` refuses a document whose contract or version
fafnir does not read, and each source's parser refuses a row it cannot read.
This module adds the whole-document check the loader makes before it lands
anything: the document must validate against the JSON Schema dismal released
for its contract and version (copies in :mod:`fafnir.indicators.schemas`,
held to dismal v0.2.1 by a test). A document that does not is refused, so
landing only ever holds documents that keep their contract.

``jsonschema`` is imported where it is used: the docs gate imports this
package from a bare checkout, with nothing but the standard library.
"""

from __future__ import annotations

import json
from functools import lru_cache
from importlib import resources
from typing import Any

from fafnir.sources.dismal import CONTRACTS, ContractRefused, Document


def schema_name(contract: str, version: int) -> str:
    return f"{contract}.v{version}.schema.json"


@lru_cache(maxsize=None)
def load_schema(contract: str, version: int) -> dict:
    """The schema dismal released for ``contract`` at ``version``."""
    if version not in CONTRACTS.get(contract, frozenset()):
        raise ContractRefused(f"fafnir does not read {contract} version {version}")
    text = (
        resources.files("fafnir.indicators.schemas")
        .joinpath(schema_name(contract, version))
        .read_text(encoding="utf-8")
    )
    return json.loads(text)


def validate(payload: Any, contract: str, version: int) -> None:
    """Refuse ``payload`` (:class:`ContractRefused`) unless it validates against
    ``contract`` version ``version``'s schema. Names the first failure."""
    from jsonschema import Draft202012Validator

    validator = Draft202012Validator(load_schema(contract, version))
    errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.absolute_path))
    if errors:
        first = errors[0]
        where = "/".join(str(p) for p in first.absolute_path) or "(the document)"
        raise ContractRefused(
            f"{contract} v{version} does not validate against dismal's schema at "
            f"{where}: {first.message}"
            + (f" (and {len(errors) - 1} more)" if len(errors) > 1 else "")
        )


def validate_document(document: Document) -> None:
    validate(document.payload, document.contract, document.contract_version)
