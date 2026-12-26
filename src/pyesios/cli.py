"""
This module provides the command-line interface for :mod:`pyesios`, built with python-fire.

The ``pyesios`` console script and ``python -m pyesios`` both run :func:`cli`,
which switches piped output to UTF-8 and runs :func:`main`. That exposes the
:class:`~pyesios.client.EsiosClient` catalog, time-series and archive methods
as subcommands. The token is read from ``ESIOS_TOKEN``; the ``archive`` command
needs none.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import io  # For spotting the text streams to switch to UTF-8
import json  # For printing the ``raw`` answer as JSON
import logging  # For the package logger
import sys  # For the standard streams and the exit code
from pathlib import Path  # For the default archive folder and the log file path
from typing import TYPE_CHECKING, Any  # For type-only imports and the params hint

from wrapkit.cli import (
    resolve_out,  # For the outputs folder
    run,  # For running Fire
    set_parse_fns,  # For arguments that Fire must not interpret
)
from wrapkit.io import write_frame  # For writing CSV, JSON and Parquet output
from wrapkit.log import LOG_LEVELS, configure_logging  # For the CLI's log setup

from pyesios.client import EsiosClient  # For the client the CLI wraps
from pyesios.exceptions import EsiosError  # For the errors shown as one line

if TYPE_CHECKING:
    import pandas as pd  # For the catalog frame hints

_CATALOG_COLUMNS = ["id", "name"]

_log = logging.getLogger("pyesios")

# Levels accepted by the CLI's ``--log-level`` flag.
_LOG_LEVELS = LOG_LEVELS

# Marks the handlers the CLI installs, so reconfiguring replaces them instead of
# stacking duplicates.
_CLI_HANDLER_FLAG = "_pyesios_cli_handler"

# Boolean flags pinned to ``True`` wherever they appear (see ``main``).
_BOOL_FLAGS = ("tidy",)

# Default folder for CLI output files.
_OUTPUTS = "outputs"

# Digits in a bare year such as ``2024``, accepted for ``--start``/``--end``.
_YEAR_LENGTH = 4


def _configure_logging(
    level: str = "WARNING", log_file: str | Path | None = None
) -> None:
    """
    This function attaches the CLI's console (and optional file) handlers to the package logger.

    Only the command line calls this; the library itself never configures
    logging. The console handler writes colored records to stderr, so stdout
    keeps only the command's output and can still be piped. The file handler,
    when requested, appends every record down to DEBUG with full timestamps,
    whatever the console level. Calling it again replaces the handlers it added
    earlier rather than stacking duplicates.

    Args:
        level (str): Console threshold, one of ``DEBUG``, ``INFO``, ``WARNING``
            or ``ERROR`` (case-insensitive).
        log_file (str | Path | None): Path of a log file to append to, or
            ``None`` for console logging only.

    Raises:
        ValueError: If ``level`` is not one of the accepted names.
    """
    # Checked here, not only in wrapkit: Fire passes ``--log-level 10`` as an
    # int, which needs ``str()`` before ``upper()``.
    name = str(level).upper()
    if name not in _LOG_LEVELS:
        msg = f"log_level must be one of {', '.join(_LOG_LEVELS)}, got {level!r}."
        raise ValueError(msg)
    configure_logging(
        _log, name, str(log_file) if log_file else None, flag=_CLI_HANDLER_FLAG
    )


def _date_arg(value: object, *, end: bool) -> str | None:
    """
    This function turns a ``--start``/``--end`` value from the command line into date text.

    Fire parses digits-only values as numbers, so ``--start 2023`` arrives as
    the integer 2023 and would otherwise reach the API as ``start_date=2023``,
    which is not a date ESIOS documents. A bare four-digit year is read as the
    whole year (the first day for ``start``, the last for ``end``, which is
    inclusive); any other digits-only value is rejected with a clear message.
    Everything else passes through as text, as before.

    Args:
        value (object): The raw value Fire passed, or ``None``.
        end (bool): Whether this is the (inclusive) end of the range.

    Returns:
        str | None: The date text, or ``None`` if no value was given.

    Raises:
        ValueError: If the value is digits only but not a four-digit year.
    """
    if value is None:
        return None
    text = str(value)
    if text.isdigit():
        if len(text) == _YEAR_LENGTH:
            return f"{text}-12-31" if end else f"{text}-01-01"
        name = "end" if end else "start"
        msg = f"{name} must be YYYY-MM-DD, an ISO datetime or a year, got {text!r}"
        raise ValueError(msg)
    return text


class _Cli:
    """
    This class is the command-line facade over :class:`EsiosClient`, exposed through python-fire.

    Each method becomes a subcommand. Tables are returned as text; writers return
    a status line. A bare output filename is written into ``outputs/``.

    The constructor's parameters become global flags, accepted with any
    command: ``--log-level`` and ``--log-file``.
    """

    def __init__(
        self,
        log_level: str = "WARNING",
        log_file: str | None = None,
    ) -> None:
        """
        This method sets up CLI logging and the client; tests replace ``_client`` with a stub.

        Args:
            log_level (str): Console log threshold: ``DEBUG``, ``INFO``,
                ``WARNING`` (default, quiet) or ``ERROR``. Log lines go to
                stderr, so command output on stdout stays clean.
            log_file (str | None): Append a full DEBUG log with timestamps to
                this file. A bare filename is written into ``outputs/``.
        """
        _configure_logging(log_level, self._resolve_out(log_file) if log_file else None)
        self._client = EsiosClient()

    @staticmethod
    def _resolve_out(path: str) -> str:
        """
        This method routes a bare filename into the ``outputs/`` folder.

        Args:
            path (str): The user-supplied destination path.

        Returns:
            str: The resolved path to write to.
        """
        return resolve_out(path)

    @staticmethod
    def _catalog_text(frame: pd.DataFrame) -> str:
        """
        This method renders the id and name columns of a catalog listing.

        Args:
            frame (pd.DataFrame): The catalog rows.

        Returns:
            str: The listing rendered as text.
        """
        cols = [c for c in _CATALOG_COLUMNS if c in frame.columns]
        return frame[cols or list(frame.columns)].to_string(index=False)

    def indicators(self, text: str | None = None) -> str:
        """
        This method lists the indicator catalog, optionally filtered by name.

        Args:
            text (str | None): Free-text filter on the indicator names.

        Returns:
            str: The id and name of each indicator, as text.
        """
        return self._catalog_text(self._client.indicators(text))

    def search(self, text: str) -> str:
        """
        This method searches the indicator catalog by name (e.g. ``restricciones``).

        Args:
            text (str): Free-text filter on the indicator names.

        Returns:
            str: The id and name of each matching indicator, as text.
        """
        return self._catalog_text(self._client.search(text))

    def indicator(
        self,
        indicator_id: int,
        *,
        start: str | None = None,
        end: str | None = None,
        time_trunc: str = "hour",
        time_agg: str | None = None,
        geo_ids: int | list[int] | None = None,
        out: str | None = None,
        tidy: bool = False,
    ) -> str:
        """
        This method fetches one indicator's time series and prints it or writes it to ``out``.

        Args:
            indicator_id (int): Numeric ESIOS indicator id, e.g. ``884``.
            start (str | None): Start date, ``YYYY-MM-DD`` or ISO datetime; a
                bare year, quarter or month (``2024``, ``2024-Q2``,
                ``2024-06``) means its first day.
            end (str | None): End date, inclusive; a bare year, quarter or
                month means its last day.
            time_trunc (str): ``hour``, ``day``, ``month`` or ``year``.
            time_agg (str | None): ``sum`` or ``average``: how the values in
                one ``time_trunc`` period are combined. ESIOS documents ``sum``
                as its default; use ``average`` for prices.
            geo_ids (int | list[int] | None): One of the indicator's geo ids or
                a list of them, e.g. ``8741`` for peninsular Spain in ``1001``;
                every area without it.
            out (str | None): Write here instead of printing; a ``.json`` suffix
                writes JSON records, ``.parquet`` Parquet, anything else CSV.
            tidy (bool): Use the tidy columns ``date``, ``indicator_id``,
                ``geo_id``, ``geo_name``, ``value`` and ``unit``.

        Returns:
            str: The rendered table, or a status line when ``out`` is used.
        """
        frame = self._client.indicator(
            indicator_id,
            start=_date_arg(start, end=False),
            end=_date_arg(end, end=True),
            time_trunc=time_trunc,
            time_agg=time_agg,
            geo_ids=geo_ids,
            tidy=tidy,
        )
        if not out:
            return frame.to_string(index=False)
        out = self._resolve_out(out)
        # Chosen here rather than by wrapkit's suffix rule, which would write
        # ``.xlsx`` as Excel; this command writes anything else as CSV.
        lowered = out.lower()
        if lowered.endswith(".parquet"):
            write_frame(frame, out, "parquet")
        elif lowered.endswith(".json"):
            write_frame(frame, out, "json")
        else:
            write_frame(frame, out, "csv")
        _log.info("Wrote %d rows to %s", len(frame), out)
        return f"Wrote {len(frame):,} rows -> {out}"

    def to_parquet(
        self,
        path: str,
        indicator_id: int,
        *,
        start: str | None = None,
        end: str | None = None,
        time_trunc: str = "hour",
        time_agg: str | None = None,
        geo_ids: int | list[int] | None = None,
        tidy: bool = False,
    ) -> str:
        """
        This method writes one indicator's time series to a Parquet file.

        Args:
            path (str): Destination ``.parquet`` path; a bare name goes to
                ``outputs/``.
            indicator_id (int): Numeric ESIOS indicator id, e.g. ``884``.
            start (str | None): Start date, ``YYYY-MM-DD``, ISO datetime, year,
                quarter or month.
            end (str | None): End date, inclusive (a year, quarter or month
                covers the whole period).
            time_trunc (str): ``hour``, ``day``, ``month`` or ``year``.
            time_agg (str | None): ``sum`` or ``average``: how the values in
                one ``time_trunc`` period are combined. ESIOS documents ``sum``
                as its default; use ``average`` for prices.
            geo_ids (int | list[int] | None): A geo id or a list of them.
            tidy (bool): Write the tidy columns.

        Returns:
            str: A status line naming the file written.
        """
        target = self._client.to_parquet(
            self._resolve_out(path),
            indicator_id,
            start=_date_arg(start, end=False),
            end=_date_arg(end, end=True),
            time_trunc=time_trunc,
            time_agg=time_agg,
            geo_ids=geo_ids,
            tidy=tidy,
        )
        return f"Wrote {target}"

    def update_csv(
        self,
        path: str,
        indicator_id: int,
        *,
        start: str | None = None,
        end: str | None = None,
        time_trunc: str = "hour",
        time_agg: str | None = None,
        geo_ids: int | list[int] | None = None,
        tidy: bool = False,
    ) -> str:
        """
        This method creates or incrementally updates a CSV of one indicator's values.

        Args:
            path (str): The CSV to create or update; a bare name goes to
                ``outputs/``.
            indicator_id (int): Numeric ESIOS indicator id, e.g. ``884``.
            start (str | None): Start date, ``YYYY-MM-DD``, ISO datetime, year,
                quarter or month. Without it days, months and years go on from
                the last one stored.
            end (str | None): End date, inclusive (a year, quarter or month
                covers the whole period).
            time_trunc (str): ``hour``, ``day``, ``month`` or ``year``.
            time_agg (str | None): ``sum`` or ``average``: how the values in
                one ``time_trunc`` period are combined. ESIOS documents ``sum``
                as its default; use ``average`` for prices.
            geo_ids (int | list[int] | None): A geo id or a list of them.
            tidy (bool): Use the tidy columns.

        Returns:
            str: A status line with the number of new or revised rows.
        """
        target = self._resolve_out(path)
        changed = self._client.update_csv(
            target,
            indicator_id,
            start=_date_arg(start, end=False),
            end=_date_arg(end, end=True),
            time_trunc=time_trunc,
            time_agg=time_agg,
            geo_ids=geo_ids,
            tidy=tidy,
        )
        return f"Wrote {len(changed):,} new/revised rows -> {target}"

    def archive(
        self, archive_id: int, day: str, *, out: str | None = None, locale: str = "es"
    ) -> str:
        """
        This method downloads one day's archive file, such as ``34`` (I90DIA); no token needed.

        Args:
            archive_id (int): Numeric ESIOS archive id, e.g. ``34``.
            day (str): The day, ``YYYY-MM-DD``.
            out (str | None): Destination file or folder. A folder is one that
                exists, or a name that ends in a slash (``raw/``); any other
                bare name is a file in ``outputs/``. By default the file is
                written into ``outputs/``. In a folder it keeps the name ESIOS
                gives it.
            locale (str): ``es`` (default) or ``en``.

        Returns:
            str: A status line naming the file written.
        """
        if out:
            target = out if Path(out).is_dir() else self._resolve_out(out)
        else:
            Path(_OUTPUTS).mkdir(parents=True, exist_ok=True)
            target = _OUTPUTS
        written = self._client.save_archive(target, archive_id, str(day), locale=locale)
        return f"Wrote {written}"

    def raw(self, path: str, params: dict[str, Any] | None = None) -> str:
        """
        This method GETs an arbitrary ESIOS path and prints the JSON response.

        Args:
            path (str): The API path, e.g. ``/indicators/884``.
            params (dict[str, Any] | None): Query parameters, as JSON on the
                command line: ``'{"time_trunc": "day"}'``.

        Returns:
            str: The response as indented JSON.

        Raises:
            ValueError: If ``params`` is not a JSON object (fire passes text it
                cannot parse as a plain string).
        """
        if params is not None and not isinstance(params, dict):
            msg = f'--params must be a JSON object such as \'{{"time_trunc": "day"}}\', got {params!r}'
            raise ValueError(msg)
        return json.dumps(self._client.raw(path, params), indent=2, ensure_ascii=False)


def main() -> None:
    """
    This function runs the Fire-generated command-line interface.

    An expected error (missing or rejected token, HTTP or network failure, bad
    argument) prints a one-line ``Error: ...`` and exits with code 1; the
    traceback still goes to the log (shown with ``--log-level DEBUG`` and
    always written to ``--log-file``). A bare ``--tidy`` is pinned to ``True``,
    so it works anywhere on the command line. The text of a search is passed on
    as typed; Fire would read a list into ``"precio, demanda"``.
    """
    set_parse_fns(_Cli, {"text": str})
    run(
        _Cli,
        name="pyesios",
        logger=_log,
        expected=(EsiosError, ValueError, OSError),
        bool_flags=_BOOL_FLAGS,
    )


def _utf8_pipes() -> None:
    """
    This function writes UTF-8 to stdout and stderr when they are pipes or files.

    On Windows, Python writes to a pipe or a file in the ANSI code page
    (cp1252), so Spanish text (indicator and region names such as
    ``Península``) piped to another program or redirected to a file arrives
    garbled or fails to encode. An interactive console is left alone: Python
    already writes Unicode to it. The original streams are changed, as
    colorama (imported with colorlog) wraps ``sys.stdout`` on Windows and
    writes through to them.
    """
    for stream in (sys.__stdout__, sys.__stderr__):
        if isinstance(stream, io.TextIOWrapper) and not stream.isatty():
            stream.reconfigure(encoding="utf-8")


def cli() -> None:
    """
    This function runs the ``pyesios`` console script (and ``python -m pyesios``).

    The console-script wrapper passes the entry point's return value to
    ``sys.exit``; this returns ``None``, so a successful command exits 0
    after Fire has printed its output. Piped output is UTF-8.
    """
    _utf8_pipes()
    main()


if __name__ == "__main__":
    cli()
