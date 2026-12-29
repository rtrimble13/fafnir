"""The spans the nightly re-checks a factor model's stored series over
(:func:`fafnir.ingest.factors.recheck_spans`), and that the checks run one span at a
time (the DQ unit stopped at its memory limit on 2026-12-26 when a full history's
28 runs were re-checked as one span)."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pyarrow as pa

from fafnir.factor import checks as fchecks
from fafnir.ingest import factors as loader


def _run(model_id, date_from, date_to):
    return {"model_id": model_id, "date_from": date_from, "date_to": date_to}


def test_no_runs_no_spans():
    assert loader.recheck_spans([]) == []


def test_runs_within_one_year_are_one_span_as_before():
    runs = [
        _run(4, date(2026, 12, 21), date(2026, 12, 21)),
        _run(4, date(2026, 12, 22), date(2026, 12, 22)),
        _run(4, date(2026, 12, 18), date(2026, 12, 18)),
    ]
    assert loader.recheck_spans(runs) == [(4, date(2026, 12, 18), date(2026, 12, 22))]


def test_a_full_history_is_judged_a_year_at_a_time():
    runs = [
        _run(4, date(1999, 1, 4), date(1999, 12, 31)),
        _run(4, date(2000, 1, 3), date(2000, 12, 29)),
        _run(4, date(2001, 1, 2), date(2001, 12, 31)),
    ]
    assert loader.recheck_spans(runs) == [
        (4, date(1999, 1, 4), date(1999, 12, 31)),
        (4, date(2000, 1, 3), date(2000, 12, 29)),
        (4, date(2001, 1, 2), date(2001, 12, 31)),
    ]


def test_a_night_across_new_year_is_cut_at_it():
    runs = [
        _run(4, date(2026, 12, 31), date(2026, 12, 31)),
        _run(4, date(2027, 1, 4), date(2027, 1, 4)),
    ]
    assert loader.recheck_spans(runs) == [
        (4, date(2026, 12, 31), date(2026, 12, 31)),
        (4, date(2027, 1, 4), date(2027, 1, 4)),
    ]


def test_years_no_recent_run_reaches_are_not_rechecked():
    runs = [
        _run(4, date(1999, 1, 4), date(1999, 12, 31)),
        _run(4, date(2026, 1, 2), date(2026, 12, 23)),
    ]
    assert loader.recheck_spans(runs) == [
        (4, date(1999, 1, 4), date(1999, 12, 31)),
        (4, date(2026, 1, 2), date(2026, 12, 23)),
    ]


def test_a_run_spanning_years_reaches_each_of_them():
    runs = [_run(4, date(2019, 6, 3), date(2021, 3, 31))]
    assert loader.recheck_spans(runs) == [
        (4, date(2019, 6, 3), date(2019, 12, 31)),
        (4, date(2020, 1, 1), date(2020, 12, 31)),
        (4, date(2021, 1, 1), date(2021, 3, 31)),
    ]


def test_models_are_kept_apart_in_model_order():
    runs = [
        _run(5, date(2026, 12, 22), date(2026, 12, 22)),
        _run(4, date(2026, 12, 22), date(2026, 12, 22)),
    ]
    assert loader.recheck_spans(runs) == [
        (4, date(2026, 12, 22), date(2026, 12, 22)),
        (5, date(2026, 12, 22), date(2026, 12, 22)),
    ]


def test_the_stored_checks_read_one_span_at_a_time(monkeypatch):
    runs = [
        _run(4, date(1999, 1, 4), date(1999, 12, 31)),
        _run(4, date(2000, 1, 3), date(2000, 12, 29)),
    ]
    monkeypatch.setattr(loader.repo, "factor_runs_loaded_since", lambda db, d: runs)
    monkeypatch.setattr(loader.repo, "factor_model_labels", lambda db: {4: "m.4"})
    monkeypatch.setattr(loader.repo, "factor_production_gaps", lambda db, cal: [])
    read = []

    def fake_read(db, store, model_id, label, lo, hi):
        read.append((model_id, label, lo, hi))
        return ("data", lo)

    judged = []
    monkeypatch.setattr(loader, "_stored_run_data", fake_read)
    monkeypatch.setattr(fchecks, "run_checks", lambda data: judged.append(data) or [])
    released = []
    monkeypatch.setattr(
        pa,
        "default_memory_pool",
        lambda: SimpleNamespace(release_unused=lambda: released.append(len(judged))),
    )
    assert loader.stored_conditions(object(), None) == []
    # Each span's memory goes back to the system before the next is read: dorq runs
    # beside this process under the same limit (2026-12-29).
    assert released == [1, 2]
    assert read == [
        (4, "m.4", date(1999, 1, 4), date(1999, 12, 31)),
        (4, "m.4", date(2000, 1, 3), date(2000, 12, 29)),
    ]
    assert judged == [("data", date(1999, 1, 4)), ("data", date(2000, 1, 3))]
