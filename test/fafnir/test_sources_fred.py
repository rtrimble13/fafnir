"""`fafnir.sources.fred`: reading `dismal fred data --raw`, without FRED.

Nothing here reaches the network or runs `dismal`: the runner is a stand-in, and
every document is SYNTHETIC, written in the shape `dismal` v0.2.1's `--raw` output
has (`dismal.fred.models.DataResponse.to_api_dict`). The numbers are made up and
are not rates FRED published. What a live `dismal` returns is checked on the host,
on the first `fafnir ingest rates --backfill --dry-run`.
"""

from __future__ import annotations

import json
import subprocess
from datetime import date
from decimal import Decimal

import pytest

from fafnir.sources.base import SourceError, TransientSourceError
from fafnir.sources.fred import FredClient, parse_series

# Synthetic. The shape, not the values, is what is under test.
RAW = {
    "params": {"observation_start": "2024-01-02"},
    "messages": [],
    "series": [
        {
            "series_id": "DTB3",
            "info": {
                "id": "DTB3",
                "title": "A synthetic bill series",
                "frequency": "Daily",
                "units": "Percent",
                "seasonal_adjustment": "NSA",
                "observation_start": "1954-01-04",
                "observation_end": "2024-01-08",
                "last_updated": "2024-01-09 15:16:00-06",
                "popularity": 80,
                "notes": "",
            },
            "count": 5,
            "observations": [
                {"date": "2024-01-03", "value": "5.240"},
                {"date": "2024-01-02", "value": "5.22"},
                {"date": "2024-01-04", "value": "."},
                {"date": "2024-01-05", "value": "five"},
                {"date": "2024-01-08", "value": "NaN"},
            ],
        }
    ],
}


class Runner:
    """Stands in for `subprocess.run`: records the command, returns what it is told."""

    def __init__(self, stdout="", returncode=0, stderr="", raises=None):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr
        self.raises = raises
        self.commands: list[list[str]] = []

    def __call__(self, command, **kwargs):
        self.commands.append(list(command))
        assert kwargs["capture_output"] and kwargs["text"] and not kwargs["check"]
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(
            command, self.returncode, self.stdout, self.stderr
        )


def test_a_value_is_the_decimal_published_and_a_gap_is_not_a_value():
    data = parse_series(RAW, "DTB3")
    # Sorted by date; the text FRED sent, digit for digit, never through a float.
    assert [(o.obs_date, o.value) for o in data.observations] == [
        (date(2024, 1, 2), Decimal("5.22")),
        (date(2024, 1, 3), Decimal("5.240")),
    ]
    assert str(data.observations[1].value) == "5.240"
    # "." is a day FRED lists with no value: recorded as that, not as a number.
    assert data.missing_dates == [date(2024, 1, 4)]
    # Neither a number nor a stated gap: kept apart, for the loader to quarantine.
    assert data.rejected == [("2024-01-05", "five"), ("2024-01-08", "NaN")]
    assert data.info.units == "Percent" and data.info.frequency == "Daily"
    assert data.info.observation_start == date(1954, 1, 4)


def test_the_command_is_the_one_dismal_takes():
    runner = Runner(stdout=json.dumps(RAW))
    client = FredClient("/opt/dismal/bin/dismal", runner=runner)
    client.fetch("DTB3", start=date(2024, 1, 2), end=date(2024, 1, 8), meta=True)
    assert runner.commands == [
        [
            "/opt/dismal/bin/dismal",
            "fred",
            "data",
            "DTB3",
            "--format",
            "json",
            "--raw",
            "--start",
            "2024-01-02",
            "--end",
            "2024-01-08",
            "--meta",
        ]
    ]
    # The whole history: no date flags at all.
    client.fetch("DTB3")
    assert runner.commands[-1][-3:] == ["--format", "json", "--raw"]


def test_a_series_fred_does_not_know_is_an_error_that_names_it():
    document = {"params": {}, "series": [], "messages": ["series DGS99 does not exist"]}
    with pytest.raises(SourceError, match="no series DGS99.*does not exist"):
        parse_series(document, "DGS99")
    with pytest.raises(SourceError, match="not the document"):
        parse_series([{"series_id": "DTB3"}], "DTB3")


@pytest.mark.parametrize(
    "runner, error, says",
    [
        # dismal's exit codes (dismal.core.errors.ExitCode).
        (
            Runner(returncode=7, stderr="dismal fred: error: FRED_API_KEY is not set"),
            SourceError,
            "FRED_API_KEY",
        ),
        (
            Runner(returncode=5, stderr="dismal fred: error: timed out"),
            TransientSourceError,
            "could not reach FRED",
        ),
        (
            Runner(returncode=4, stderr="dismal fred: error: rate limit"),
            TransientSourceError,
            "could not reach FRED",
        ),
        (
            Runner(returncode=3, stderr="dismal fred: error: FRED API error 400"),
            SourceError,
            "exit 3",
        ),
        (Runner(raises=FileNotFoundError("dismal")), SourceError, "dismal_path"),
        (
            Runner(raises=subprocess.TimeoutExpired("dismal", 1)),
            TransientSourceError,
            "did not answer",
        ),
        (Runner(stdout="not json"), SourceError, "not JSON"),
    ],
)
def test_each_failure_says_what_failed_and_whether_waiting_helps(runner, error, says):
    client = FredClient("dismal", runner=runner)
    with pytest.raises(error, match=says) as caught:
        client.fetch("DTB3")
    # An outage is the only failure a retry can cure.
    assert isinstance(caught.value, TransientSourceError) == (
        error is TransientSourceError
    )
