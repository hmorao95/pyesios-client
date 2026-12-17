"""Tests for :mod:`pyesios._frames`: tidy output, polars, Parquet and incremental updates."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pandas as pd
import pytest

from fakes import (
    INDICATOR_PAYLOAD,
    hourly_payload,
    install,
)
from pyesios import EsiosClient
from pyesios._frames import finish_tidy  # ruff: ignore[import-private-name] - tests exercise the helper directly


def test_indicator_default_output_unchanged(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """Without the switches the raw value columns come back as before."""
    install(INDICATOR_PAYLOAD)
    frame = esios.indicator(44)
    assert list(frame.columns) == ["datetime", "value", "geo_id"]


def test_indicator_tidy_hourly_is_utc(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """Hourly tidy dates are UTC and tz-naive; rows sort by dimensions, date."""
    install(hourly_payload(1.0, 2.0))
    frame = esios.indicator(44, tidy=True)
    assert list(frame.columns) == [
        "date",
        "indicator_id",
        "geo_id",
        "geo_name",
        "value",
        "unit",
    ]
    assert frame["date"].dtype == "datetime64[ns]"
    for dim in ("indicator_id", "geo_id", "geo_name"):
        assert frame[dim].dtype == "string"
    assert frame["value"].dtype == "float64"
    assert isinstance(frame["unit"].dtype, pd.StringDtype)
    assert list(frame["geo_id"]) == ["8741", "8741", "8742", "8742"]
    assert frame["date"].iloc[0] == pd.Timestamp("2023-12-31 23:00")
    assert set(frame["indicator_id"]) == {"44"}
    assert set(frame["unit"]) == {"€/MWh"}


def test_indicator_tidy_daily_keeps_local_calendar_date(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """Daily and longer periods are dated on their local start, not UTC."""
    payload = {
        "indicator": {
            "values": [
                {"datetime": "2024-07-01T00:00:00.000+02:00", "value": "x"},
                {"datetime": "2024-06-01T00:00:00.000+02:00", "value": 3},
            ]
        }
    }
    install(payload)
    frame = esios.indicator(884, time_trunc="month", tidy=True)
    assert list(frame["date"]) == [
        pd.Timestamp("2024-06-01"),
        pd.Timestamp("2024-07-01"),
    ]
    assert pd.isna(frame["value"].iloc[1])
    assert frame["unit"].isna().all()
    assert frame["geo_id"].isna().all()


def test_indicator_tidy_native_granularity_follows_the_data(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """With time_trunc=None, local midnights keep their date; hours go to UTC."""
    daily = {
        "indicator": {
            "values": [
                {"datetime": "2024-06-01T00:00:00.000+02:00", "value": 1},
                {"datetime": "2024-06-02T00:00:00.000+02:00", "value": 2},
            ]
        }
    }
    install(daily)
    frame = esios.indicator(1, time_trunc=None, tidy=True)
    assert list(frame["date"]) == [
        pd.Timestamp("2024-06-01"),
        pd.Timestamp("2024-06-02"),
    ]
    install(hourly_payload(1.0, 2.0))
    frame = esios.indicator(44, time_trunc=None, tidy=True)
    assert frame["date"].iloc[0] == pd.Timestamp("2023-12-31 23:00")


def test_indicator_tidy_empty(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """An indicator without values gives an empty frame with the tidy columns."""
    install({"indicator": {"values": []}})
    frame = esios.indicator(1, tidy=True)
    assert frame.empty
    assert frame.columns[0] == "date"


def test_tidy_integer_codes_with_gaps() -> None:
    """Float-typed integer codes (gaps make pandas use floats) keep their text."""
    frame = pd.DataFrame(
        {"date": ["2024-01-01"] * 2, "g": [8741.0, None], "value": [1, 2], "unit": None}
    )
    assert list(finish_tidy(frame, ["g"])["g"].fillna("NA")) == ["8741", "NA"]


def test_indicator_switches_need_a_dataframe(esios: EsiosClient) -> None:
    """tidy/as_polars with as_dataframe=False is an error, before any request."""
    with pytest.raises(ValueError, match="as_dataframe=True"):
        esios.indicator(44, as_dataframe=False, tidy=True)


def test_indicator_as_polars(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """as_polars returns polars frames in both shapes."""
    pl = pytest.importorskip("polars")
    install(hourly_payload(1.0))
    default = esios.indicator(44, as_polars=True)
    assert isinstance(default, pl.DataFrame)
    assert "datetime" in default.columns
    tidy = esios.indicator(44, tidy=True, as_polars=True)
    assert tidy.columns == [
        "date",
        "indicator_id",
        "geo_id",
        "geo_name",
        "value",
        "unit",
    ]


def test_indicator_as_polars_missing(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """Without polars, the ImportError names the extra to install."""
    install(hourly_payload(1.0))
    monkeypatch.setitem(sys.modules, "polars", None)
    with pytest.raises(ImportError, match=r'pip install "esios-api\[polars\]"'):
        esios.indicator(44, as_polars=True)


@pytest.mark.parametrize("tidy", [False, True])
def test_to_parquet_round_trip(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path, *, tidy: bool
) -> None:
    """The Parquet file reads back equal to the fetched frame."""
    install(hourly_payload(1.0, 2.0))
    path = esios.to_parquet(tmp_path / "x.parquet", 44, tidy=tidy)
    expected = esios._frame(44, tidy=tidy)
    pd.testing.assert_frame_equal(pd.read_parquet(path), expected)


def test_frame_rejects_non_pandas(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """The file methods need a pandas frame."""
    install(hourly_payload(1.0))
    with pytest.raises(TypeError, match="not supported"):
        esios.to_parquet("never.parquet", 44, as_polars=True)


@pytest.mark.parametrize("tidy", [False, True])
def test_update_csv_cycle(
    monkeypatch: pytest.MonkeyPatch,
    esios: EsiosClient,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    *,
    tidy: bool,
) -> None:
    """First run, idempotent rerun, a revision plus a new hour, kept history."""
    caplog.set_level(logging.INFO, logger="pyesios")
    path = tmp_path / "ind.csv"
    install(hourly_payload(1.0, 2.0))
    assert len(esios.update_csv(path, 44, tidy=tidy)) == 4
    assert f"Created {path} with 4 rows" in caplog.text

    before = path.read_bytes()
    assert esios.update_csv(path, 44, tidy=tidy).empty
    assert path.read_bytes() == before
    assert "is already up to date" in caplog.text

    install(hourly_payload(1.0, 2.5, 3.0))
    changed = esios.update_csv(path, 44, tidy=tidy)
    assert sorted(changed["value"]) == [2.5, 3.0, 102.5, 103.0]
    assert "Upserted 4 new/revised rows" in caplog.text
    stored = pd.read_csv(path)
    assert len(stored) == 6
    assert 2.0 not in set(stored["value"])

    install(hourly_payload(1.0))
    assert esios.update_csv(path, 44, tidy=tidy).empty
    assert len(pd.read_csv(path)) == 6


def test_update_csv_empty_first_run_writes_no_blank_file(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path
) -> None:
    """An empty first fetch creates no file; the next fetch writes it whole."""
    path = tmp_path / "ind.csv"
    install({"indicator": {"name": "n", "values": []}})
    assert esios.update_csv(path, 44).empty
    assert not path.exists()
    install(hourly_payload(1.0))
    assert len(esios.update_csv(path, 44)) == 2
    assert len(pd.read_csv(path)) == 2


@pytest.mark.parametrize(
    "content", [b"", b"\n", b"\r\n"], ids=["zero-byte", "lf", "crlf"]
)
def test_update_csv_blank_stored_file_is_no_prior_extract(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path, content: bytes
) -> None:
    """A blank file (as older versions wrote) counts as no prior extract."""
    path = tmp_path / "ind.csv"
    path.write_bytes(content)
    install(hourly_payload(1.0))
    assert len(esios.new_observations(path, 44)) == 2
    assert len(esios.update_csv(path, 44)) == 2
    assert len(pd.read_csv(path)) == 2


def test_new_observations(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path
) -> None:
    """Only missing (and optionally revised) rows come back, CSV or frame."""
    install(hourly_payload(1.0, 2.0, geo_name=None))
    existing = esios._frame(44)
    path = tmp_path / "prior.csv"
    existing.to_csv(path, index=False)
    assert len(esios.new_observations(tmp_path / "missing.csv", 44)) == 4
    install(hourly_payload(1.5, 2.0, 3.0, geo_name=None))
    for prior in (existing, path):
        new = esios.new_observations(prior, 44)
        assert sorted(new["value"]) == [1.5, 3.0, 101.5, 103.0]
    only_new = esios.new_observations(path, 44, include_revisions=False)
    assert sorted(only_new["value"]) == [3.0, 103.0]
    with pytest.raises(ValueError, match="other shape"):
        esios.new_observations(path, 44, tidy=True)
