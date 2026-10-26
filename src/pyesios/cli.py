"""
Command-line interface for :mod:`pyesios`, built with python-fire.

The ``pyesios`` console script and ``python -m pyesios`` both run :func:`main`,
which exposes the :class:`~pyesios.client.EsiosClient` catalog and time-series
methods as subcommands. The token is read from ``ESIOS_TOKEN``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pyesios.client import EsiosClient
from pyesios.exceptions import EsiosError

if TYPE_CHECKING:
    import pandas as pd

_CATALOG_COLUMNS = ["id", "name"]


class _Cli:
    """
    Command-line facade over :class:`EsiosClient`, exposed through python-fire.

    Each method becomes a subcommand. Tables are returned as text; writers return
    a status line. A bare output filename is written into ``outputs/``.
    """

    def __init__(self, cache_dir: str | None = None) -> None:
        """
        Create the client; tests replace ``_client`` with a stubbed one.

        Args:
            cache_dir (str | None): Cache raw JSON responses in this folder.
        """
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
    ) -> str:
        """
        Fetch one indicator's time series and print it or write it to ``out``.

        Args:
            indicator_id (int): Numeric ESIOS indicator id, e.g. ``884``.
            start (str | None): Start date, ``YYYY-MM-DD`` or ISO datetime.
            end (str | None): End date, inclusive.
            time_trunc (str): ``hour``, ``day``, ``month`` or ``year``.
            geo_ids (int | list[int] | None): A geo id or a list of them, e.g.
                ``8741`` for peninsular Spain.
            out (str | None): Write here instead of printing; a ``.json`` suffix
                writes JSON records, anything else CSV.

        Returns:
            str: The rendered table, or a status line when ``out`` is used.
        """
        frame = self._client.indicator(
            indicator_id,
            start=start,
            end=end,
            time_trunc=time_trunc,
            geo_ids=geo_ids,
        )
        if not out:
            return frame.to_string(index=False)
        out = self._resolve_out(out)
        if out.lower().endswith(".json"):
            frame.to_json(out, orient="records", date_format="iso", indent=2)
        else:
            frame.to_csv(out, index=False)
        return f"Wrote {len(frame):,} rows -> {out}"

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
        print(f"Error: {exc}", file=sys.stderr)  # ruff: ignore[print] - CLI error output
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
