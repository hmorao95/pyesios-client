"""
A thin, dependency-light client for the ESIOS API.

ESIOS (``https://api.esios.ree.es``) is the public information system of the
Spanish transmission system operator, Red Eléctrica de España. Its
``/indicators`` endpoint needs a free personal token, requested by email from
``consultasios@ree.es``. The token is read from the ``ESIOS_TOKEN`` environment
variable or passed to :class:`EsiosClient`; it is never written to disk.
"""

from __future__ import annotations

import calendar
import contextlib
import dataclasses
import json
import math
import os
import re
import time
import urllib.parse
from typing import TYPE_CHECKING, Any, Literal, overload, override

import pandas as pd
import requests
from wrapkit.client import BaseClient
from wrapkit.http import RateLimit, RetryPolicy
from wrapkit.log import package_logger

from pyesios._frames import as_polars as as_polars_frame
from pyesios._frames import (
    finish_tidy,
    new_rows,
    period_start,
    update_csv_file,
    write_parquet,
)
from pyesios.exceptions import EsiosAuthError, EsiosError, EsiosHTTPError

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable
    from datetime import date
    from pathlib import Path

    import polars as pl
    from wrapkit.http import GiveUpEvent, RetryEvent

#: Dimension columns of the tidy shape (see :meth:`EsiosClient.indicator`).
TIDY_DIMENSIONS = ("indicator_id", "geo_id", "geo_name")

DEFAULT_BASE_URL = "https://api.esios.ree.es"
_ACCEPT = "application/json; application/vnd.esios-api-v2+json"
_ISO_DATE_LENGTH = 10  # len("YYYY-MM-DD")
_HTTP_UNAUTHORIZED = 401
_HTTP_BAD_REQUEST = 400
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

#: The request limit this client enforces. ESIOS publishes no limit (its API
#: documentation names none and the host serves no robots.txt), so this is the
#: client's own choice: one request per second, shared by every client in the
#: process (see :class:`wrapkit.http.Throttle`).
RATE_LIMIT = RateLimit(
    requests_per_second=1.0,
    source=(
        "no published limit; client default (https://api.esios.ree.es/, "
        "read 2026-12-05)"
    ),
)
# The network errors worth retrying (where ``urllib``'s ``URLError`` and socket
# errors were caught before). A connect timeout, and a failed certificate check,
# is a ``ConnectionError`` too; a read timeout only a ``Timeout``.
_NETWORK_ERRORS = (
    requests.ConnectionError,
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
)


@dataclasses.dataclass(frozen=True)
class _PowerBackoff(RetryPolicy):
    """
    The client's retry rules: a backoff of ``base ** k`` seconds, no jitter.

    Retry number ``k + 1`` waits ``base ** k`` seconds (1, 2, 4, ... with the
    default ``retry_backoff=2.0``), with no cap and no jitter. A numeric
    ``Retry-After`` on a 429 or 503 replaces that wait and is waited out in
    full; one longer than ``max_retry_after`` (120 s) ends the retries.
    ``RetryPolicy.growth`` cannot express this for a ``base`` below 1, which
    the constructor accepts, so :meth:`wait` computes the power itself.

    Attributes:
        base (float): The ``retry_backoff`` the client was given.
    """

    base: float = 2.0

    @override
    def wait(
        self, attempt: int, status: int | None = None, retry_after: str | None = None
    ) -> float:
        """
        Return how long to wait after failed attempt ``attempt``.

        Args:
            attempt (int): The attempt that just failed, starting at 1.
            status (int | None): Its HTTP status, or ``None`` for a network
                error.
            retry_after (str | None): Its ``Retry-After`` header, if any.

        Returns:
            float: The server's numeric ``Retry-After`` if it sent one, else
            ``base ** (attempt - 1)``.
        """
        seconds = self.retry_after(status, retry_after)
        return self.base ** (attempt - 1) if seconds is None else seconds


