"""This module tests :mod:`pyesios._frames`: tidy output, polars, Parquet and incremental updates."""

from __future__ import annotations  # For postponed evaluation of annotations

import json  # For reading the note beside a CSV
import logging  # For the INFO level caught by caplog
import sys  # For hiding polars
from pathlib import Path  # For the tmp_path hints

import pandas as pd  # For the expected frames and dtypes
import pytest  # For fixtures, parametrize and raises checks
from wrapkit.incremental import SchemaChangeError  # For the shape-change error

from fakes import (
    INDICATOR_PAYLOAD,  # For the canned indicator
    hourly_payload,  # For hourly indicator answers
    install,  # For serving canned answers
)
from pyesios import (
    EsiosClient,  # For the client fixture hint
    _frames,  # For making its writes fail  # ruff: ignore[import-private-name] - no public name for them
)
from pyesios._frames import finish_tidy  # For the tidy helper under test  # ruff: ignore[import-private-name] - tests exercise the helper directly


def test_indicator_default_output_unchanged(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """This function checks that without the switches the raw value columns come back as before."""
    install(INDICATOR_PAYLOAD)
    frame = esios.indicator(44)
    assert list(frame.columns) == ["datetime", "value", "geo_id"]


def test_indicator_tidy_hourly_is_utc(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """This function checks that hourly tidy dates are UTC and tz-naive; rows sort by dimensions, date."""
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
    assert frame["unit"].isna().all()


def test_indicator_tidy_daily_keeps_local_calendar_date(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """This function checks that daily and longer periods are dated on their local start, not UTC."""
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
    """This function checks that with time_trunc=None, local midnights keep their date; hours go to UTC."""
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
    """This function checks that an indicator without values gives an empty frame with the tidy columns."""
    install({"indicator": {"values": []}})
    frame = esios.indicator(1, tidy=True)
    assert frame.empty
    assert frame.columns[0] == "date"


def test_tidy_integer_codes_with_gaps() -> None:
    """This function checks that float-typed integer codes (gaps make pandas use floats) keep their text."""
    frame = pd.DataFrame(
        {"date": ["2024-01-01"] * 2, "g": [8741.0, None], "value": [1, 2], "unit": None}
    )
    assert list(finish_tidy(frame, ["g"])["g"].fillna("NA")) == ["8741", "NA"]


def test_indicator_switches_need_a_dataframe(esios: EsiosClient) -> None:
    """This function checks that tidy/as_polars with as_dataframe=False is an error, before any request."""
    with pytest.raises(ValueError, match="as_dataframe=True"):
        esios.indicator(44, as_dataframe=False, tidy=True)


def test_indicator_as_polars(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """This function checks that as_polars returns polars frames in both shapes."""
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
    """This function checks that without polars, the ImportError names this package's extra, never esios-api[polars]."""
    install(hourly_payload(1.0))
    monkeypatch.setitem(sys.modules, "polars", None)
    with pytest.raises(
        ImportError, match=r'pip install "pyesios-client\[polars\]"$'
    ) as info:
        esios.indicator(44, as_polars=True)
    # The PyPI name esios-api, this package's old name, is another project's.
    assert "esios-api" not in str(info.value)


@pytest.mark.parametrize("tidy", [False, True])
def test_the_quantity_is_not_taken_for_a_unit(
    esios: EsiosClient, *, tidy: bool
) -> None:
    """This function checks that ``magnitud``, such as "Precio", is an attribute and never a unit."""
    install(hourly_payload(1.0, 2.0))
    frame = esios.indicator(44, tidy=tidy)
    assert frame.attrs == {
        "indicator_id": 44,
        "name": "Combined cycle PVP",
        "magnitud": "Precio",
    }
    assert not frame.isin(["Precio"]).any(axis=None)
    # An answer without the field, or with an empty one.
    indicators: list[dict[str, object]] = [{}, {"magnitud": []}, {"magnitud": None}]
    for indicator in indicators:
        install({"indicator": indicator})
        assert esios.indicator(44, tidy=tidy).attrs["magnitud"] is None


def test_update_csv_empties_a_unit_that_is_a_quantity(
    esios: EsiosClient, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that a tidy file from version 0.5.0 loses the quantity in its unit column."""
    caplog.set_level(logging.INFO, logger="pyesios")
    path, whole = tmp_path / "x.csv", tmp_path / "whole.csv"
    install(hourly_payload(1.0, 2.0, 3.0))
    esios.update_csv(whole, 44, tidy=True)
    old = pd.read_csv(whole, dtype=str).assign(unit="Precio")
    old.loc[0, "value"] = "9.0"
    others = [old.assign(indicator_id="7", unit="MWh"), old.assign(indicator_id="9")]
    pd.concat([old, *others]).to_csv(path, index=False)
    # The last hour lies outside the range fetched now. One value was revised;
    # the unit is no revision.
    install(hourly_payload(1.0, 2.0))
    assert len(esios.update_csv(path, 44, tidy=True)) == 1
    stored = pd.read_csv(path, dtype=str)
    units = stored.fillna({"unit": "none"}).groupby("indicator_id")["unit"].unique()
    assert {key: list(unit) for key, unit in units.items()} == {
        "44": ["none"],
        "7": ["MWh"],
        "9": ["Precio"],
    }
    mine = stored[stored["indicator_id"] == "44"].reset_index(drop=True)
    pd.testing.assert_frame_equal(mine, pd.read_csv(whole, dtype=str))
    assert "Emptied the unit of 2 rows" in caplog.text
    # Nothing left to do: the file is not written again.
    before = path.stat().st_mtime_ns
    assert esios.update_csv(path, 44, tidy=True).empty
    assert path.stat().st_mtime_ns == before


@pytest.mark.parametrize("tidy", [False, True])
def test_to_parquet_round_trip(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path, *, tidy: bool
) -> None:
    """This function checks that the Parquet file reads back equal to the fetched frame."""
    install(hourly_payload(1.0, 2.0))
    path = esios.to_parquet(tmp_path / "x.parquet", 44, tidy=tidy)
    expected = esios._frame(44, tidy=tidy)
    pd.testing.assert_frame_equal(pd.read_parquet(path), expected)


def test_frame_rejects_non_pandas(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """This function checks that the file methods need a pandas frame."""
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
    """This function checks a first run, an idempotent rerun, a revision plus a new hour, and kept history."""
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
    """This function checks that an empty first fetch creates no file; the next fetch writes it whole."""
    path = tmp_path / "ind.csv"
    install({"indicator": {"name": "n", "values": []}})
    assert esios.update_csv(path, 44).empty
    assert not path.exists()
    install(hourly_payload(1.0))
    assert len(esios.update_csv(path, 44)) == 2
    assert len(pd.read_csv(path)) == 2


def test_update_csv_empty_later_fetch_keeps_the_file(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path
) -> None:
    """This function checks that a later fetch without values leaves the stored file as it was."""
    path = tmp_path / "ind.csv"
    install(hourly_payload(1.0))
    esios.update_csv(path, 44)
    written = path.read_bytes()
    install({"indicator": {"name": "n", "values": []}})
    assert esios.update_csv(path, 44).empty
    assert path.read_bytes() == written


def test_update_csv_refuses_the_other_shape(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path
) -> None:
    """This function checks that a tidy update of a default-shape CSV raises and leaves the file as it was."""
    path = tmp_path / "ind.csv"
    install(hourly_payload(1.0))
    esios.update_csv(path, 44)
    written = path.read_bytes()
    with pytest.raises(SchemaChangeError, match="lack"):
        esios.update_csv(path, 44, tidy=True)
    assert path.read_bytes() == written


@pytest.mark.parametrize(
    "content", [b"", b"\n", b"\r\n"], ids=["zero-byte", "lf", "crlf"]
)
def test_update_csv_blank_stored_file_is_no_prior_extract(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path, content: bytes
) -> None:
    """This function checks that a blank file (as older versions wrote) counts as no prior extract."""
    path = tmp_path / "ind.csv"
    path.write_bytes(content)
    install(hourly_payload(1.0))
    assert len(esios.new_observations(path, 44)) == 2
    assert len(esios.update_csv(path, 44)) == 2
    assert len(pd.read_csv(path)) == 2


def test_new_observations(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path
) -> None:
    """This function checks that only missing (and optionally revised) rows come back, CSV or frame."""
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


def test_update_csv_refuses_another_indicator(
    esios: EsiosClient, tmp_path: Path
) -> None:
    """This function checks that a default-shape file, whose rows name no indicator, holds only one."""
    path = tmp_path / "x.csv"
    install(hourly_payload(1.0, 2.0, 3.0))
    esios.update_csv(path, 9)
    note = tmp_path / "x.csv.indicator.json"
    assert json.loads(note.read_text("utf-8")) == {"indicator_id": "9"}
    before = path.read_bytes()
    fake = install(hourly_payload(7.0, 8.0))
    message = r"x\.csv holds indicator 9 and not 44\. .*, delete x\.csv\.indicator"
    with pytest.raises(ValueError, match=message):
        esios.update_csv(path, 44)
    with pytest.raises(ValueError, match=message):
        esios.new_observations(path, "44")
    assert path.read_bytes() == before
    assert not fake.requests
    # Its own indicator goes on, as a number or as text.
    assert len(esios.update_csv(path, "9")) == 4
    # A new file at the same place may hold another one.
    path.unlink()
    assert len(esios.update_csv(path, 44)) == 4
    assert json.loads(note.read_text("utf-8")) == {"indicator_id": "44"}


def test_a_failed_first_write_leaves_no_file_without_its_note(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path
) -> None:
    """This function checks that the note is there before the file, and binds nobody without it."""
    path = tmp_path / "new" / "x.csv"
    install(hourly_payload(1.0))

    def fail(*_args: object, **_kwargs: object) -> None:
        """This function stands in for a write that fails."""
        msg = "disk full"
        raise OSError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", fail)
        with pytest.raises(OSError, match="disk full"):
            esios.update_csv(path, 9)
        assert not path.exists()
    with monkeypatch.context() as patch:
        patch.setattr(_frames, "update_frame", fail)
        with pytest.raises(OSError, match="disk full"):
            esios.update_csv(path, 9)
    note = path.with_name("x.csv.indicator.json")
    assert note.exists()
    assert len(esios.update_csv(path, 44)) == 2
    assert json.loads(note.read_text("utf-8")) == {"indicator_id": "44"}


def test_new_observations_refuses_a_frame_of_another_indicator(
    esios: EsiosClient,
) -> None:
    """This function checks the indicator a fetched frame carries; one without it is taken as given."""
    install(hourly_payload(1.0))
    prior = esios.indicator(9)
    with pytest.raises(ValueError, match="The existing extract holds indicator 9"):
        esios.new_observations(prior, 44)
    assert esios.new_observations(prior, 9).empty
    prior.attrs = {}
    assert esios.new_observations(prior, 44).empty


def test_a_tidy_file_holds_several_indicators(
    esios: EsiosClient, tmp_path: Path
) -> None:
    """This function checks that the tidy shape, whose rows name the indicator, needs no note."""
    path = tmp_path / "x.csv"
    install(hourly_payload(1.0))
    esios.update_csv(path, 9)
    path.unlink()
    for indicator_id in (9, 44):
        assert len(esios.update_csv(path, indicator_id, tidy=True)) == 2
    assert len(pd.read_csv(path)) == 4
    assert [item.name for item in tmp_path.iterdir()] == ["x.csv"]
    prior = esios.indicator(9, tidy=True)
    assert len(esios.new_observations(prior, 44, tidy=True)) == 2


def test_a_file_without_a_note_is_taken_as_asked_once(
    esios: EsiosClient, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that a file from version 0.5.0 still updates, with one warning."""
    path = tmp_path / "x.csv"
    install(hourly_payload(1.0))
    esios.update_csv(path, 9)
    note = tmp_path / "x.csv.indicator.json"
    assert not caplog.records
    note.unlink()
    assert esios.update_csv(path, 9).empty
    assert "x.csv does not say which indicator it holds" in caplog.text
    caplog.clear()
    assert esios.update_csv(path, 9).empty
    assert not caplog.records
    # A note written by hand: a byte order mark, and the id as a number.
    note.write_text('{"indicator_id": 9}', encoding="utf-8-sig")
    assert esios.update_csv(path, 9).empty
    for text in ("indicator 9", "[9]", "{}"):
        note.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError, match=r"x\.csv\.indicator\.json must hold"):
            esios.update_csv(path, 9)


def test_no_note_without_a_file(esios: EsiosClient, tmp_path: Path) -> None:
    """This function checks that an answer without values leaves neither a file nor a note."""
    install({"indicator": {"values": []}})
    esios.update_csv(tmp_path / "x.csv", 9)
    assert not list(tmp_path.iterdir())


def _grouped(*rows: tuple[str, float, list[int]]) -> dict[str, object]:
    """This function returns values added up over areas (``geo_agg``), with the areas that contributed."""
    return {
        "indicator": {
            "values": [
                {"value": value, "datetime": stamp, "geo_ids": areas}
                for stamp, value, areas in rows
            ]
        }
    }


def test_an_area_that_reports_late_revises_the_value(
    esios: EsiosClient, tmp_path: Path
) -> None:
    """This function checks that the contributing areas are not part of a row's key."""
    path = tmp_path / "x.csv"
    later = ("2024-06-01T01:00+02:00", 3.5, [1, 2])
    install(_grouped(("2024-06-01T00:00+02:00", 1.0, [1]), later))
    esios.update_csv(path, 9, geo_agg="sum")
    prior = pd.read_csv(path)
    install(_grouped(("2024-06-01T00:00+02:00", 2.5, [1, 2]), later))
    assert list(esios.new_observations(prior, 9, geo_agg="sum")["value"]) == [2.5]
    assert list(esios.update_csv(path, 9, geo_agg="sum")["value"]) == [2.5]
    stored = pd.read_csv(path)
    assert list(stored["value"]) == [2.5, 3.5]
    assert list(stored["geo_ids"]) == ["[1, 2]", "[1, 2]"]
    before = path.read_bytes()
    assert esios.update_csv(path, 9, geo_agg="sum").empty
    assert path.read_bytes() == before


def test_the_repeated_hour_keeps_both_values(
    esios: EsiosClient, tmp_path: Path
) -> None:
    """This function checks that 02:00 before and after the clock goes back are two values."""
    summer, winter = "2024-10-27T02:00+02:00", "2024-10-27T02:00+01:00"
    install(_grouped((summer, 1.0, [1]), (winter, 2.0, [1, 2])))
    path = tmp_path / "x.csv"
    for changed in (2, 0):
        assert len(esios.update_csv(path, 9, geo_agg="sum")) == changed


def test_groups_told_apart_only_by_their_areas_are_kept(
    esios: EsiosClient, tmp_path: Path
) -> None:
    """This function checks that several groups at one time (``geo_trunc``) stay separate rows."""
    install(
        _grouped(
            ("2024-06-01T00:00+02:00", 1.0, [1]),
            ("2024-06-01T00:00+02:00", 2.0, [2, 3]),
        )
    )
    path = tmp_path / "x.csv"
    for changed in (2, 0):
        assert len(esios.update_csv(path, 9, geo_trunc="country")) == changed
    assert list(pd.read_csv(path)["value"]) == [1.0, 2.0]


def test_a_file_with_a_value_stored_twice_is_refused(
    esios: EsiosClient, tmp_path: Path
) -> None:
    """This function checks that a file in which version 0.5.0 kept both values is not updated."""
    path = tmp_path / "x.csv"
    install(
        _grouped(
            ("2024-06-01T00:00+02:00", 1.0, [1]),
            ("2024-06-01T01:00+02:00", 3.5, [1, 2]),
        )
    )
    esios.update_csv(path, 9, geo_agg="sum")
    old = pd.read_csv(path)
    twice = old.iloc[[0]].assign(value=2.5, geo_ids="[1, 2]")
    pd.concat([twice, old]).to_csv(path, index=False)
    before = path.read_bytes()
    install(_grouped(("2024-06-01T02:00+02:00", 4.0, [1, 2])))
    with pytest.raises(
        ValueError, match=r"x\.csv holds two values for 2024-05-31T22:00"
    ):
        esios.update_csv(path, 9, geo_agg="sum")
    with pytest.raises(ValueError, match="The existing extract holds two values"):
        esios.new_observations(pd.read_csv(path), 9, geo_agg="sum")
    assert path.read_bytes() == before
