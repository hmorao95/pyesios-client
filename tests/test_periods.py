"""This module tests the periods the client asks for and stores: whole hours, days, months and years."""

from __future__ import annotations  # For postponed evaluation of annotations

import logging  # For the level caught by caplog
from datetime import UTC, date, datetime  # For starts, ends and today's date
from pathlib import Path  # For the temporary file paths
from typing import Any  # For the keyword arguments of repeated calls

import pandas as pd  # For reading the files back
import pytest  # For fixtures, parametrize and raises checks

from fakes import (
    GroupingApi,  # For a service that groups the values asked for
    install,  # For serving canned answers
    install_grouping,  # For serving it
)
from pyesios import EsiosClient  # For the client fixture hint
from pyesios import client as esios_client  # For today's date

DATED = ("first value", "period start")


@pytest.fixture(autouse=True)
def today(monkeypatch: pytest.MonkeyPatch) -> date:
    """This function makes it 20 August 2024, and returns that date."""
    day = date(2024, 8, 20)
    monkeypatch.setattr(esios_client, "_today", lambda: day, raising=False)
    return day


def _stored(path: Path) -> list[tuple[str, float]]:
    """This function returns the local start and the value of each stored row."""
    frame = pd.read_csv(path)
    if "date" in frame:
        dates = pd.to_datetime(frame["date"], format="ISO8601")
    else:
        dates = pd.to_datetime(frame["datetime"], utc=True, format="ISO8601")
        dates = dates.dt.tz_convert("Europe/Madrid")
    return list(zip(dates.dt.strftime("%Y-%m-%d %H:%M"), frame["value"], strict=True))


@pytest.mark.parametrize("tidy", [False, True])
@pytest.mark.parametrize("dated", DATED)
@pytest.mark.parametrize(
    ("step", "runs", "expected"),
    [
        (
            "month",
            (("2024-05", "2024-06"), ("2024-06-15", "2024-07")),
            [
                ("2024-05-01 00:00", 744),
                ("2024-06-01 00:00", 720),
                ("2024-07-01 00:00", 744),
            ],
        ),
        (
            "month",
            (("2024-05", "2024-06"), ("2024-05-01", "2024-06-10")),
            [("2024-05-01 00:00", 744), ("2024-06-01 00:00", 720)],
        ),
        (
            "year",
            (("2022", "2023"), ("2023-06", "2023")),
            [("2022-01-01 00:00", 8760), ("2023-01-01 00:00", 8760)],
        ),
        # A start and an end with a time of day, as datetime.now() gives.
        (
            "day",
            (
                ("2024-07-01", "2024-07-02"),
                (pd.Timestamp("2024-07-02 15:07"), pd.Timestamp("2024-07-03 09:00")),
            ),
            [
                ("2024-07-01 00:00", 24),
                ("2024-07-02 00:00", 24),
                ("2024-07-03 00:00", 24),
            ],
        ),
        # 22:30 UTC on 1 July is already 2 July in Spain.
        (
            "day",
            (
                ("2024-07-01", "2024-07-02"),
                ("2024-07-01T22:30:00Z", datetime(2024, 7, 2, 10, tzinfo=UTC)),
            ),
            [("2024-07-01 00:00", 24), ("2024-07-02 00:00", 24)],
        ),
        # The clock goes forward on 31 March and back on 27 October: 23 and 25 hours.
        (
            "day",
            (("2024-03-30", "2024-03-31"), ("2024-03-31T03:30", "2024-04-01T12:00")),
            [
                ("2024-03-30 00:00", 24),
                ("2024-03-31 00:00", 23),
                ("2024-04-01 00:00", 24),
            ],
        ),
        (
            "day",
            (("2023-10-28", "2023-10-29"), ("2023-10-29T02:30:00+01:00", "2023-10-30")),
            [
                ("2023-10-28 00:00", 24),
                ("2023-10-29 00:00", 25),
                ("2023-10-30 00:00", 24),
            ],
        ),
        (
            "month",
            (("2023-10", "2023-10"), ("2023-10-29", "2023-11")),
            [("2023-10-01 00:00", 745), ("2023-11-01 00:00", 720)],
        ),
    ],
)
def test_update_csv_asks_for_whole_periods(
    esios: EsiosClient,
    tmp_path: Path,
    step: str,
    runs: tuple[tuple[str | date, str | date], ...],
    expected: list[tuple[str, float]],
    *,
    dated: str,
    tidy: bool,
) -> None:
    """This function checks that a range that cuts a stored period leaves its whole value, stored once."""
    install_grouping(GroupingApi(dated=dated))
    path = tmp_path / "x.csv"
    for start, end in runs:
        esios.update_csv(path, 44, start=start, end=end, time_trunc=step, tidy=tidy)
    assert _stored(path) == expected