# HTTP 429 and 5xx answers and the network errors above are retried. A numeric
# ``Retry-After`` on a 429 or 503 is honoured in full up to ``max_retry_after``
# (120 s); a longer one is not retried.
_RETRY_POLICY = _PowerBackoff(
    max_retries=3,
    statuses=_RETRYABLE_STATUS,
    jitter=False,
    max_wait=math.inf,
    transport_errors=_NETWORK_ERRORS,
    retry_certificate_errors=True,
)
_ALLOWED_SCHEMES = ("http", "https")

# Carried by every session the client creates, and sent in place of requests'
# default on a caller's ``session=``; a User-Agent of the caller's own is kept.
_USER_AGENT = "esios-api (+https://github.com/hmorao95/esios-api)"

# Start/end text at year, quarter or month precision; see ``_fmt``.
_YEAR = re.compile(r"(\d{4})")
_QUARTER = re.compile(r"(\d{4})-?[Qq]([1-4])")
_MONTH = re.compile(r"(\d{4})-(0[1-9]|1[0-2])")

# The package logger. As a library it only emits records; its NullHandler keeps
# them silent until an application (or the CLI, see ``cli._configure_logging``)
# attaches a handler, e.g. ``logging.getLogger("pyesios").setLevel("DEBUG")``.
# The token travels only in the ``x-api-key`` header, never in a URL; BaseClient
# registers each client's token with its ``wrapkit.log.RedactFilter`` (tokens
# shorter than eight characters are ignored, real ESIOS tokens have 64), which
# masks it on this logger and on the HTTP loggers as a safety net.
_log = package_logger("pyesios")


def _period_bounds(text: str) -> tuple[str, str] | None:
    """
    Return the first and last day of a year, quarter or month.

    Args:
        text (str): ``YYYY``, ``YYYY-Qn`` (or ``YYYYQn``) or ``YYYY-MM``.

    Returns:
        tuple[str, str] | None: The first and last ``YYYY-MM-DD`` of the
        period, or ``None`` if ``text`` is none of those forms.
    """
    if match := _YEAR.fullmatch(text):
        first_month, last_month = 1, 12
    elif match := _QUARTER.fullmatch(text):
        last_month = 3 * int(match[2])
        first_month = last_month - 2
    elif match := _MONTH.fullmatch(text):
        first_month = last_month = int(match[2])
    else:
        return None
    year = int(match[1])
    last_day = calendar.monthrange(year, last_month)[1]
    return (
        f"{year:04d}-{first_month:02d}-01",
        f"{year:04d}-{last_month:02d}-{last_day:02d}",
    )


def _fmt(value: str | date, *, end_of_day: bool) -> str:
    """
    Coerce a date or datetime into the ISO string ESIOS expects.

    Both bounds are inclusive. A bare ``YYYY-MM-DD`` gains a time of day, so an
    end date covers the whole day. A year (``2005``), quarter (``2005-Q2`` or
    ``2005Q2``) or month (``2005-06``) covers the whole period: as a start it
    is the period's first instant, as an end its last (``2005-06`` ends at
    ``2005-06-30T23:59:59``). Anything else (full ISO datetimes, odd strings)
    passes through as text.

    Args:
        value (str | date): A date, datetime or date-like string.
        end_of_day (bool): Use the last instant of the day or period (an end
            bound) instead of the first (a start bound).

    Returns:
        str: The value as an ESIOS date string.
    """
    text = str(value)
    if "T" in text:
        return text
    if bounds := _period_bounds(text):
        text = bounds[1] if end_of_day else bounds[0]
    if len(text) == _ISO_DATE_LENGTH:
        return text + ("T23:59:59" if end_of_day else "T00:00:00")
    return text


