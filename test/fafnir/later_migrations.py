"""Test a migration's round trip while later migrations are applied.

``rollback(steps=1)`` rolls back the newest migration, which is the one a test means
only until a later one lands: 0058 (the forecast schema) arrived after 0057's tests
were written for 0057 as the newest. ``without_later`` rolls back every applied
migration after ``version`` and re-applies them on the way out, so the test sees
``version`` as the newest and the session's database ends where it began.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from fafnir.db import migrate as m


@contextmanager
def without_later(dsn: str, version: str) -> Iterator[None]:
    later = [v for v, _, state in m.status(dsn) if v > version and state == "applied"]
    if later:
        m.rollback(dsn, steps=len(later))
    try:
        yield
    finally:
        m.migrate(dsn)