@pytest.mark.parametrize("tidy", [False, True])
@pytest.mark.parametrize("dated", DATED)
def test_update_csv_keeps_whole_hours(
    esios: EsiosClient, tmp_path: Path, dated: str, *, tidy: bool
) -> None:
    """
    This function checks that a range that cuts an hour of quarter-hourly values keeps the whole hour.

    The hours are those around the clock change, when 02:00 comes twice.
    """
    install_grouping(GroupingApi(dated=dated))
    path = tmp_path / "x.csv"
    esios.update_csv(path, 600, start="2024-10-27", end="2024-10-27", tidy=tidy)
    before = path.read_bytes()
    changed = esios.update_csv(
        path,
        600,
        start="2024-10-27T02:40:00+02:00",
        end="2024-10-27T02:20:00+01:00",
        tidy=tidy,
    )
    assert changed.empty
    assert path.read_bytes() == before
    assert [value for _, value in _stored(path)] == [1.0] * 25


def test_hours_are_spanish_ones_at_any_offset(
    esios: EsiosClient, tmp_path: Path
) -> None:
    """This function checks that a whole hour written at +05:30 is not widened to half of the one before."""
    install_grouping(GroupingApi())
    path = tmp_path / "x.csv"
    esios.update_csv(path, 600, start="2024-07-01", end="2024-07-01")
    start, end = "2024-07-01T12:30:00+05:30", "2024-07-01T14:29:59+05:30"
    assert esios.update_csv(path, 600, start=start, end=end).empty
    assert [value for _, value in _stored(path)] == [1.0] * 24


def test_hourly_requests_without_cut_hours_are_unchanged(
    esios: EsiosClient, tmp_path: Path
) -> None:
    """This function checks that a range of whole hours, or at a finer or no step, is sent as given."""
    api = install_grouping(GroupingApi())
    esios.update_csv(tmp_path / "x.csv", 44, start="2024-01-01T05:00", end="2024-01-02")
    assert api.queries[-1]["start_date"] == "2024-01-01T05:00"
    assert api.queries[-1]["end_date"] == "2024-01-02T23:59:59"
    assert len(api.queries) == 1


@pytest.mark.parametrize("step", [None, "fifteen_minutes"])
def test_other_steps_are_sent_as_given(
    monkeypatch: pytest.MonkeyPatch,
    esios: EsiosClient,
    tmp_path: Path,
    step: str | None,
) -> None:
    """This function checks that a step without anything to widen keeps the start and end."""
    seen: list[dict[str, object]] = []

    def frame(indicator_id: int, **kwargs: object) -> pd.DataFrame:
        """This function stands in for the fetch and records its arguments."""
        seen.append(kwargs)
        return pd.DataFrame()

    monkeypatch.setattr(esios, "_frame", frame)
    start = "2024-01-01T05:07"
    esios.update_csv(tmp_path / "x.csv", 44, start=start, time_trunc=step)
    assert seen == [{"start": start, "end": None, "time_trunc": step}]