def _clean_token(token: str | None) -> str | None:
    """
    Strip a token's surrounding whitespace and refuse control characters.

    A token read from a ``.env`` file saved with Windows line endings ends in a
    carriage return; sent as is, ``requests`` rejects the header with an error
    that quotes its value, token included. Surrounding whitespace is dropped, and a
    control character left inside is an error that does not show the token.

    Args:
        token (str | None): The token as given or read from the environment.

    Returns:
        str | None: The stripped token, or ``None`` if it is missing or blank.

    Raises:
        ValueError: If the stripped token still holds a control character.
    """
    if token is None:
        return None
    token = token.strip()
    if not token.isprintable():
        msg = "The ESIOS token contains a control character (such as a line break); check ESIOS_TOKEN."
        raise ValueError(msg)
    return token or None


def _request_error(exc: BaseException, token: str | None) -> EsiosError:
    """
    Return the EsiosError for a ``requests`` error, without the token.

    An ``InvalidHeader`` quotes the header value, which can be the token, so
    for it (and for any error whose text holds the token) the message names
    only the exception type. Any other error keeps its text.

    Args:
        exc (BaseException): The error ``requests`` raised.
        token (str | None): The client's token.

    Returns:
        EsiosError: The error to raise.
    """
    detail = str(exc)
    if isinstance(exc, requests.exceptions.InvalidHeader) or (
        token and token in detail
    ):
        msg = f"ESIOS request failed ({type(exc).__name__}); check the token and the session settings."
        return EsiosError(msg)
    msg = f"ESIOS request failed: {detail}"
    return EsiosError(msg)


