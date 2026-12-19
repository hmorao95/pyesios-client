"""
This module provides private helpers for the opt-in outputs and the incremental CSV updates.

The client's data methods call :func:`finish_tidy` and :func:`as_polars` at the
end, and :meth:`~pyesios.EsiosClient.update_csv` and
:meth:`~pyesios.EsiosClient.new_observations` are thin wrappers over
:func:`update_csv_file` and :func:`new_rows`. The polars conversion, the tidy
column order and dtypes and the Parquet writer come from ``wrapkit``, shared by
the wrappers so their files can be combined. The timestamp handling and the
incremental logic stay here: the default shape is keyed on a tz-aware
``datetime`` compared in UTC, keys are typed from the fresh frame, a shape
mismatch is a clear error and the merged file is sorted on typed keys, none of
which ``wrapkit.incremental`` does.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import logging  # For the package logger the helpers report to
from pathlib import Path  # For the Parquet and CSV file paths
from typing import TYPE_CHECKING  # For imports needed only by the type checker

import pandas as pd  # For the pandas frames the helpers reshape
from wrapkit import frames as wrapkit_frames  # For the tidy conversion
from wrapkit.io import write_frame  # For writing the Parquet file

if TYPE_CHECKING:
    from collections.abc import Hashable, Sequence  # For key and column hints

    import polars as pl  # For the polars frame type hints

_log = logging.getLogger("pyesios")

#: Shown when polars is missing. The PyPI name ``esios-api`` belongs to an
#: unrelated project, so the hint never names an extra of that distribution:
#: ``pip install "esios-api[polars]"`` would fetch the other project from PyPI.
_POLARS_HINT = "polars is not installed; install it with pip install polars"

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
            ``pip install polars``.
    """
    # Not wrapkit.frames.as_polars: its hint names "<dist>[polars]" on PyPI,
    # where "esios-api" is someone else's package.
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


#: ``time_trunc`` values whose periods are calendar days or longer. Their
#: timestamps are local midnights, so the tidy ``date`` keeps the local
#: calendar date instead of converting to UTC (which would shift it to 23:00 or
#: 22:00 of the day before).
CALENDAR_TRUNCS = frozenset({"day", "month", "year"})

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


def period_start(stamps: pd.Series, time_trunc: str | None) -> pd.Series:
    """
    This function turns the API's tz-aware ISO timestamps into the tidy, tz-naive ``date``.

    Sub-daily data (``hour``, ``fifteen_minutes``, ...) is converted to UTC and
    the zone dropped. Daily, monthly and yearly data keeps the local wall-clock
    period start (the offset is dropped without converting), so a month is
    dated on its 1st. Without a ``time_trunc`` ESIOS answers at the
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
    if time_trunc in CALENDAR_TRUNCS or (
        not time_trunc and _all_local_midnights(stamps)
    ):
        wall = stamps.astype(str).str.slice(0, _WALL_CLOCK_LENGTH)
        return pd.to_datetime(wall, errors="coerce", format="%Y-%m-%dT%H:%M:%S")
    utc = pd.to_datetime(stamps, utc=True, errors="coerce")
    return utc.dt.tz_localize(None)


# -- incremental updates ----------------------------------------------------
def key_columns(frame: pd.DataFrame) -> list[str]:
    """
    This function returns the columns that identify a row: all but the value and unit columns.

    In the default shape that is the timestamp column; in the tidy shape it is
    ``date`` plus the dimension columns (``date`` is the only time column there,
    so it has to be part of the key).

    Args:
        frame (pd.DataFrame): A fetched frame.

    Returns:
        list[str]: The key columns, in frame order.
    """
    return [c for c in frame.columns if c not in VALUE_COLUMNS and c != "unit"]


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


def _align(frame: pd.DataFrame, fresh: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    """
    This function casts ``frame``'s key columns to the types of ``fresh`` for concatenation.

    Timestamp keys are parsed into ``fresh``'s dtype (same time zone); other
    keys become strings, so stored and fresh rows collide on the same key.

    Args:
        frame (pd.DataFrame): A stored or fresh frame.
        fresh (pd.DataFrame): The freshly fetched frame.
        keys (list[str]): The key columns.

    Returns:
        pd.DataFrame: A copy of ``frame`` with aligned key columns.
    """
    out = frame.copy()
    for key in keys:
        reference = fresh[key]
        if isinstance(reference.dtype, pd.DatetimeTZDtype):
            parsed = pd.to_datetime(out[key], utc=True, errors="coerce")
            out[key] = parsed.dt.tz_convert(reference.dtype.tz)
        elif pd.api.types.is_datetime64_any_dtype(reference):
            out[key] = pd.to_datetime(out[key], errors="coerce")
        else:
            out[key] = _key_text(out[key], reference)
    return out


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
    prior = read_existing(existing, fresh)
    new = select_new(fresh, prior, include_revisions=include_revisions)
    _log.info("%d new/revised rows versus the existing extract", len(new))
    return new


def update_csv_file(path: str | Path, fresh: pd.DataFrame) -> pd.DataFrame:
    """
    This function upserts ``fresh`` into the CSV at ``path`` and returns the changed rows.

    The first run writes ``fresh`` whole, unless it has no columns at all (an
    empty answer in the default shape), which would make a blank file; then no
    file is written yet. Later runs keep stored rows absent from ``fresh``,
    overwrite revised values, append new keys, sort and rewrite the file. If
    nothing changed the file is left untouched.

    Args:
        path (str | Path): The CSV to create or update.
        fresh (pd.DataFrame): The freshly fetched frame.

    Returns:
        pd.DataFrame: The new and revised rows; empty if already up to date.
    """
    path = Path(path)
    fresh = fresh.reset_index(drop=True)
    if fresh.columns.empty and not path.exists():
        _log.info("Nothing fetched; %s not created", path)
        return fresh
    if not path.exists():
        fresh.to_csv(path, index=False)
        _log.info("Created %s with %d rows", path, len(fresh))
        return fresh
    existing = read_existing(path, fresh)
    changed = select_new(fresh, existing)
    if changed.empty:
        _log.info("%s is already up to date", path)
        return changed
    keys = key_columns(fresh)
    order = [k for k in keys if k != "date"] + (["date"] if "date" in keys else [])
    combined = (
        pd.concat(
            [_align(existing, fresh, keys), _align(fresh, fresh, keys)],
            ignore_index=True,
        )
        .drop_duplicates(subset=keys, keep="last")
        .sort_values(order, kind="stable")
        .reset_index(drop=True)
    )
    combined.to_csv(path, index=False)
    _log.info(
        "Upserted %d new/revised rows into %s (%d rows total)",
        len(changed),
        path,
        len(combined),
    )
    return changed