@pytest.mark.parametrize("tidy", [False, True])
def test_update_csv_completes_the_month_that_was_open(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path, *, tidy: bool
) -> None:
    """This function checks that a month stored while it ran is whole after an update that begins later."""
    api = install_grouping(GroupingApi())
    path = tmp_path / "x.csv"
    monkeypatch.setattr(esios_client, "_today", lambda: date(2024, 7, 10))
    esios.update_csv(path, 44, start="2024-06", end="2024-07-08", time_trunc="month")
    assert api.queries[-1]["end_date"] == "2024-07-10T23:59:59"
    assert _stored(path)[-1] == ("2024-07-01 00:00", 240)
    path.unlink()
    esios.update_csv(
        path, 44, start="2024-06", end="2024-07-08", time_trunc="month", tidy=tidy
    )
    monkeypatch.setattr(esios_client, "_today", lambda: date(2024, 9, 2))
    changed = esios.update_csv(
        path, 44, start="2024-08-05", end="2024-08", time_trunc="month", tidy=tidy
    )
    assert sorted(changed["value"]) == [744, 744]
    assert _stored(path) == [
        ("2024-06-01 00:00", 720),
        ("2024-07-01 00:00", 744),
        ("2024-08-01 00:00", 744),
    ]
    assert [q["start_date"][:10] for q in api.queries[-2:]] == [
        "2024-08-01",
        "2024-07-01",
    ]
    # A range that reaches the last stored month needs no second request.
    sent = len(api.queries)
    esios.update_csv(
        path, 44, start="2024-08-05", end="2024-08", time_trunc="month", tidy=tidy
    )
    assert len(api.queries) == sent + 1


def test_a_last_period_without_values_now_does_not_stop_the_update(
    esios: EsiosClient, tmp_path: Path
) -> None:
    """This function checks that the stored period stays when ESIOS no longer has values for it."""
    install_grouping(GroupingApi())
    path = tmp_path / "x.csv"
    esios.update_csv(path, 44, start="2024-05", end="2024-05", time_trunc="month")
    install_grouping(GroupingApi(first="2024-07-01"))
    esios.update_csv(path, 44, start="2024-07", end="2024-07", time_trunc="month")
    assert _stored(path) == [("2024-05-01 00:00", 744), ("2024-07-01 00:00", 744)]


@pytest.mark.parametrize("tidy", [False, True])
def test_new_observations_asks_for_whole_periods(
    esios: EsiosClient, *, tidy: bool
) -> None:
    """This function checks that a partial month is not reported as a new or revised value."""
    install_grouping(GroupingApi())
    prior = esios.indicator(
        44, start="2024-05", end="2024-06", time_trunc="month", tidy=tidy
    )
    new = esios.new_observations(
        prior, 44, start="2024-06-15", end="2024-07-20", time_trunc="month", tidy=tidy
    )
    assert list(new["value"]) == [744]


@pytest.mark.parametrize("step", ["day", "month", "year"])
def test_days_months_and_years_need_a_start(
    esios: EsiosClient, tmp_path: Path, step: str
) -> None:
    """This function checks that without start and without a stored row nothing is asked for."""
    api = install_grouping(GroupingApi())
    path = tmp_path / "x.csv"
    with pytest.raises(ValueError, match=f"time_trunc='{step}' needs start"):
        esios.update_csv(path, 44, time_trunc=step)
    with pytest.raises(ValueError, match="needs start"):
        esios.new_observations(path, 44, end="2024", time_trunc=step)
    assert api.queries == []
    # A file with rows, but none of the indicator or of one of the areas.
    esios.update_csv(path, 9, start="2024", end="2024", time_trunc=step, tidy=True)
    for indicator_id, areas in ((44, None), (9, [8741, 8742])):
        with pytest.raises(ValueError, match="no stored row of the indicator, or of"):
            esios.update_csv(
                path, indicator_id, geo_ids=areas, time_trunc=step, tidy=True
            )
    for empty in (pd.DataFrame(), pd.DataFrame({"value": [1.0]})):
        with pytest.raises(ValueError, match="needs start"):
            esios.new_observations(empty, 44, time_trunc=step)
    assert len(api.queries) == 1