class EsiosClient(BaseClient):
    """
    Client for the ESIOS API.

    Every request goes through :meth:`raw`, which adds the token header. The
    session, User-Agent, timeout, retries, token masking and the throttle that
    spaces requests to stay within :data:`RATE_LIMIT` come from
    :class:`wrapkit.client.BaseClient`. Nothing is cached: every call asks the
    API.

    Args:
        token (str | None): The ESIOS API token. If omitted, the ``ESIOS_TOKEN``
            environment variable is used. A missing token is only an error when
            a request is actually made.
        base_url (str): API root, overridable for testing.
        timeout (float): Socket timeout per request, in seconds.
        max_retries (int): Retries for HTTP 429/5xx answers and network errors.
        retry_backoff (float): Base of the exponential backoff between retries.
            A numeric ``Retry-After`` on a 429 or 503 replaces it and is waited
            out in full; one longer than 120 s ends the retries.
        throttle (float | None): Minimum seconds between the starts of two
            requests, retries included. ``None`` or ``0`` means the limit's own
            spacing (1 s, see :data:`RATE_LIMIT`); a larger value slows down,
            a smaller one raises ``wrapkit.http.RateLimitError``. The spacing
            is shared by every client of the same host in the process.
        session (requests.Session | None): Optional pre-configured HTTP session
            (proxies, adapters, custom headers). It is used exactly as passed,
            its headers untouched; when omitted a new session is created with
            the package User-Agent.

    Raises:
        ValueError: If ``base_url`` is not an ``http`` or ``https`` URL, or the
            token holds a control character inside it.
        RateLimitError: If ``throttle`` asks for more than one request per
            second (a ``ValueError`` subclass from ``wrapkit.http``).
    """

    distribution = "esios-api"
    project_url = "https://github.com/hmorao95/esios-api"
    default_base_url = DEFAULT_BASE_URL
    default_timeout = 90.0
    rate_limit = RATE_LIMIT
    retry_policy = _RETRY_POLICY
    logger = _log
    error_class = EsiosError
    key_env = "ESIOS_TOKEN"
    key_header = "x-api-key"
    # The answers are JSON, decoded from bytes; their encoding is left alone.
    response_encoding = None
    # A caller's session keeps its own User-Agent.
    force_user_agent = False

    def __init__(
        self,
        token: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 90,
        max_retries: int = 3,
        retry_backoff: float = 2.0,
        throttle: float | None = None,
        session: requests.Session | None = None,
    ) -> None:
        """
        Store the settings; see the class docstring for the arguments.

        Raises:
            ValueError: If ``base_url`` is not an ``http`` or ``https`` URL, or
                the token holds a control character inside it.
        """
        # The token is checked first, as before: a control character in it is
        # a ValueError whatever the other arguments.
        clean = _clean_token(token or os.environ.get("ESIOS_TOKEN"))
        root = base_url.rstrip("/")
        # Only web URLs: fail early with a clear message for anything else.
        if urllib.parse.urlsplit(root).scheme not in _ALLOWED_SCHEMES:
            msg = f"base_url must be an http(s) URL, got {base_url!r}"
            raise ValueError(msg)
        # Read by _retry_policy, for every request.
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.throttle = throttle
        # Seconds the last attempt's send took, for the DEBUG answer line.
        self._elapsed = 0.0
        super().__init__(
            # "" rather than None: the environment has been read already.
            api_key=clean or "",
            base_url=root,
            timeout=timeout,
            session=session,
            requests_per_second=1.0 / throttle if throttle else None,
        )
        if session is None:
            # The session the client creates carries the User-Agent itself,
            # as before (BaseClient would otherwise add it to each request).
            self.session.headers["User-Agent"] = self.user_agent

    # -- settings ----------------------------------------------------------
    @override
    def _user_agent(self) -> str:
        """
        Return the package's User-Agent, ``esios-api (+<project URL>)``.

        Returns:
            str: The User-Agent sent unless a caller's session has its own.
        """
        return _USER_AGENT

    @override
    def _throttle_key(self) -> str:
        """
        Return the key the throttle shares its request history under.

        Returns:
            str: The base URL's network location (host and any port): one
            budget per host, shared with every other client in the process.
        """
        return urllib.parse.urlsplit(self.base_url).netloc

    @override
    def _retry_policy(self) -> RetryPolicy:
        """
        Return the retry rules for the current ``max_retries`` and ``retry_backoff``.

        Returns:
            RetryPolicy: HTTP 429, 500, 502, 503 and 504 and network errors
            are retried up to ``max_retries`` times, retry number ``k + 1``
            waiting ``retry_backoff ** k`` seconds, or a 429's or 503's
            numeric ``Retry-After`` in full (see :class:`_PowerBackoff`).
        """
        return dataclasses.replace(
            _RETRY_POLICY, max_retries=self.max_retries, base=self.retry_backoff
        )

    @override
    def _repr_fields(self) -> dict[str, object]:
        """
        Return what ``repr`` shows: the base URL, whether a token is set, the timeout.

        Returns:
            dict[str, object]: ``base_url``, then ``api_key`` (``set`` or
            ``unset``, never the token) and ``timeout``.
        """
        return {"base_url": self.base_url, **super()._repr_fields()}

    # -- low level ---------------------------------------------------------
    def _headers_for_request(self) -> dict[str, str]:
        """
        Build the request headers other than the token (BaseClient adds it).

        Returns:
            dict[str, str]: The headers ESIOS expects.

        Raises:
            EsiosAuthError: If no token was given or found in the environment.
        """
        if not self._api_key:
            msg = (
                "No ESIOS token. Pass token=... or set the ESIOS_TOKEN "
                "environment variable (request a free token from "
                "consultasios@ree.es)."
            )
            raise EsiosAuthError(msg)
        return {"Accept": _ACCEPT, "Content-Type": "application/json"}

    def raw(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """
        GET an arbitrary ESIOS path and return the decoded JSON ``dict``.

        Every attempt, retries included, first waits its turn on the client's
        throttle. HTTP 429 and 5xx answers and network errors are retried
        (see :meth:`_retry_policy`); each retry is logged at WARNING.

        Args:
            path (str): The API path, e.g. ``"/indicators/884"``.
            params (dict[str, Any] | None): Query parameters; list values are
                repeated (``doseq``).

        Returns:
            dict[str, Any]: The decoded JSON response.

        Raises:
            EsiosAuthError: If there is no token, or ESIOS rejects it (HTTP
                401).
            EsiosHTTPError: On a non-retryable HTTP error, or a retryable one
                once the retries are used up.
            EsiosError: On a network error once the retries are used up, or on
                any other failure to send the request.
        """  # ruff: ignore[docstring-extraneous-exception] - the HTTP errors are raised by _check, inside _send
        url = f"{self.base_url}{path}"
        # Encode the query here (not via requests' ``params=``) so the URL that
        # is sent, logged and named in errors is exactly ``urlencode(doseq)``.
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        headers = self._headers_for_request()
        try:
            resp = self._send(
                "GET", url, headers=headers, retry_policy=self._retry_policy()
            )
        except EsiosError as exc:
            if not isinstance(exc.__context__, requests.RequestException):
                raise
            failure = exc
        else:
            payload: dict[str, Any] = json.loads(resp.content)
            return payload
        # A transport error is raised by wrapkit inside its ``except`` block,
        # so the error ``requests`` raised (whose text may quote the token)
        # stays attached as ``__context__``, though hidden from tracebacks.
        # Re-raised here, outside any ``except`` block, without that link.
        failure.__context__ = None
        raise failure

    @override
    def _announce(
        self,
        method: str,
        label: str,
        pairs: list[tuple[str, Any]],
        body: object = None,
    ) -> None:
        """
        Log a request at DEBUG: the method and the full URL.

        Args:
            method (str): The HTTP method.
            label (str): The request URL, query string included (it carries
                no token: that travels in a header).
            pairs (list[tuple[str, Any]]): Unused: the query is in the URL.
            body (object): The request body (none: every request is a GET).
        """
        del pairs, body
        self.logger.debug("%s %s", method, label)

    @override
    def _attempt_guard(self) -> contextlib.AbstractContextManager[object]:
        """
        Time each attempt's send, for the DEBUG answer line of :meth:`_on_answer`.

        Returns:
            contextlib.AbstractContextManager[object]: A context that stores
            the seconds it was held in ``_elapsed``.
        """
        return self._timed()

    @contextlib.contextmanager
    def _timed(self) -> Generator[None]:
        """
        Store the seconds the ``with`` block took in ``_elapsed``.

        Yields:
            None: Control to the block.
        """
        started = time.monotonic()
        try:
            yield
        finally:
            self._elapsed = time.monotonic() - started

    @override
    def _on_answer(self, resp: requests.Response, attempt: int) -> None:
        """
        Log every answer at DEBUG: ``HTTP <status> in <seconds>s``.

        Args:
            resp (requests.Response): The answer.
            attempt (int): The attempt that got it (not logged).
        """
        del attempt
        self.logger.debug("HTTP %s in %.2fs", resp.status_code, self._elapsed)

    @override
    def _on_retry(self, event: RetryEvent) -> None:
        """
        Log a retry at WARNING: ``<reason>; retrying in <s>s (attempt <n> of <total>)``.

        Args:
            event (RetryEvent): The retry; the reason is ``HTTP <status>`` or
                ``Network error: <error>``.
        """
        reason = (
            f"HTTP {event.status}"
            if event.error is None
            else self._mask(f"Network error: {event.error}")
        )
        self.logger.warning(
            "%s; retrying in %.1fs (attempt %d of %d)",
            reason,
            event.wait,
            event.attempt,
            event.attempts,
        )

    @override
    def _on_give_up(self, event: GiveUpEvent) -> None:
        """
        Log nothing for a ``Retry-After`` too long to wait out.

        The answer then goes to :meth:`_check`, whose error message says so.

        Args:
            event (GiveUpEvent): The header and the seconds read from it.
        """
        del event

    @override
    def _no_attempts(self, label: str) -> Exception:
        """
        Return the error for a negative ``max_retries``: no request is sent.

        Args:
            label (str): The request's name (unused).

        Returns:
            Exception: An :class:`EsiosError`.
        """
        del label
        msg = "ESIOS request failed after retries: None"
        return EsiosError(msg)

    @override
    def _transport_error(self, exc: BaseException, label: str) -> BaseException:
        """
        Return the error for a request that could not be sent.

        Args:
            exc (BaseException): The error ``requests`` raised: a network
                error once the retries are used up, or any other at once.
            label (str): The request's name (unused).

        Returns:
            BaseException: An :class:`EsiosError` (see :func:`_request_error`).
        """
        del label
        return _request_error(exc, self._api_key)

    @override
    def _check(self, resp: requests.Response, label: str) -> None:
        """
        Raise the package's error for an HTTP error answer.

        Args:
            resp (requests.Response): The final answer.
            label (str): The request URL.

        Raises:
            EsiosAuthError: If ESIOS rejects the token (HTTP 401).
            EsiosHTTPError: On any other HTTP error; the message names the
                status and the URL, and says so when a ``Retry-After`` over
                120 s was not waited out.
        """
        status = resp.status_code
        if status < _HTTP_BAD_REQUEST:
            return
        if status == _HTTP_UNAUTHORIZED:
            msg = "ESIOS rejected the token (HTTP 401)."
            raise EsiosAuthError(msg)
        msg = f"ESIOS returned HTTP {status} for {label}"
        header = resp.headers.get("Retry-After")
        if _RETRY_POLICY.gives_up(status, header):
            msg += f" and asks to retry after {header} s; not retrying"
        raise EsiosHTTPError(msg)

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
        _log.info("Fetched %d indicators from the catalog", len(rows))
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
        tidy: bool = False,
        as_polars: Literal[False] = False,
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
        tidy: Literal[False] = False,
        as_polars: Literal[False] = False,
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
        as_dataframe: Literal[True] = True,
        tidy: bool = False,
        as_polars: Literal[True],
        **extra: Any,
    ) -> pl.DataFrame: ...
    @overload
    def indicator(
        self,
        indicator_id: int | str,
        *,
        start: str | date | None = None,
        end: str | date | None = None,
        time_trunc: str | None = "hour",
        geo_ids: int | str | Iterable[int | str] | None = None,
        as_dataframe: bool = True,
        tidy: bool = False,
        as_polars: bool = False,
        **extra: Any,
    ) -> pd.DataFrame | dict[str, Any] | pl.DataFrame: ...
    def indicator(
        self,
        indicator_id: int | str,
        *,
        start: str | date | None = None,
        end: str | date | None = None,
        time_trunc: str | None = "hour",
        geo_ids: int | str | Iterable[int | str] | None = None,
        as_dataframe: bool = True,
        tidy: bool = False,
        as_polars: bool = False,
        **extra: Any,
    ) -> pd.DataFrame | dict[str, Any] | pl.DataFrame:
        """
        Fetch one indicator's time series.

        With ``tidy=True`` the result is a long DataFrame with exactly the
        columns ``date``, ``indicator_id``, ``geo_id``, ``geo_name``,
        ``value`` and ``unit`` (the indicator's ``magnitud``, e.g. ``€/MWh``),
        the shape shared by the other API wrappers. ESIOS timestamps carry a
        UTC offset: for sub-daily data (``hour``, ...) ``date`` is the period
        start converted to **UTC, then tz-naive**; for ``day``, ``month`` and
        ``year`` it is the local (Spanish) calendar period start, so a month
        is dated on its 1st rather than at 23:00 UTC the day before. With
        ``time_trunc=None`` (the indicator's own granularity) timestamps that
        are all local midnights are read as calendar periods, others as
        sub-daily.

        Args:
            indicator_id (int | str): Numeric ESIOS indicator id (e.g. ``884``
                for the day-ahead technical-restriction cost, ``9``/``44`` for
                combined-cycle PBF/PVP).
            start (str | date | None): Start as ``"YYYY-MM-DD"``, a full ISO
                datetime, or a year, quarter or month (``"2005"``,
                ``"2005-Q2"``, ``"2005-06"``), which starts on its first day.
            end (str | date | None): End, inclusive: a bare date covers the
                whole day, and a year, quarter or month the whole period
                (``"2005-06"`` runs through 2005-06-30).
            time_trunc (str | None): One of ``"hour"``, ``"day"``, ``"month"``,
                ``"year"``, or ``None`` for the indicator's own granularity.
            geo_ids (int | str | Iterable[int | str] | None): An id or iterable
                of ESIOS geo ids (e.g. ``8741`` for peninsular Spain). Omit for
                the national series.
            as_dataframe (bool): Return a :class:`pandas.DataFrame` (default)
                or the raw ``indicator`` dict.
            tidy (bool): Return the tidy long DataFrame described above.
            as_polars (bool): Return a polars DataFrame (needs the ``polars``
                extra); works with ``tidy`` too.
            **extra (Any): Further query parameters passed through to ESIOS.

        Returns:
            pd.DataFrame | dict[str, Any] | pl.DataFrame: The values
            (``datetime`` parsed to UTC, ``indicator_id`` and ``name`` in
            ``attrs``), the tidy frame, a polars frame, or the raw dict.

        Raises:
            ValueError: If ``tidy`` or ``as_polars`` is combined with
                ``as_dataframe=False``.
        """
        if (tidy or as_polars) and not as_dataframe:
            msg = "tidy and as_polars need as_dataframe=True"
            raise ValueError(msg)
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

        path = f"/indicators/{indicator_id}"
        ind: dict[str, Any] = self.raw(path, params).get("indicator", {})
        _log.info(
            "Fetched %d values for indicator %s",
            len(ind.get("values", [])),
            indicator_id,
        )
        if not as_dataframe:
            return ind
        if tidy:
            tidy_frame = _to_tidy(ind, indicator_id, time_trunc)
            return as_polars_frame(tidy_frame) if as_polars else tidy_frame

        frame = pd.DataFrame(ind.get("values", []))
        if not frame.empty and "datetime" in frame:
            frame["datetime"] = pd.to_datetime(
                frame["datetime"], utc=True, errors="coerce"
            )
        frame.attrs["indicator_id"] = indicator_id
        frame.attrs["name"] = ind.get("name")
        return as_polars_frame(frame) if as_polars else frame

    # -- files and incremental updates -------------------------------------
    def _frame(self, indicator_id: int | str, **kwargs: Any) -> pd.DataFrame:
        """
        Fetch an indicator as a pandas DataFrame (default or tidy shape).

        Args:
            indicator_id (int | str): Numeric ESIOS indicator id.
            **kwargs (Any): Forwarded to :meth:`indicator` (``start``, ``end``,
                ``time_trunc``, ``geo_ids``, ``tidy``, extra query parameters).

        Returns:
            pd.DataFrame: The fetched rows.

        Raises:
            TypeError: If the keyword arguments ask for a non-pandas result.
        """
        frame = self.indicator(indicator_id, **kwargs)
        if not isinstance(frame, pd.DataFrame):
            msg = "as_dataframe=False and as_polars=True are not supported here"
            raise TypeError(msg)
        return frame

    def to_parquet(
        self, path: str | Path, indicator_id: int | str, **kwargs: Any
    ) -> Path:
        """
        Fetch an indicator and write it to a Parquet file in one step.

        Args:
            path (str | Path): Destination ``.parquet`` path.
            indicator_id (int | str): Numeric ESIOS indicator id.
            **kwargs (Any): Forwarded to :meth:`indicator` (``start``, ``end``,
                ``time_trunc``, ``geo_ids``, ``tidy``, ...).

        Returns:
            Path: The path that was written.
        """
        return write_parquet(self._frame(indicator_id, **kwargs), path)

    def new_observations(
        self,
        existing: pd.DataFrame | str | Path,
        indicator_id: int | str,
        *,
        include_revisions: bool = True,
        **kwargs: Any,
    ) -> pd.DataFrame:
        """
        Fetch only the values missing from an already-extracted set.

        ``existing`` is a DataFrame or a CSV path in the same shape as the fetch
        (default or ``tidy=True``). Rows are matched on every column except
        ``value`` and ``unit`` (timestamps compared in UTC, other keys as
        text); with ``include_revisions`` rows whose value changed are returned
        too. This is the file-free building block of :meth:`update_csv`.

        Args:
            existing (pd.DataFrame | str | Path): The prior extract or a CSV
                path; a missing file counts as empty.
            indicator_id (int | str): Numeric ESIOS indicator id.
            include_revisions (bool): Also return values that have changed.
            **kwargs (Any): Forwarded to :meth:`indicator`.

        Returns:
            pd.DataFrame: The new (and revised) rows; empty when up to date.
        """
        fresh = self._frame(indicator_id, **kwargs)
        return new_rows(existing, fresh, include_revisions=include_revisions)

    def update_csv(
        self, path: str | Path, indicator_id: int | str, **kwargs: Any
    ) -> pd.DataFrame:
        """
        Incrementally update a CSV of indicator values.

        The first run writes the full extract. Later runs read the file, fetch
        again, upsert on the row key (every column but ``value``/``unit``),
        overwrite revised values, append new rows and keep stored rows outside
        the fetched range. If nothing changed the file is left untouched.

        Args:
            path (str | Path): The CSV to create or update in place.
            indicator_id (int | str): Numeric ESIOS indicator id.
            **kwargs (Any): Forwarded to :meth:`indicator` (``start``, ``end``,
                ``time_trunc``, ``geo_ids``, ``tidy``, ...).

        Returns:
            pd.DataFrame: The new and revised rows (all rows on the first run);
            empty when the file was already up to date.
        """
        return update_csv_file(path, self._frame(indicator_id, **kwargs))


