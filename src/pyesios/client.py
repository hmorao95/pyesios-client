"""
A thin, dependency-light client for the ESIOS API.

ESIOS (``https://api.esios.ree.es``) is the public information system of the
Spanish transmission system operator, Red Eléctrica de España. Its
``/indicators`` endpoint needs a free personal token, requested by email from
``consultasios@ree.es``. The token is read from the ``ESIOS_TOKEN`` environment
variable or passed to :class:`EsiosClient`; it is never written to disk.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, overload

import pandas as pd

from pyesios.exceptions import EsiosAuthError, EsiosError, EsiosHTTPError

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import date

DEFAULT_BASE_URL = "https://api.esios.ree.es"
_ACCEPT = "application/json; application/vnd.esios-api-v2+json"
_ISO_DATE_LENGTH = 10  # len("YYYY-MM-DD")
_HTTP_UNAUTHORIZED = 401
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_ALLOWED_SCHEMES = ("http", "https")


def _fmt(value: str | date, *, end_of_day: bool) -> str:
    """
    Coerce a date or datetime into the ISO string ESIOS expects.

    A bare ``YYYY-MM-DD`` gains a time of day, so an end date covers the whole
    day. Anything else (full ISO datetimes, odd strings) passes through as text.

    Args:
        value (str | date): A date, datetime or date-like string.
        end_of_day (bool): Pad a bare date with ``23:59:59`` instead of
            ``00:00:00``.

    Returns:
        str: The value as an ESIOS date string.
    """
    text = str(value)
    if "T" in text:
        return text
    if len(text) == _ISO_DATE_LENGTH:
        return text + ("T23:59:59" if end_of_day else "T00:00:00")
    return text


class EsiosClient:
    """
    Client for the ESIOS API.

    Every request goes through :meth:`raw`, which adds the token header,
    optionally caches the decoded JSON on disk, retries transient failures and
    throttles between calls.

    Args:
        token (str | None): The ESIOS API token. If omitted, the ``ESIOS_TOKEN``
            environment variable is used. A missing token is only an error when
            a request is actually made.
        base_url (str): API root, overridable for testing.
        cache_dir (str | os.PathLike[str] | None): If given, raw JSON responses
            are cached there for reproducibility.
        timeout (float): Socket timeout per request, in seconds.
        max_retries (int): Retries for HTTP 429/5xx answers and network errors.
        retry_backoff (float): Base of the exponential backoff between retries.
        throttle (float): Seconds to sleep after each successful request.

    Raises:
        ValueError: If ``base_url`` is not an ``http`` or ``https`` URL.
    """

    def __init__(
        self,
        token: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        cache_dir: str | os.PathLike[str] | None = None,
        timeout: float = 90,
        max_retries: int = 3,
        retry_backoff: float = 2.0,
        throttle: float = 0.4,
    ) -> None:
        """
        Store the settings; see the class docstring for the arguments.

        Raises:
            ValueError: If ``base_url`` is not an ``http`` or ``https`` URL.
        """
        self._token = token or os.environ.get("ESIOS_TOKEN")
        self.base_url = base_url.rstrip("/")
        # urllib also opens file:// and other schemes; only allow web URLs.
        if urllib.parse.urlsplit(self.base_url).scheme not in _ALLOWED_SCHEMES:
            msg = f"base_url must be an http(s) URL, got {base_url!r}"
            raise ValueError(msg)
        self.cache_dir = Path(cache_dir).expanduser() if cache_dir else None
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.throttle = throttle

    # -- low level ---------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        """
        Build the request headers, including the token.

        Returns:
            dict[str, str]: The headers ESIOS expects.

        Raises:
            EsiosAuthError: If no token was given or found in the environment.
        """
        if not self._token:
            msg = (
                "No ESIOS token. Pass token=... or set the ESIOS_TOKEN "
                "environment variable (request a free token from "
                "consultasios@ree.es)."
            )
            raise EsiosAuthError(msg)
        return {
            "x-api-key": self._token,
            "Accept": _ACCEPT,
            "Content-Type": "application/json",
        }

    def raw(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        cache_key: str | None = None,
    ) -> dict[str, Any]:
        """
        GET an arbitrary ESIOS path and return the decoded JSON ``dict``.

        Args:
            path (str): The API path, e.g. ``"/indicators/884"``.
            params (dict[str, Any] | None): Query parameters; list values are
                repeated (``doseq``).
            cache_key (str | None): File stem for the on-disk cache; only used
                when the client has a ``cache_dir``.

        Returns:
            dict[str, Any]: The decoded JSON response.
        """
        cache_file = None
        if self.cache_dir and cache_key:
            cache_file = self.cache_dir / f"{cache_key}.json"
            if cache_file.exists():
                cached: dict[str, Any] = json.loads(
                    cache_file.read_text(encoding="utf-8")
                )
                return cached
        url = f"{self.base_url}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        # The scheme is checked in __init__, so this only ever opens http(s).
        req = urllib.request.Request(url, headers=self._headers())  # ruff: ignore[suspicious-url-open-usage]
        data = self._urlopen(req)
        if cache_file is not None:
            cache_file.write_text(json.dumps(data), encoding="utf-8")
        return data

    def _urlopen(self, req: urllib.request.Request) -> dict[str, Any]:
        """
        Open a request, retrying transient failures with exponential backoff.

        Args:
            req (urllib.request.Request): The prepared request.

        Returns:
            dict[str, Any]: The decoded JSON response.

        Raises:
            EsiosAuthError: If ESIOS rejects the token (HTTP 401).
            EsiosHTTPError: On a non-retryable HTTP error, or a retryable one
                once the retries are used up.
            EsiosError: On a network error once the retries are used up.
        """
        last: Exception | None = None
        for attempt in range(self.max_retries + 1):
            # Retrying needs the try inside the loop; the overhead is irrelevant
            # next to a network round trip.
            try:
                # The scheme is checked in __init__, so this only opens http(s).
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # ruff: ignore[suspicious-url-open-usage]
                    payload: dict[str, Any] = json.load(resp)
            except urllib.error.HTTPError as exc:  # ruff: ignore[try-except-in-loop]
                if exc.code == _HTTP_UNAUTHORIZED:
                    msg = "ESIOS rejected the token (HTTP 401)."
                    raise EsiosAuthError(msg) from exc
                if exc.code in _RETRYABLE_STATUS and attempt < self.max_retries:
                    time.sleep(self.retry_backoff**attempt)
                    last = exc
                    continue
                msg = f"ESIOS returned HTTP {exc.code} for {req.full_url}"
                raise EsiosHTTPError(msg) from exc
            except urllib.error.URLError as exc:
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff**attempt)
                    last = exc
                    continue
                msg = f"ESIOS request failed: {exc}"
                raise EsiosError(msg) from exc
            else:
                if self.throttle:
                    time.sleep(self.throttle)
                return payload
        msg = f"ESIOS request failed after retries: {last}"
        raise EsiosError(msg)

    # -- catalog -----------------------------------------------------------
    @overload
    def indicators(
        self, text: str | None = None, *, as_dataframe: Literal[True] = True
    ) -> pd.DataFrame: ...
    @overload
    def indicators(
        self, text: str | None = None, *, as_dataframe: Literal[False]
    ) -> list[dict[str, Any]]: ...
    @overload
    def indicators(
        self, text: str | None = None, *, as_dataframe: bool
    ) -> pd.DataFrame | list[dict[str, Any]]: ...
    def indicators(
        self, text: str | None = None, *, as_dataframe: bool = True
    ) -> pd.DataFrame | list[dict[str, Any]]:
        """
        List indicators, optionally filtered by a free-text ``text`` search.

        Args:
            text (str | None): Free-text filter on the indicator names.
            as_dataframe (bool): Return a DataFrame (default) or the raw list.

        Returns:
            pd.DataFrame | list[dict[str, Any]]: One row per indicator.
        """
        params = {"text": text} if text else None
        rows: list[dict[str, Any]] = self.raw("/indicators", params).get(
            "indicators", []
        )
        if not as_dataframe:
            return rows
        return pd.DataFrame(rows)

    # A friendlier alias for a filtered catalog lookup.
    @overload
    def search(
        self, text: str, *, as_dataframe: Literal[True] = True
    ) -> pd.DataFrame: ...
    @overload
    def search(
        self, text: str, *, as_dataframe: Literal[False]
    ) -> list[dict[str, Any]]: ...
    @overload
    def search(
        self, text: str, *, as_dataframe: bool
    ) -> pd.DataFrame | list[dict[str, Any]]: ...
    def search(
        self, text: str, *, as_dataframe: bool = True
    ) -> pd.DataFrame | list[dict[str, Any]]:
        """
        Search the indicator catalog by name (e.g. ``"restricciones"``).

        Args:
            text (str): Free-text filter on the indicator names.
            as_dataframe (bool): Return a DataFrame (default) or the raw list.

        Returns:
            pd.DataFrame | list[dict[str, Any]]: One row per matching indicator.
        """
        return self.indicators(text=text, as_dataframe=as_dataframe)

    # -- time series -------------------------------------------------------
    @overload
    def indicator(
        self,
        indicator_id: int | str,
        *,
        start: str | date | None = None,
        end: str | date | None = None,
        time_trunc: str | None = "hour",
        geo_ids: int | str | Iterable[int | str] | None = None,
        as_dataframe: Literal[True] = True,
        **extra: Any,
    ) -> pd.DataFrame: ...
    @overload
    def indicator(
        self,
        indicator_id: int | str,
        *,
        start: str | date | None = None,
        end: str | date | None = None,
        time_trunc: str | None = "hour",
        geo_ids: int | str | Iterable[int | str] | None = None,
        as_dataframe: Literal[False],
        **extra: Any,
    ) -> dict[str, Any]: ...
    @overload
    def indicator(
        self,
        indicator_id: int | str,
        *,
        start: str | date | None = None,
        end: str | date | None = None,
        time_trunc: str | None = "hour",
        geo_ids: int | str | Iterable[int | str] | None = None,
        as_dataframe: bool,
        **extra: Any,
    ) -> pd.DataFrame | dict[str, Any]: ...
    def indicator(
        self,
        indicator_id: int | str,
        *,
        start: str | date | None = None,
        end: str | date | None = None,
        time_trunc: str | None = "hour",
        geo_ids: int | str | Iterable[int | str] | None = None,
        as_dataframe: bool = True,
        **extra: Any,
    ) -> pd.DataFrame | dict[str, Any]:
        """
        Fetch one indicator's time series.

        Args:
            indicator_id (int | str): Numeric ESIOS indicator id (e.g. ``884``
                for the day-ahead technical-restriction cost, ``9``/``44`` for
                combined-cycle PBF/PVP).
            start (str | date | None): Start date as ``"YYYY-MM-DD"`` (or a full
                ISO datetime).
            end (str | date | None): End date, inclusive; a bare date covers
                the whole day.
            time_trunc (str | None): One of ``"hour"``, ``"day"``, ``"month"``,
                ``"year"``.
            geo_ids (int | str | Iterable[int | str] | None): An id or iterable
                of ESIOS geo ids (e.g. ``8741`` for peninsular Spain). Omit for
                the national series.
            as_dataframe (bool): Return a tidy :class:`pandas.DataFrame`
                (default) or the raw ``indicator`` dict.
            **extra (Any): Further query parameters passed through to ESIOS.

        Returns:
            pd.DataFrame | dict[str, Any]: The values (``datetime`` parsed to
            UTC, ``indicator_id`` and ``name`` in ``attrs``), or the raw dict.
        """
        params: dict[str, Any] = {}
        if start is not None:
            params["start_date"] = _fmt(start, end_of_day=False)
        if end is not None:
            params["end_date"] = _fmt(end, end_of_day=True)
        if time_trunc:
            params["time_trunc"] = time_trunc
        if geo_ids is not None:
            params["geo_ids[]"] = (
                list(geo_ids) if isinstance(geo_ids, (list, tuple, set)) else geo_ids
            )
        params.update(extra)

        cache_key = None
        if self.cache_dir:
            cache_key = (
                f"ind_{indicator_id}_{params.get('start_date', '')[:10]}"
                f"_{params.get('end_date', '')[:10]}_{time_trunc}"
            )
        ind: dict[str, Any] = self.raw(
            f"/indicators/{indicator_id}", params, cache_key=cache_key
        ).get("indicator", {})
        if not as_dataframe:
            return ind

        frame = pd.DataFrame(ind.get("values", []))
        if not frame.empty and "datetime" in frame:
            frame["datetime"] = pd.to_datetime(
                frame["datetime"], utc=True, errors="coerce"
            )
        frame.attrs["indicator_id"] = indicator_id
        frame.attrs["name"] = ind.get("name")
        return frame