@pytest.mark.parametrize("tidy", [False, True])
@pytest.mark.parametrize("dated", DATED)
@pytest.mark.parametrize(
    ("step", "asked", "expected"),
    [
        (
            "day",
            ("2024-10-27", "2024-10-28"),
            [("2024-10-26", 24), ("2024-10-27", 25), ("2024-10-28", 24)],
        ),
        (
            "month",
            ("2024-10-01", "2024-10-28"),
            [("2024-08-01", 744), ("2024-09-01", 720), ("2024-10-01", 673)],
        ),
        (
            "year",
            ("2024-01-01", "2024-10-28"),
            [("2023-01-01", 8760), ("2024-01-01", 7248)],
        ),
    ],
)
def test_an_update_without_start_goes_on_from_the_file(
    monkeypatch: pytest.MonkeyPatch,
    esios: EsiosClient,
    tmp_path: Path,
    asked: tuple[str, str],
    expected: list[tuple[str, float]],
    *,
    step: str,
    dated: str,
    tidy: bool,
) -> None:
    """This function checks that the last stored day, month or year is completed, in one request."""
    api = install_grouping(GroupingApi(dated=dated, until="2024-10-27 09:30"))
    path = tmp_path / "x.csv"
    query: dict[str, Any] = {"time_trunc": step, "tidy": tidy}
    monkeypatch.setattr(esios_client, "_today", lambda: date(2024, 10, 27))
    esios.update_csv(path, 44, start=expected[0][0], end="2024-10-27", **query)
    prior = pd.read_csv(path)
    # The next day: the last period is longer, or over.
    api.until = "2024-10-28 23:45"
    monkeypatch.setattr(esios_client, "_today", lambda: date(2024, 10, 28))
    api.queries.clear()
    revised = esios.new_observations(prior, 44, geo_ids=8741, **query)
    esios.update_csv(path, 44, **query)
    assert [(sent["start_date"], sent["end_date"]) for sent in api.queries] == [
        (f"{asked[0]}T00:00:00", f"{asked[1]}T23:59:59")
    ] * 2
    assert _stored(path) == [(f"{day} 00:00", value) for day, value in expected]
    assert list(revised["value"]) == [v for d, v in expected if d >= asked[0]]
    assert esios.update_csv(path, 44, **query).empty


def test_an_update_without_start_has_an_end(esios: EsiosClient, tmp_path: Path) -> None:
    """This function checks the range when the last stored day lies ahead, or after the end asked for."""
    api = install_grouping(GroupingApi())
    path = tmp_path / "x.csv"
    query: dict[str, Any] = {"time_trunc": "day"}
    # A forecast: today is 20 August.
    esios.update_csv(path, 44, start="2024-08-18", end="2024-08-22", **query)
    for end, asked in (
        (None, ("2024-08-20", "2024-08-22")),
        ("2024-08-25", ("2024-08-20", "2024-08-25")),
        ("2024-08-19", ("2024-08-19", "2024-08-19")),
    ):
        esios.update_csv(path, 44, end=end, **query)
        sent = api.queries[-1]
        assert (sent["start_date"][:10], sent["end_date"][:10]) == asked
    with pytest.raises(ValueError, match=r"^end must be YYYY-MM-DD"):
        esios.update_csv(path, 44, end="25/08/2024", **query)