def _unit(ind: dict[str, Any]) -> str | None:
    """
    Return an indicator's unit (the name of its first ``magnitud``).

    Args:
        ind (dict[str, Any]): The raw ``indicator`` object.

    Returns:
        str | None: The unit, e.g. ``"€/MWh"``, or ``None`` if not given.
    """
    magnitudes = ind.get("magnitud") or []
    if magnitudes and isinstance(magnitudes[0], dict):
        name = magnitudes[0].get("name")
        return str(name) if name else None
    return None


def _to_tidy(
    ind: dict[str, Any], indicator_id: int | str, time_trunc: str | None
) -> pd.DataFrame:
    """
    Reshape a raw indicator into the tidy long format.

    Args:
        ind (dict[str, Any]): The raw ``indicator`` object.
        indicator_id (int | str): The requested indicator id.
        time_trunc (str | None): The requested granularity (sets how ``date``
            is derived, see :func:`pyesios._frames.period_start`).

    Returns:
        pd.DataFrame: ``date``, ``indicator_id``, ``geo_id``, ``geo_name``,
        ``value`` and ``unit``.
    """
    values = pd.DataFrame(ind.get("values", []))

    def column(name: str) -> pd.Series:
        """Return a value column, or an all-missing one if absent."""
        if name in values.columns:
            return values[name]
        return pd.Series([None] * len(values), index=values.index, dtype=object)

    frame = pd.DataFrame(
        {
            "date": period_start(column("datetime"), time_trunc),
            "indicator_id": str(indicator_id),
            "geo_id": column("geo_id"),
            "geo_name": column("geo_name"),
            "value": column("value"),
            "unit": _unit(ind),
        },
        index=values.index,
    )
    return finish_tidy(frame, TIDY_DIMENSIONS)
