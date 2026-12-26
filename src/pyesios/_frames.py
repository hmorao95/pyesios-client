"""
This module provides private helpers for the opt-in outputs and the incremental CSV updates.

The client's data methods call :func:`finish_tidy` and :func:`as_polars` at the
end, and :meth:`~pyesios.EsiosClient.update_csv` and
:meth:`~pyesios.EsiosClient.new_observations` are thin wrappers over
:func:`update_csv_file` and :func:`new_rows`. The polars conversion, the tidy
column order and dtypes and the Parquet writer come from ``wrapkit``, shared by
the wrappers so their files can be combined. The timestamp handling and the
comparison behind :func:`new_rows` stay here: the default shape is keyed on a
tz-aware ``datetime`` compared in UTC, keys are typed from the fresh frame and
a shape mismatch is a clear error. So does :func:`check_periods`, which refuses a
stored file with rows that a whole day, month or year would not replace.
:func:`update_csv_file` hands the update to
wrapkit's ``update_frame``, which compares timestamp keys in UTC too, refuses a
file with other columns and writes it with the same bytes on every run.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import json  # For the note beside a CSV
import logging  # For the package logger the helpers report to
from pathlib import Path  # For the Parquet and CSV file paths
from typing import TYPE_CHECKING  # For imports needed only by the type checker

import pandas as pd  # For the pandas frames the helpers reshape
from wrapkit import frames as wrapkit_frames  # For the tidy conversion
from wrapkit.incremental import update_frame  # For updating a stored CSV in one call
from wrapkit.io import write_frame  # For writing the Parquet file

if TYPE_CHECKING:
    from collections.abc import Hashable, Sequence  # For key and column hints

    import polars as pl  # For the polars frame type hints

_log = logging.getLogger("pyesios")

#: Shown when polars is missing. It names this package's extra, under the PyPI
#: name ``pyesios-client`` (``esios-api``, the old name, is another project's).
_POLARS_HINT = (
    'polars is not installed; install it with pip install "pyesios-client[polars]"'
)

#: Columns that hold measured values; every other column (bar ``unit``) is part
#: of a row's key in :func:`key_columns`.
VALUE_COLUMNS = ("value",)

#: Text written for a timestamp key when comparing rows.
_KEY_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S"


def as_polars(frame: pd.DataFrame) -> pl.DataFrame:
    """
    This function converts a pandas DataFrame to polars, importing polars lazily.

    Args:
        frame (pd.DataFrame): The frame to convert.

    Returns:
        pl.DataFrame: The same rows and columns as a polars DataFrame.

    Raises:
        ImportError: If polars is not installed; the message says to
            ``pip install "pyesios-client[polars]"``.
    """
    try:
        import polars as pl  # For converting the result (an optional extra)  # ruff: ignore[import-outside-top-level] - optional dependency, imported on demand
    except ImportError as exc:
        raise ImportError(_POLARS_HINT) from exc
    return pl.from_pandas(frame)


def finish_tidy(frame: pd.DataFrame, dims: Sequence[str]) -> pd.DataFrame:
    """
    This function gives a long frame the tidy column order, dtypes and sort order.

    Integer codes with gaps (which pandas stores as floats) are first turned
    back into integers, so ``geo_id`` reads ``8741``, not ``8741.0``; the
    shared :func:`wrapkit.frames.tidy_frame` does the rest.

    Args:
        frame (pd.DataFrame): Rows with ``date`` (tz-naive), the dimension
            columns, ``value`` and ``unit``.
        dims (Sequence[str]): The dimension columns, in order.

    Returns:
        pd.DataFrame: Exactly ``date``, the dimensions, ``value`` (float64) and
        ``unit`` (string), sorted by the dimensions then ``date``.
    """
    frame = frame.copy()
    for dim in dims:
        column = frame[dim]
        if pd.api.types.is_float_dtype(column) and (column.dropna() % 1 == 0).all():
            frame[dim] = column.astype("Int64")
    return wrapkit_frames.tidy_frame(frame, dims)


def write_parquet(frame: pd.DataFrame, path: str | Path) -> Path:
    """
    This function writes a frame to Parquet without its index and logs the row count.

    Args:
        frame (pd.DataFrame): The rows to write.
        path (str | Path): Destination ``.parquet`` path.

    Returns:
        Path: The path that was written.
    """
    written = write_frame(frame, path, "parquet")
    _log.info("Wrote %d rows to %s", len(frame), written)
    return written


#: ``time_trunc`` values whose periods are calendar days or longer, and their
#: pandas frequency. Their timestamps are local times, so the tidy ``date`` keeps
#: the local calendar date instead of converting to UTC (which would shift it to
#: 23:00 or 22:00 of the day before).
CALENDAR_TRUNCS = {"day": "D", "month": "M", "year": "Y"}

#: Zone of ESIOS's days, months and years.
ZONE = "Europe/Madrid"

#: Columns that say when a value applies (``datetime_utc`` and ``tz_time``
#: repeat the default shape's ``datetime``).
_TIME_COLUMNS = frozenset({"date", "datetime", "datetime_utc", "tz_time"})

#: Ending of the note beside a default-shape CSV that names its indicator.
_NOTE_SUFFIX = ".indicator.json"

#: Length of ``YYYY-MM-DDTHH:MM:SS``, the wall-clock part of an ISO timestamp.
_WALL_CLOCK_LENGTH = 19

#: Where the ``HH:MM:SS`` time of day starts in an ISO timestamp.
_TIME_OF_DAY_START = 11


def _all_local_midnights(stamps: pd.Series) -> bool:
    """
    This function tells whether every timestamp is a local midnight (time of day ``00:00:00``).

    Args:
        stamps (pd.Series): ISO 8601 timestamps with a UTC offset, as text.

    Returns:
        bool: True when there is at least one timestamp and all of them fall at
        local midnight, as daily, monthly and yearly periods do.
    """
    present = stamps.dropna().astype(str)
    times = present.str.slice(_TIME_OF_DAY_START, _WALL_CLOCK_LENGTH)
    return not present.empty and bool((times == "00:00:00").all())


def _calendar_start(local: pd.Series, time_trunc: str) -> pd.Series:
    """
    This function returns the start of the day, month or year that holds each local time.

    Args:
        local (pd.Series): Tz-naive local times.
        time_trunc (str): ``"day"``, ``"month"`` or ``"year"``.

    Returns:
        pd.Series: The first instant of each period; NaT stays NaT.
    """
    starts: pd.Series = local.dt.to_period(CALENDAR_TRUNCS[time_trunc]).dt.start_time
    return starts


def period_start(stamps: pd.Series, time_trunc: str | None) -> pd.Series:
    """
    This function turns the API's tz-aware ISO timestamps into the tidy, tz-naive ``date``.

    Sub-daily data (``hour``, ``fifteen_minutes``, ...) is converted to UTC and
    the zone dropped. Daily, monthly and yearly data gets the start of its local
    calendar period (the offset is dropped without converting), so a month is
    dated on its 1st: ESIOS's documentation dates a period at its first
    value, which can be later. Without a ``time_trunc`` ESIOS answers at the
    indicator's own granularity, so the data decides: timestamps that are all
    local midnights are daily or longer periods and keep their local date;
    anything else is sub-daily and goes to UTC.

    Args:
        stamps (pd.Series): ISO 8601 timestamps with a UTC offset, as text.
        time_trunc (str | None): The granularity the data was requested at
            (``None`` when none was requested).

    Returns:
        pd.Series: ``datetime64[ns]`` period starts; invalid values are NaT.
    """
    calendar = time_trunc in CALENDAR_TRUNCS
    if calendar or (not time_trunc and _all_local_midnights(stamps)):
        wall = stamps.astype(str).str.slice(0, _WALL_CLOCK_LENGTH)
        local = pd.to_datetime(wall, errors="coerce", format="%Y-%m-%dT%H:%M:%S")
        return _calendar_start(local, str(time_trunc)) if calendar else local
    utc = pd.to_datetime(stamps, utc=True, errors="coerce")
    return utc.dt.tz_localize(None)


# -- incremental updates ----------------------------------------------------
def key_columns(frame: pd.DataFrame) -> list[str]:
    """
    This function returns the columns that identify a row: all but the value and unit columns.

    In the default shape that is the timestamp column; in the tidy shape it is
    ``date`` plus the dimension columns (``date`` is the only time column there,
    so it has to be part of the key). ``geo_ids`` lists the areas added up under
    ``geo_agg``. An area that reports late changes the list and the value
    together, so the list is part of the key only where nothing else tells the
    rows apart (the groups of ``geo_trunc``).

    Args:
        frame (pd.DataFrame): A fetched frame.

    Returns:
        list[str]: The key columns, in frame order.
    """
    keys = [c for c in frame.columns if c not in VALUE_COLUMNS and c != "unit"]
    others = [c for c in keys if c != "geo_ids"]
    if others != keys and not frame.duplicated(others).any():
        return others
    return keys


def _value_columns(frame: pd.DataFrame) -> list[str]:
    """
    This function returns the value columns present in ``frame``.

    Args:
        frame (pd.DataFrame): A fetched frame.

    Returns:
        list[str]: The measured-value columns, in frame order.
    """
    return [c for c in frame.columns if c in VALUE_COLUMNS]


def _key_text(column: pd.Series, reference: pd.Series) -> pd.Series:
    """
    This function renders one key column as comparable text.

    A CSV round trip turns timestamps into strings (with their UTC offset) and
    codes into numbers or text, so both sides are normalised the same way:
    timestamps are parsed and written in UTC when ``reference`` is tz-aware,
    everything else is cast to string, and missing values become ``""``.

    Args:
        column (pd.Series): The column to render (fresh or stored).
        reference (pd.Series): The freshly fetched column, which sets the type.

    Returns:
        pd.Series: The column as strings, on ``column``'s index.
    """
    if pd.api.types.is_datetime64_any_dtype(reference):
        aware = isinstance(reference.dtype, pd.DatetimeTZDtype)
        stamps = pd.to_datetime(column, utc=aware, errors="coerce")
        return stamps.dt.strftime(_KEY_TIME_FORMAT).fillna("")
    as_object = column.astype(object)
    return as_object.where(column.notna(), "").astype(str)


def read_existing(
    existing: pd.DataFrame | str | Path, fresh: pd.DataFrame
) -> pd.DataFrame:
    """
    This function loads a prior extract as a DataFrame.

    A path is read as CSV with its key columns as strings (so codes such as
    ``0042`` or an id column with gaps keep their exact text); a missing file is
    an empty extract, and so is a blank or zero-byte file (older versions wrote
    one when the first fetch was empty). A DataFrame is copied, so the caller's
    frame is untouched.

    Args:
        existing (pd.DataFrame | str | Path): The prior extract or a CSV path.
        fresh (pd.DataFrame): The freshly fetched frame (sets the key columns).

    Returns:
        pd.DataFrame: The prior extract; empty if the file does not exist or
        has no header.
    """
    if isinstance(existing, pd.DataFrame):
        return existing.copy()
    path = Path(existing)
    try:
        header = pd.read_csv(path, nrows=0).columns
    except (FileNotFoundError, pd.errors.EmptyDataError):
        return fresh.iloc[0:0].copy()
    # Hashable keys: older pandas-stubs (Python 3.10) type the mapping that way.
    text_keys: dict[Hashable, type[str]] = {
        c: str for c in key_columns(fresh) if c in header
    }
    return pd.read_csv(path, dtype=text_keys)


def _check_areas(existing: pd.DataFrame | str | Path, fresh: pd.DataFrame) -> None:
    """
    This function refuses a prior extract that holds two values for one period and other areas.

    Version 0.5.0 and earlier took the contributing areas (``geo_ids``) for a
    part of the key, so a value to which another area was added later stood
    beside the old one.

    Args:
        existing (pd.DataFrame | str | Path): The prior extract or a CSV path.
        fresh (pd.DataFrame): The freshly fetched frame.

    Raises:
        ValueError: If two rows differ only in their value and areas.
    """
    keys = key_columns(fresh)
    if "geo_ids" not in fresh.columns or "geo_ids" in keys:
        return
    stored = read_existing(existing, fresh)
    if not set(keys) <= set(stored.columns):
        return
    held = pd.DataFrame({key: _key_text(stored[key], fresh[key]) for key in keys})
    twice = held[held.duplicated()]
    if twice.empty:
        return
    name = "The existing extract" if isinstance(existing, pd.DataFrame) else existing
    msg = (
        f"{name} holds two values for {twice['datetime'].iloc[0]} (UTC): version 0.5.0 "
        "and earlier kept the old one when another area was added to it (geo_ids). "
        "Delete the file and fetch it again from its first date, or use another file."
    )
    raise ValueError(msg)


def _noted_indicator(note: Path) -> str | None:
    """
    This function reads which indicator a CSV holds, from the note beside it.

    Args:
        note (Path): The note, which may have been written by hand.

    Returns:
        str | None: The indicator id, or ``None`` without a note.

    Raises:
        ValueError: If the note is not such an object.
    """
    if not note.exists():
        return None
    try:
        return str(json.loads(note.read_text(encoding="utf-8-sig"))["indicator_id"])
    except (KeyError, TypeError, ValueError) as error:
        msg = f'{note} must hold JSON such as {{"indicator_id": "44"}}'
        raise ValueError(msg) from error


def check_indicator(
    existing: pd.DataFrame | str | Path, indicator_id: int | str
) -> None:
    """
    This function refuses a default-shape extract of another indicator than the one asked for.

    Its rows do not name the indicator, so an update would overwrite one with
    the other. A file without a note passes, and so does a DataFrame without
    ``indicator_id`` in its ``attrs``.

    Args:
        existing (pd.DataFrame | str | Path): The prior extract or a CSV path;
            a missing or zero-byte file passes.
        indicator_id (int | str): The indicator asked for.

    Raises:
        ValueError: If the extract holds another indicator.
    """
    name, hint = "The existing extract", ""
    if isinstance(existing, pd.DataFrame):
        held = existing.attrs.get("indicator_id")
    else:
        path = Path(existing)
        if not path.exists() or path.stat().st_size == 0:
            return
        name = str(path)
        note = path.with_name(path.name + _NOTE_SUFFIX)
        held = _noted_indicator(note)
        hint = f" If this CSV replaced another one there, delete {note.name}."
    if held is None or str(held) == str(indicator_id):
        return
    msg = (
        f"{name} holds indicator {held} and not {indicator_id}. Its rows do not name "
        "the indicator, so an update would mix the two: use another file, or delete "
        "this one and fetch the full period again. A file made with tidy=True can "
        f"hold several indicators.{hint}"
    )
    raise ValueError(msg)


def _note_indicator(path: Path, fresh: pd.DataFrame, *, created: bool) -> None:
    """
    This function notes the indicator of a default-shape CSV beside it, in ``<file>.indicator.json``.

    A tidy file names the indicator in each row, so a note left from an
    earlier file at that path is removed.

    Args:
        path (Path): The CSV: about to be created, or already updated.
        fresh (pd.DataFrame): The freshly fetched frame, with ``indicator_id``
            in its ``attrs``.
        created (bool): Whether the CSV is new; an older one without a note is
            logged.
    """
    note = path.with_name(path.name + _NOTE_SUFFIX)
    if "indicator_id" in fresh.columns:
        note.unlink(missing_ok=True)
        return
    indicator_id = str(fresh.attrs["indicator_id"])
    if not created:
        if note.exists():
            return
        _log.warning(
            "%s does not say which indicator it holds (there was no %s beside it); "
            "noted as %s, the one asked for. If it held another, delete it and fetch "
            "it again",
            path,
            note.name,
            indicator_id,
        )
    text = json.dumps({"indicator_id": indicator_id}, indent=2) + "\n"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(text, encoding="utf-8", newline="\n")


def own_rows(existing: pd.DataFrame | str | Path, fresh: pd.DataFrame) -> pd.DataFrame:
    """
    This function returns the stored rows of the series in ``fresh``.

    Rows of other series (another indicator in a tidy file, say) are left out:
    their time step and their last period are their own.

    Args:
        existing (pd.DataFrame | str | Path): The prior extract or a CSV path.
        fresh (pd.DataFrame): The freshly fetched frame.

    Returns:
        pd.DataFrame: The rows; none when the extract holds no such series or
        is of the other shape.
    """
    stored = read_existing(existing, fresh)
    time = "date" if "date" in fresh.columns else "datetime"
    series = [key for key in key_columns(fresh) if key not in _TIME_COLUMNS]
    if fresh.empty or not {time, *series} <= set(stored.columns) & set(fresh.columns):
        return stored.iloc[0:0]
    if not series:
        return stored
    mine, theirs = (
        pd.MultiIndex.from_frame(
            pd.DataFrame({key: _key_text(frame[key], fresh[key]) for key in series})
        )
        for frame in (fresh, stored)
    )
    return stored[theirs.isin(mine)]


def _area_codes(frame: pd.DataFrame) -> pd.Series:
    """
    This function returns the area of each row as text, ``8741.0`` (from a column with gaps) as ``8741``.

    Args:
        frame (pd.DataFrame): Rows of either shape with a ``geo_id``.

    Returns:
        pd.Series: The codes.
    """
    codes: pd.Series = frame["geo_id"].astype(str).str.removesuffix(".0")
    return codes


def held_rows(
    existing: pd.DataFrame | str | Path, indicator_id: int | str, areas: object
) -> pd.DataFrame:
    """
    This function returns the stored rows of an indicator, before anything is fetched.

    Args:
        existing (pd.DataFrame | str | Path): The prior extract or a CSV path.
        indicator_id (int | str): The indicator asked for. Rows of the default
            shape do not name theirs (see :func:`check_indicator`).
        areas (object): The areas asked for: one, a list, or ``None`` for all.

    Returns:
        pd.DataFrame: The rows; none if one of ``areas`` has no row, or the
        extract is missing or has no dates.
    """
    if isinstance(existing, pd.DataFrame):
        stored = existing
    else:
        try:
            stored = pd.read_csv(existing, dtype=str)
        except (FileNotFoundError, pd.errors.EmptyDataError):
            return pd.DataFrame()
    if not {"date", "datetime"} & set(stored.columns):
        return pd.DataFrame()
    if "indicator_id" in stored.columns:
        stored = stored[stored["indicator_id"].astype(str) == str(indicator_id)]
    if areas is not None and "geo_id" in stored.columns:
        wanted = {str(area) for area in (areas if isinstance(areas, list) else [areas])}
        codes = _area_codes(stored)
        stored = stored[codes.isin(wanted if wanted <= set(codes) else ())]
    return stored


def warn_new_areas(held: pd.DataFrame, fresh: pd.DataFrame) -> None:
    """
    This function logs a warning for areas that an update without a start found and the extract lacks.

    They are stored from the last period of the others, not from their own first.

    Args:
        held (pd.DataFrame): The stored rows, from :func:`held_rows`.
        fresh (pd.DataFrame): The freshly fetched frame.
    """
    if "geo_id" not in held.columns or "geo_id" not in fresh.columns:
        return
    new = sorted(set(_area_codes(fresh)) - set(_area_codes(held)))
    if new:
        _log.warning(
            "New to the extract, and fetched only from its last period on: geo_id %s. "
            "Update once with start to fetch what came before",
            ", ".join(new),
        )


def _local_times(frame: pd.DataFrame) -> pd.Series:
    """
    This function returns when each row applies, in Spanish local time.

    Args:
        frame (pd.DataFrame): Rows of either shape, fetched or read from CSV.

    Returns:
        pd.Series: The tidy shape's ``date`` as it is (it is local for days,
        months and years), or the default shape's ``datetime`` without its
        zone; invalid values are NaT.
    """
    if "date" in frame.columns:
        return pd.to_datetime(frame["date"], errors="coerce", format="ISO8601")
    stamps = pd.to_datetime(
        frame["datetime"], utc=True, errors="coerce", format="ISO8601"
    )
    return stamps.dt.tz_convert(ZONE).dt.tz_localize(None)


def last_time(stored: pd.DataFrame) -> pd.Timestamp | None:
    """
    This function returns the latest local time among stored daily, monthly or yearly rows.

    Args:
        stored (pd.DataFrame): Rows from :func:`own_rows` or :func:`held_rows`.

    Returns:
        pd.Timestamp | None: The time, or ``None`` without a valid one.
    """
    if stored.empty:
        return None
    latest = _local_times(stored).max()
    return None if pd.isna(latest) else latest


def check_periods(
    existing: pd.DataFrame | str | Path,
    stored: pd.DataFrame,
    fresh: pd.DataFrame,
    time_trunc: str,
) -> None:
    """
    This function refuses a prior extract with rows that whole days, months or years would not replace.

    A row is replaced by the fetched one with the same date. A month stored
    from its 15th and dated there would therefore stay beside the whole month,
    dated on the 1st. The daily or hourly rows of a file made with another
    ``time_trunc`` would stay too.

    Args:
        existing (pd.DataFrame | str | Path): The prior extract or a CSV path,
            for the message.
        stored (pd.DataFrame): Its rows of the fetched series, from
            :func:`own_rows`.
        fresh (pd.DataFrame): The freshly fetched frame.
        time_trunc (str): ``"day"``, ``"month"`` or ``"year"``.

    Raises:
        ValueError: If a period has rows of two dates, or a tidy date is not
            the start of its period.
    """
    if stored.empty:
        return
    series = [key for key in key_columns(fresh) if key not in _TIME_COLUMNS]
    held, got = (
        pd.DataFrame(
            {key: _key_text(rows[key], fresh[key]) for key in series}
            | {
                "_period": _calendar_start(_local_times(rows), time_trunc),
                "_time": _local_times(rows),
            }
        ).drop_duplicates()
        for rows in (stored, fresh)
    )
    times = pd.concat([held, got], ignore_index=True).drop_duplicates()
    odd = times.duplicated([*series, "_period"], keep=False)
    if "date" in fresh.columns:
        odd |= times["_time"] != times["_period"]
    # An unreadable date has no period, so it cannot be judged.
    odd &= times["_period"].notna()
    if not odd.any():
        return
    # The first such period, and its latest date: the one that is not its start.
    first = times[odd].sort_values(["_period", "_time"])
    period = first["_period"].iloc[0]
    when = first.loc[first["_period"] == period, "_time"].max()
    name = "The existing extract" if isinstance(existing, pd.DataFrame) else existing
    msg = (
        f"{name} holds a value dated {when:%Y-%m-%d %H:%M} for the {time_trunc} that "
        f"starts on {period:%Y-%m-%d}, and it would stay beside the whole "
        f"{time_trunc}. Version 0.5.0 and earlier stored such rows when start lay "
        f"inside a {time_trunc}. A file made with another time_trunc has them too, "
        f"and so has one that is not tidy when ESIOS adds values at the beginning of "
        f"a stored {time_trunc}. Delete the file and fetch it again from its first "
        "date, or use another file."
    )
    raise ValueError(msg)


def select_new(
    fresh: pd.DataFrame,
    existing: pd.DataFrame,
    *,
    include_revisions: bool = True,
) -> pd.DataFrame:
    """
    This function returns the rows of ``fresh`` that are new (or revised) versus ``existing``.

    A fresh row is new when its key is absent from ``existing``. With
    ``include_revisions``, a row whose key exists but whose value differs is
    selected too (a missing stored value that is now filled counts as revised;
    two missing values count as equal).

    Args:
        fresh (pd.DataFrame): The freshly fetched frame.
        existing (pd.DataFrame): The prior extract.
        include_revisions (bool): Also select rows whose value has changed.

    Returns:
        pd.DataFrame: The selected rows of ``fresh``, index reset.

    Raises:
        ValueError: If ``existing`` lacks one of the key columns (for example a
            default-shape file compared with a tidy fetch).
    """
    fresh = fresh.reset_index(drop=True)
    if fresh.empty or existing.empty:
        return fresh
    keys = key_columns(fresh)
    missing = [k for k in keys if k not in existing.columns]
    if missing:
        msg = (
            f"The existing extract has no {', '.join(missing)} column(s); was it "
            "written in the other shape (tidy=True versus the default)?"
        )
        raise ValueError(msg)
    existing = existing.reset_index(drop=True)
    left = pd.DataFrame({k: _key_text(fresh[k], fresh[k]) for k in keys})
    right = pd.DataFrame({k: _key_text(existing[k], fresh[k]) for k in keys})
    values = [c for c in _value_columns(fresh) if c in existing.columns]
    for col in values:
        right[f"_prev_{col}"] = pd.to_numeric(existing[col], errors="coerce")
    right["_seen"] = 1
    right = right.drop_duplicates(subset=keys, keep="last")
    merged = left.merge(right, on=keys, how="left")
    seen = merged["_seen"].notna()
    selected = ~seen
    if include_revisions:
        for col in values:
            current = pd.to_numeric(fresh[col], errors="coerce")
            previous = merged[f"_prev_{col}"]
            differs = (current != previous) & ~(current.isna() & previous.isna())
            selected |= seen & differs
    return fresh[selected.to_numpy()].reset_index(drop=True)


def new_rows(
    existing: pd.DataFrame | str | Path,
    fresh: pd.DataFrame,
    *,
    include_revisions: bool = True,
) -> pd.DataFrame:
    """
    This function returns the rows of ``fresh`` missing from (or revised against) ``existing``.

    Args:
        existing (pd.DataFrame | str | Path): The prior extract or a CSV path.
        fresh (pd.DataFrame): The freshly fetched frame.
        include_revisions (bool): Also return rows whose value has changed.

    Returns:
        pd.DataFrame: The new (and revised) rows.
    """
    _check_areas(existing, fresh)
    prior = read_existing(existing, fresh)
    new = select_new(fresh, prior, include_revisions=include_revisions)
    _log.info("%d new/revised rows versus the existing extract", len(new))
    return new


def update_csv_file(path: str | Path, fresh: pd.DataFrame) -> pd.DataFrame:
    """
    This function upserts ``fresh`` into the CSV at ``path`` and returns the changed rows.

    The update is wrapkit's ``update_frame``. The first run writes ``fresh``
    whole, unless it has no columns at all (an empty answer in the default
    shape), which would make a blank file; then no file is written yet. Later
    runs keep stored rows absent from ``fresh``, overwrite revised values and
    append new keys. Rows are sorted by the key (``date`` last) and the file
    has the same bytes on every run; if nothing changed it is left untouched.
    Timestamp keys are compared in UTC, so rows written with changing UTC
    offsets still match. A zero-byte or blank file counts as no prior extract.
    A default-shape file gets a note of its indicator beside it.

    Args:
        path (str | Path): The CSV to create or update.
        fresh (pd.DataFrame): The freshly fetched frame.

    Returns:
        pd.DataFrame: The new and revised rows; empty if already up to date.

    Raises:
        SchemaChangeError: If the stored file has other columns than ``fresh``
            (for example a default-shape file updated with a tidy fetch); a
            ``ValueError``, raised by wrapkit's ``update_frame``.
        ValueError: If the file holds two values for one period and other
            areas.
    """  # ruff: ignore[extraneous-docstring-exception] - raised by update_frame
    path = Path(path)
    fresh = fresh.reset_index(drop=True)
    if fresh.columns.empty:
        # An empty answer in the default shape has no columns: nothing to add,
        # and on a first run writing it would leave a blank file.
        if path.exists():
            _log.info("%s is already up to date", path)
        else:
            _log.info("Nothing fetched; %s not created", path)
        return fresh
    if path.exists() and path.stat().st_size and not path.read_bytes().strip():
        # A blank file (as older versions wrote) holds no extract; wrapkit
        # reads a zero-byte file as a first run.
        path.write_bytes(b"")
    _check_areas(path, fresh)
    keys = key_columns(fresh)
    dates = [k for k in keys if pd.api.types.is_datetime64_any_dtype(fresh[k])]
    order = [k for k in keys if k != "date"] + (["date"] if "date" in keys else [])
    values = _value_columns(fresh)
    created = not path.exists() or path.stat().st_size == 0
    if created:
        # Before the file: a note without a file does nothing, while a file without
        # a note is taken for whatever indicator is asked for next.
        _note_indicator(path, fresh, created=True)
    result = update_frame(
        path,
        fresh,
        keys,
        order,
        value_cols=values,
        number_cols=values,
        text_cols=[k for k in keys if k not in dates],
        date_cols=dates,
    )
    if result.created:
        _log.info("Created %s with %d rows", path, result.rows)
    elif not result.written:
        _log.info("%s is already up to date", path)
    else:
        _log.info(
            "Upserted %d new/revised rows into %s (%d rows total)",
            len(result.changes),
            path,
            result.rows,
        )
    if not created:
        _note_indicator(path, fresh, created=False)
    return result.changes


def empty_quantity_units(path: str | Path, fresh: pd.DataFrame) -> None:
    """
    This function empties the unit column of a tidy CSV where it holds the indicator's quantity.

    Version 0.5.0 and earlier stored ESIOS's ``magnitud`` there, such as
    ``Precio``, which is no unit. Only rows of the fetched indicator are
    changed, so the file reads as one fetched whole; nothing else is touched.

    Args:
        path (str | Path): The CSV, already updated.
        fresh (pd.DataFrame): The freshly fetched frame, with the quantity in
            its ``attrs``.
    """
    quantity = fresh.attrs.get("magnitud")
    if quantity is None or fresh.empty or "indicator_id" not in fresh.columns:
        return
    stored = pd.read_csv(path, dtype=str, keep_default_na=False)
    wrong = stored["indicator_id"].isin(fresh["indicator_id"]) & (
        stored["unit"] == quantity
    )
    if not wrong.any():
        return
    stored.loc[wrong, "unit"] = ""
    write_frame(stored, path, "csv")
    _log.info(
        "Emptied the unit of %d rows in %s: %r is a quantity",
        wrong.sum(),
        path,
        quantity,
    )