def test_an_update_without_start_names_new_areas(
    esios: EsiosClient, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks the warning for an area of which only the last periods are fetched."""

    def answer(*areas: int | None) -> dict[str, object]:
        """This function returns the value of July for each area."""
        stamp = "2024-07-01T00:00:00.000+02:00"
        rows = [{"datetime": stamp, "value": 1.0, "geo_id": area} for area in areas]
        return {"indicator": {"values": rows}}

    path = tmp_path / "x.csv"
    # A row without an area makes pandas write 3 as 3.0.
    install(answer(3, None))
    esios.update_csv(path, 600, start="2024-07", time_trunc="month")
    esios.update_csv(path, 600, time_trunc="month")
    assert not caplog.records
    install(answer(3, None, 1))
    esios.update_csv(path, 600, time_trunc="month")
    assert "fetched only from its last period on: geo_id 1. Update" in caplog.text
    assert len(pd.read_csv(path)) == 3


@pytest.mark.parametrize(
    ("start", "end", "name"),
    [("01/09/2025", "2025-10", "start"), ("2025-09", "2025-1", "end")],
)
def test_a_date_that_cannot_be_read_is_refused(
    esios: EsiosClient, tmp_path: Path, start: str, end: str, name: str
) -> None:
    """This function checks that an update by month names the forms of a start or end it can read."""
    api = install_grouping(GroupingApi())
    with pytest.raises(ValueError, match=f"^{name} must be YYYY-MM-DD"):
        esios.update_csv(
            tmp_path / "x.csv", 44, start=start, end=end, time_trunc="month"
        )
    assert api.queries == []


def test_a_date_that_cannot_be_read_still_goes_to_esios_by_the_hour() -> None:
    """This function checks that an hourly update passes other text through, as ``indicator`` does."""
    bounds = esios_client._whole_periods("2025-1", "2025-13", "hour")
    assert bounds == ("2025-1", "2025-13")


def test_a_day_without_dashes_is_the_whole_day(esios: EsiosClient) -> None:
    """This function checks that ``YYYYMMDD`` means what ``YYYY-MM-DD`` does."""
    api = install_grouping(GroupingApi())
    esios.indicator(44, start="20241027", end="20241027", time_trunc="hour")
    assert api.queries[0]["start_date"] == "2024-10-27T00:00:00"
    assert api.queries[0]["end_date"] == "2024-10-27T23:59:59"


@pytest.mark.parametrize(
    ("step", "bounds", "warnings"),
    [
        ("month", ("2024-06-15", "2024-07"), ["the first starts at 2024-06-15 00:00"]),
        ("month", ("2024-06", "2024-07-15"), ["the last ends at 2024-07-15 23:59"]),
        ("day", ("2024-07-01T15:00", None), ["the first starts at 2024-07-01 15:00"]),
        # Midnight in Spain, written in UTC, on the days the clock changes.
        ("day", ("2024-03-30T23:00:00Z", "2024-10-27T22:59:59Z"), []),
        ("month", ("2024-06", "2024-07"), []),
        # August is not over: partial whatever the end.
        ("month", ("2024-06", "2024-08-15"), []),
        ("month", (None, "2024-07"), []),
        ("month", ("soon", None), []),
        ("hour", ("2024-06-15T15:30", "2024-06-16"), []),
    ],
)
def test_indicator_warns_about_partial_periods(
    monkeypatch: pytest.MonkeyPatch,
    esios: EsiosClient,
    caplog: pytest.LogCaptureFixture,
    step: str,
    bounds: tuple[str | None, str | None],
    *,
    warnings: list[str],
) -> None:
    """This function checks that a range that cuts a day, month or year is sent as given, with a warning."""
    start, end = bounds
    sent: list[dict[str, str]] = []

    def raw(_path: str, params: dict[str, str]) -> dict[str, object]:
        """This function stands in for the request and records its query."""
        sent.append(params)
        return {"indicator": {}}

    monkeypatch.setattr(esios, "raw", raw)
    caplog.set_level(logging.WARNING, logger="pyesios")
    esios.indicator(44, start=start, end=end, time_trunc=step)
    assert [text.rpartition(": ")[2] for text in caplog.messages] == warnings
    expected = None if start is None else esios_client._fmt(start, end_of_day=False)
    assert sent[0].get("start_date") == expected


@pytest.mark.parametrize(
    ("step", "start", "end", "dates"),
    [
        ("month", "2024-05-10", "2024-07-20", ["2024-05-01", "2024-06-01", "2024-07-01"]),
        ("day", "2024-10-26T10:30", "2024-10-27", ["2024-10-26", "2024-10-27"]),
        ("day", "2024-03-31T03:15", "2024-04-01", ["2024-03-31", "2024-04-01"]),
        ("year", "2023-10-29T02:30", "2024-07", ["2023-01-01", "2024-01-01"]),
    ],
)  # fmt: skip
def test_tidy_dates_are_the_start_of_the_period(
    esios: EsiosClient, step: str, start: str, end: str, dates: list[str]
) -> None:
    """This function checks that a period dated at its first value gets its calendar start in the tidy shape."""
    install_grouping(GroupingApi())
    frame = esios.indicator(44, start=start, end=end, time_trunc=step, tidy=True)
    assert list(frame["date"]) == [pd.Timestamp(day) for day in dates]
    default = esios.indicator(44, start=start, end=end, time_trunc=step)
    assert default["datetime"].iloc[0] != frame["date"].iloc[0].tz_localize("UTC")


def test_tidy_dates_of_two_indicators_agree(esios: EsiosClient) -> None:
    """This function checks that a series that begins inside a month is dated like one that does not."""
    install_grouping(GroupingApi())
    query: dict[str, Any] = {
        "start": "2024-05",
        "end": "2024-07",
        "time_trunc": "month",
        "tidy": True,
    }
    whole = esios.indicator(9, **query)
    install_grouping(GroupingApi(first="2024-05-20 14:15"))
    late = esios.indicator(44, **query)
    assert len(whole.merge(late, on="date")) == 3


def _old_file(path: Path, esios: EsiosClient, *dates: str, tidy: bool) -> bytes:
    """This function writes a monthly file with a row at each local date, as version 0.5.0 did."""
    frame = esios.indicator(
        44, start="2024-05", end="2024-05", time_trunc="month", tidy=tidy
    )
    rows = pd.concat([frame] * len(dates), ignore_index=True)
    stamps = pd.to_datetime(pd.Series(dates))
    if tidy:
        rows["date"] = stamps
    else:
        rows["datetime"] = stamps.dt.tz_localize("Europe/Madrid").dt.tz_convert("UTC")
    rows.to_csv(path, index=False)
    return path.read_bytes()


@pytest.mark.parametrize(
    ("tidy", "dates"),
    [
        # Two rows for June.
        (False, ("2024-05-01", "2024-06-01", "2024-06-15")),
        (True, ("2024-05-01", "2024-06-01", "2024-06-15")),
        # One row, dated where a request had begun.
        (False, ("2024-05-01", "2024-06-15")),
        (True, ("2024-05-15", "2024-06-01")),
    ],
)
def test_a_file_with_partial_periods_is_refused(
    esios: EsiosClient, tmp_path: Path, dates: tuple[str, ...], *, tidy: bool
) -> None:
    """This function checks that rows a whole month would not replace stop the update, file untouched."""
    install_grouping(GroupingApi())
    path = tmp_path / "x.csv"
    written = _old_file(path, esios, *dates, tidy=tidy)
    query: dict[str, Any] = {
        "start": "2024-07",
        "end": "2024-07",
        "time_trunc": "month",
        "tidy": tidy,
    }
    with pytest.raises(ValueError, match=r"-15 00:00 for the month that starts on"):
        esios.update_csv(path, 44, **query)
    assert path.read_bytes() == written
    with pytest.raises(ValueError, match="The existing extract holds a value dated"):
        esios.new_observations(pd.read_csv(path), 44, **query)


def test_a_month_dated_at_its_first_value_still_updates(
    esios: EsiosClient, tmp_path: Path
) -> None:
    """This function checks that a default-shape series that begins inside a month is not taken for a fault."""
    install_grouping(GroupingApi(first="2024-05-17 08:00"))
    path = tmp_path / "x.csv"
    for end in ("2024-06", "2024-07"):
        esios.update_csv(path, 44, start="2024-01", end=end, time_trunc="month")
    assert [day for day, _ in _stored(path)] == [
        "2024-05-17 08:00",
        "2024-06-01 00:00",
        "2024-07-01 00:00",
    ]


def test_hourly_rows_are_not_taken_for_months(
    esios: EsiosClient, tmp_path: Path
) -> None:
    """This function checks that a monthly update of an hourly file is refused, other indicators aside."""
    install_grouping(GroupingApi())
    path = tmp_path / "x.csv"
    esios.update_csv(path, 9, start="2024-06-01", end="2024-06-02", tidy=True)
    # Another indicator may be stored by month in the same tidy file.
    query: dict[str, Any] = {
        "start": "2024-06",
        "end": "2024-06",
        "time_trunc": "month",
        "tidy": True,
    }
    esios.update_csv(path, 44, **query)
    with pytest.raises(ValueError, match="made with another time_trunc"):
        esios.update_csv(path, 9, **query)
    assert len(pd.read_csv(path)) == 49
