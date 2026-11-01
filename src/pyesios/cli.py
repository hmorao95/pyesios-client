"""
Command-line interface for :mod:`pyesios`, built with python-fire.

The ``pyesios`` console script and ``python -m pyesios`` both run :func:`main`,
which exposes the :class:`~pyesios.client.EsiosClient` catalog and time-series
methods as subcommands. The token is read from ``ESIOS_TOKEN``.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pyesios.client import EsiosClient
from pyesios.exceptions import EsiosError

if TYPE_CHECKING:
    import pandas as pd

_CATALOG_COLUMNS = ["id", "name"]

_log = logging.getLogger("pyesios")

# Levels accepted by the CLI's ``--log-level`` flag.
_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")

# Marks the handlers the CLI installs, so reconfiguring replaces them instead of
# stacking duplicates.
_CLI_HANDLER_FLAG = "_pyesios_cli_handler"

# Digits in a bare year such as ``2024``, accepted for ``--start``/``--end``.
_YEAR_LENGTH = 4


class _PlainFormatter(logging.Formatter):
    """
    A file formatter that always renders tracebacks without color.

    ``logging`` caches a record's formatted traceback in ``exc_text`` for the
    next handler. The colored console formatter (on Python 3.13+) renders it
    with ANSI color codes, which would then leak into the log file; this
    formatter ignores the cache and formats the traceback itself.
    """

    def format(self, record: logging.LogRecord) -> str:
        """
        Format a record, re-rendering any traceback as plain text.

        Args:
            record (logging.LogRecord): The record to format.

        Returns:
            str: The formatted line(s).
        """
        cached, record.exc_text = record.exc_text, None
        try:
            return super().format(record)
        finally:
            record.exc_text = cached


def _configure_logging(
    level: str = "WARNING", log_file: str | Path | None = None
) -> None:
    """
    Attach the CLI's console (and optional file) handlers to the package logger.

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
    # Imported lazily, like fire: only the CLI needs colored output.
    import colorlog

    name = str(level).upper()
    if name not in _LOG_LEVELS:
        msg = f"log_level must be one of {', '.join(_LOG_LEVELS)}, got {level!r}."
        raise ValueError(msg)
    console_level = getattr(logging, name)

    # Drop the handlers a previous call installed, keep anything else.
    for handler in list(_log.handlers):
        if getattr(handler, _CLI_HANDLER_FLAG, False):
            _log.removeHandler(handler)
            handler.close()

    console = colorlog.StreamHandler(sys.stderr)
    console.setLevel(console_level)
    console.setFormatter(
        colorlog.ColoredFormatter(
            "%(log_color)s%(asctime)s - %(levelname)s%(reset)s %(message)s",
            datefmt="%H:%M:%S",
            log_colors={
                "DEBUG": "cyan",
                "INFO": "green",
                "WARNING": "yellow",
                "ERROR": "red",
                "CRITICAL": "red,bg_white",
            },
        )
    )
    handlers: list[logging.Handler] = [console]

    if log_file:
        file_handler = logging.FileHandler(log_file, mode="a", encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(
            _PlainFormatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        )
        handlers.append(file_handler)

    for handler in handlers:
        setattr(handler, _CLI_HANDLER_FLAG, True)
        _log.addHandler(handler)
    # The logger must pass the most verbose level any handler wants.
    _log.setLevel(logging.DEBUG if log_file else console_level)


def _date_arg(value: object, *, end: bool) -> str | None:
    """
    Turn a ``--start``/``--end`` value from the command line into date text.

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
    Command-line facade over :class:`EsiosClient`, exposed through python-fire.

    Each method becomes a subcommand. Tables are returned as text; writers return
    a status line. A bare output filename is written into ``outputs/``.

    The constructor's parameters become global flags, accepted with any
    command: ``--cache_dir``, ``--log-level`` and ``--log-file``.
    """

    def __init__(
        self,
        cache_dir: str | None = None,
        log_level: str = "WARNING",
        log_file: str | None = None,
    ) -> None:
        """
        Set up CLI logging and the client; tests replace ``_client`` with a stub.

        Args:
            cache_dir (str | None): Cache raw JSON responses in this folder.
            log_level (str): Console log threshold: ``DEBUG``, ``INFO``,
                ``WARNING`` (default, quiet) or ``ERROR``. Log lines go to
                stderr, so command output on stdout stays clean.
            log_file (str | None): Append a full DEBUG log with timestamps to
                this file. A bare filename is written into ``outputs/``.
        """
        _configure_logging(log_level, self._resolve_out(log_file) if log_file else None)
        self._client = EsiosClient(cache_dir=cache_dir)

    @staticmethod
    def _resolve_out(path: str) -> str:
        """
        Route a bare filename into the ``outputs/`` folder.

        Args:
            path (str): The user-supplied destination path.

        Returns:
            str: The resolved path to write to.
        """
        candidate = Path(path)
        if candidate.parent == Path():
            outputs = Path("outputs")
            outputs.mkdir(exist_ok=True)
            return str(outputs / candidate.name)
        return path

    @staticmethod
    def _catalog_text(frame: pd.DataFrame) -> str:
        """
        Render the id and name columns of a catalog listing.

        Args:
            frame (pd.DataFrame): The catalog rows.

        Returns:
            str: The listing rendered as text.
        """
        cols = [c for c in _CATALOG_COLUMNS if c in frame.columns]
        return frame[cols or list(frame.columns)].to_string(index=False)

    def indicators(self, text: str | None = None) -> str:
        """
        List the indicator catalog, optionally filtered by name.

        Args:
            text (str | None): Free-text filter on the indicator names.

        Returns:
            str: The id and name of each indicator, as text.
        """
        return self._catalog_text(self._client.indicators(text))

    def search(self, text: str) -> str:
        """
        Search the indicator catalog by name (e.g. ``restricciones``).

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
        geo_ids: int | list[int] | None = None,
        out: str | None = None,
        tidy: bool = False,
    ) -> str:
        """
        Fetch one indicator's time series and print it or write it to ``out``.

        Args:
            indicator_id (int): Numeric ESIOS indicator id, e.g. ``884``.
            start (str | None): Start date, ``YYYY-MM-DD`` or ISO datetime; a
                bare year, quarter or month (``2024``, ``2024-Q2``,
                ``2024-06``) means its first day.
            end (str | None): End date, inclusive; a bare year, quarter or
                month means its last day.
            time_trunc (str): ``hour``, ``day``, ``month`` or ``year``.
            geo_ids (int | list[int] | None): A geo id or a list of them, e.g.
                ``8741`` for peninsular Spain.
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
            geo_ids=geo_ids,
            tidy=tidy,
        )
        if not out:
            return frame.to_string(index=False)
        out = self._resolve_out(out)
        if out.lower().endswith(".parquet"):
            frame.to_parquet(out, index=False)
        elif out.lower().endswith(".json"):
            frame.to_json(out, orient="records", date_format="iso", indent=2)
        else:
            frame.to_csv(out, index=False)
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
        geo_ids: int | list[int] | None = None,
        tidy: bool = False,
    ) -> str:
        """
        Write one indicator's time series to a Parquet file.

        Args:
            path (str): Destination ``.parquet`` path; a bare name goes to
                ``outputs/``.
            indicator_id (int): Numeric ESIOS indicator id, e.g. ``884``.
            start (str | None): Start date, ``YYYY-MM-DD``, ISO datetime, year,
                quarter or month.
            end (str | None): End date, inclusive (a year, quarter or month
                covers the whole period).
            time_trunc (str): ``hour``, ``day``, ``month`` or ``year``.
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
        geo_ids: int | list[int] | None = None,
        tidy: bool = False,
    ) -> str:
        """
        Create or incrementally update a CSV of one indicator's values.

        Args:
            path (str): The CSV to create or update; a bare name goes to
                ``outputs/``.
            indicator_id (int): Numeric ESIOS indicator id, e.g. ``884``.
            start (str | None): Start date, ``YYYY-MM-DD``, ISO datetime, year,
                quarter or month.
            end (str | None): End date, inclusive (a year, quarter or month
                covers the whole period).
            time_trunc (str): ``hour``, ``day``, ``month`` or ``year``.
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
            geo_ids=geo_ids,
            tidy=tidy,
        )
        return f"Wrote {len(changed):,} new/revised rows -> {target}"

    def raw(self, path: str, params: dict[str, Any] | None = None) -> str:
        """
        GET an arbitrary ESIOS path and print the JSON response.

        Args:
            path (str): The API path, e.g. ``/indicators/884``.
            params (dict[str, Any] | None): Query parameters, as JSON on the
                command line: ``'{"time_trunc": "day"}'``.

        Returns:
            str: The response as indented JSON.
        """
        return json.dumps(self._client.raw(path, params), indent=2, ensure_ascii=False)


def main() -> None:
    """
    Run the Fire-generated command-line interface.

    Raises:
        SystemExit: With code 1 after printing a concise message for an expected
            error (missing or rejected token, HTTP or network failure, bad
            argument).
    """
    import fire

    try:
        fire.Fire(_Cli, name="pyesios")
    except (EsiosError, ValueError, OSError) as exc:
        # The traceback still goes to the log (shown with --log-level DEBUG and
        # always written to --log-file).
        _log.debug("Command failed", exc_info=True)
        print(f"Error: {exc}", file=sys.stderr)  # ruff: ignore[print] - CLI error output
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
