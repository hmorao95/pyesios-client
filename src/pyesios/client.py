"""
This module provides a thin, dependency-light client for the ESIOS API.

ESIOS (``https://api.esios.ree.es``) is the public information system of the
Spanish transmission system operator, Red Eléctrica de España. Its
``/indicators`` endpoint needs a free personal token, requested through the
form at ``https://www.esios.ree.es/es/token``. The token is read from the ``ESIOS_TOKEN`` environment
variable or passed to :class:`EsiosClient`; it is never written to disk. The
daily files of the ``/archives`` endpoint (I90DIA and the other operator
archives) download without a token.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import calendar  # For the last day of a month
import dataclasses  # For copying the retry policy with new settings
import json  # For decoding the JSON answers
import math  # For the uncapped retry wait
import numbers  # For telling an integer id of any type
import os  # For the ESIOS_TOKEN variable and the path separator
import re  # For the year, quarter and month patterns
import urllib.parse  # For checking the base URL's scheme and host
from collections.abc import Iterable  # For telling a collection of areas from one id
from datetime import (
    UTC,  # For today's date
    date,  # For date arguments and archive days
    datetime,  # For the time of a start or end
    time,  # For the first and last instant of a day
)
from pathlib import Path  # For archive files and the Parquet and CSV paths
from typing import (
    TYPE_CHECKING,  # For imports needed only by the type checker
    Any,  # For the decoded JSON and pass-through arguments
    Literal,  # For the as_dataframe flags of the overloads
    overload,  # For the signatures that depend on as_dataframe
    override,  # For the BaseClient hooks this client replaces
)
from zoneinfo import ZoneInfo  # For the Spanish day of a time with an offset

import pandas as pd  # For the returned data frames
import requests  # For the session and the network errors retried
from wrapkit.client import BaseClient  # For the shared HTTP client base
from wrapkit.http import RateLimit, RetryPolicy  # For the rate limit and retries
from wrapkit.log import package_logger  # For the package logger

from pyesios._frames import (
    CALENDAR_TRUNCS,  # For the time steps of a day or longer
    ZONE,  # For the zone of ESIOS's days
    check_indicator,  # For refusing a file of another indicator
    check_periods,  # For refusing a file with rows that would stay beside whole periods
    empty_quantity_units,  # For the unit column of files from older versions
    finish_tidy,  # For the tidy shape
    held_rows,  # For the stored rows that an update without a start goes on from
    last_time,  # For the last period stored
    new_rows,  # For the rows new_observations returns
    own_rows,  # For the stored rows of the fetched series
    period_start,  # For the tidy ``date`` column
    update_csv_file,  # For update_csv
    warn_new_areas,  # For areas that such an update fetches only in part
    write_parquet,  # For to_parquet
)
from pyesios._frames import as_polars as as_polars_frame  # For the polars output
from pyesios.exceptions import (
    EsiosAuthError,  # For a missing or rejected token
    EsiosError,  # For network and request errors
    EsiosHTTPError,  # For HTTP error answers
    EsiosNoFileError,  # For an archive day without a file
)

if TYPE_CHECKING:
    import polars as pl  # For the polars return type
    from wrapkit.http import GiveUpEvent, RetryEvent  # For the retry hook events

#: Dimension columns of the tidy shape (see :meth:`EsiosClient.indicator`).
TIDY_DIMENSIONS = ("indicator_id", "geo_id", "geo_name")

DEFAULT_BASE_URL = "https://api.esios.ree.es"
_ACCEPT = "application/json; application/vnd.esios-api-v2+json"
# Archive files come as zip, xls, xml or csv depending on the archive.
_ARCHIVE_ACCEPT = "*/*"
# The file name in ``Content-Disposition: attachment; filename=...``.
_FILENAME = re.compile(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)\"?", re.IGNORECASE)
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


# HTTP 429 and 5xx answers and the network errors above are retried. Retry
# number ``k + 1`` waits ``growth ** k`` seconds (``growth`` is the client's
# ``retry_backoff``: 1, 2, 4, ... by default; below 1 the waits shrink), with no
# cap and no jitter. A numeric ``Retry-After`` on a 429 or 503 replaces that
# wait and is honoured in full up to ``max_retry_after`` (120 s); a longer one
# is not retried.
_RETRY_POLICY = RetryPolicy(
    max_retries=3,
    statuses=_RETRYABLE_STATUS,
    backoff=1.0,
    growth=2.0,
    jitter=False,
    max_wait=math.inf,
    transport_errors=_NETWORK_ERRORS,
    retry_certificate_errors=True,
)
_ALLOWED_SCHEMES = ("http", "https")
# Redirects are followed by hand, and only within the API's own origin (scheme
# and host): requests forwards custom headers such as ``x-api-key`` to any host
# a redirect names (it strips only ``Authorization``), https to http included.
_MAX_REDIRECTS = 5
# Plain http is accepted only for these hosts (local test servers): anywhere
# else it would send the token in clear text.
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# Carried by every session the client creates, and sent in place of requests'
# default on a caller's ``session=``; a User-Agent of the caller's own is kept.
_USER_AGENT = "pyesios-client (+https://github.com/hmorao95/pyesios-client)"

# Start/end text at year, quarter or month precision; see ``_fmt``.
_YEAR = re.compile(r"(\d{4})")
_QUARTER = re.compile(r"(\d{4})-?[Qq]([1-4])")
_MONTH = re.compile(r"(\d{4})-(0[1-9]|1[0-2])")
# A day without dashes, accepted as a start or end.
_BASIC_DAY = re.compile(r"(\d{4})(\d{2})(\d{2})")
# An archive day; see ``_archive_day``.
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
# The last instant ``_fmt`` gives a day, and the last month of a year.
_DAY_END = time(23, 59, 59)
_DECEMBER = 12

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
    This function returns the first and last day of a year, quarter or month.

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
    This function coerces a date or datetime into the ISO string ESIOS expects.

    Both bounds are inclusive. A bare ``YYYY-MM-DD`` gains a time of day, so an
    end date covers the whole day. A year (``2005``), quarter (``2005-Q2`` or
    ``2005Q2``) or month (``2005-06``) covers the whole period: as a start it
    is the period's first instant, as an end its last (``2005-06`` ends at
    ``2005-06-30T23:59:59``). ``YYYYMMDD`` is read as ``YYYY-MM-DD``. Anything
    else (full ISO datetimes, odd strings) passes through as text.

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
    if match := _BASIC_DAY.fullmatch(text):
        text = "-".join(match.groups())
    if bounds := _period_bounds(text):
        text = bounds[1] if end_of_day else bounds[0]
    if len(text) == _ISO_DATE_LENGTH:
        return text + ("T23:59:59" if end_of_day else "T00:00:00")
    return text


def _today() -> date:
    """
    This function returns today's date.

    Returns:
        date: The date in UTC, at most two hours behind Spain's.
    """
    return datetime.now(UTC).date()


def _local_time(text: str) -> datetime | None:
    """
    This function reads a formatted start or end as Spanish local time.

    Args:
        text (str): A start or end as :func:`_fmt` returns it. Without a UTC
            offset it is local already.

    Returns:
        datetime | None: The tz-naive time, or ``None`` if ``text`` is not
        ISO 8601.
    """
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(ZoneInfo(ZONE)).replace(tzinfo=None)


def _bounds(day: date, time_trunc: str) -> tuple[date, date]:
    """
    This function returns the first and last day of the period that holds ``day``.

    Args:
        day (date): Any day.
        time_trunc (str): ``"day"``, ``"month"`` or ``"year"``.

    Returns:
        tuple[date, date]: The first and the last day.
    """
    if time_trunc == "month":
        last = calendar.monthrange(day.year, day.month)[1]
        return day.replace(day=1), day.replace(day=last)
    if time_trunc == "year":
        return day.replace(month=1, day=1), day.replace(month=_DECEMBER, day=31)
    return day, day


def _whole_hour(text: str, *, end: bool) -> str:
    """
    This function moves a start back to the beginning of its hour, or an end on to its last second.

    Args:
        text (str): A start or end as :func:`_fmt` returns it.
        end (bool): Whether it is an end.

    Returns:
        str: The new time, or ``text`` itself if it cuts no hour or is not
        ISO 8601.
    """
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return text
    if moment.tzinfo is not None:
        # An hour begins at the same time in Spain and in UTC, but not at +05:30.
        moment = moment.astimezone(UTC)
    edge = (
        moment.replace(minute=59, second=59)
        if end
        else moment.replace(minute=0, second=0, microsecond=0)
    )
    return text if edge == moment else edge.isoformat()


def _whole_periods(
    start: str | date | None, end: str | date | None, time_trunc: str
) -> tuple[str | None, str | None]:
    """
    This function widens a range so that it cuts no hour, day, month or year.

    ESIOS combines only the values between the two dates, so a month asked for
    from its 15th comes back as half a month. The start moves back to the
    first instant of its period and the end on to the last, or to the end of
    today while that period is still open.

    Args:
        start (str | date | None): The start asked for, as
            :meth:`EsiosClient.indicator` takes it.
        end (str | date | None): The (inclusive) end asked for; ``None`` is
            left to ESIOS.
        time_trunc (str): ``"hour"``, ``"day"``, ``"month"`` or ``"year"``.

    Returns:
        tuple[str | None, str | None]: The start and end to send.

    Raises:
        ValueError: If days, months or years are asked for without a start
            (there was no stored row to take it from), or with a start or end
            that is not ISO 8601: whether it cuts a period cannot be told.
    """
    first = None if start is None else _fmt(start, end_of_day=False)
    last = None if end is None else _fmt(end, end_of_day=True)
    if time_trunc not in CALENDAR_TRUNCS:
        return (
            None if first is None else _whole_hour(first, end=False),
            None if last is None else _whole_hour(last, end=True),
        )
    if first is None:
        msg = (
            f"time_trunc={time_trunc!r} needs start here: there is no stored row of the "
            "indicator, or of one of the areas, to go on from. ESIOS would choose the "
            f"range, and a {time_trunc} that it covers only in part would be stored as "
            f"a whole one. Pass a day in the first {time_trunc} to fetch."
        )
        raise ValueError(msg)
    opens = _local_time(first)
    closes = None if last is None else _local_time(last)
    if opens is None or (last is not None and closes is None):
        name, value = ("start", start) if opens is None else ("end", end)
        msg = (
            f"{name} must be YYYY-MM-DD, an ISO datetime, or a year, quarter or "
            f"month such as 2024, 2024-Q2 or 2024-06, got {str(value)!r}"
        )
        raise ValueError(msg)
    first = f"{_bounds(opens.date(), time_trunc)[0]}T00:00:00"
    if closes is not None:
        day = closes.date()
        whole = min(_bounds(day, time_trunc)[1], max(day, _today()))
        last = f"{whole}T{_DAY_END}"
    return first, last


def _range_from(
    latest: pd.Timestamp, end: str | date | None
) -> tuple[date, str | date]:
    """
    This function returns the range of an update without a start: from the last stored period to today.

    Args:
        latest (pd.Timestamp): The last local time stored; in a forecast it
            lies ahead of today.
        end (str | date | None): The (inclusive) end asked for, if any.

    Returns:
        tuple[date, str | date]: The start, no later than today or ``end``,
        and the end: ``end``, or the later of today and ``latest``.
    """
    stored, today = latest.date(), _today()
    if end is None:
        return min(stored, today), max(stored, today)
    closes = _local_time(_fmt(end, end_of_day=True))
    return min(stored, today, closes.date() if closes else today), end


def _warn_partial(
    start: str | date | None, end: str | date | None, time_trunc: str | None
) -> None:
    """
    This function logs a warning when a range cuts its first or last day, month or year.

    A last period that is not over yet is left out: it is partial whatever the
    end.

    Args:
        start (str | date | None): The start asked for.
        end (str | date | None): The (inclusive) end asked for.
        time_trunc (str | None): The granularity asked for; nothing is logged
            for one finer than a day.
    """
    if time_trunc not in CALENDAR_TRUNCS:
        return
    opens = None if start is None else _local_time(_fmt(start, end_of_day=False))
    closes = None if end is None else _local_time(_fmt(end, end_of_day=True))
    cut = []
    if opens is not None:
        whole = datetime.combine(_bounds(opens.date(), time_trunc)[0], time.min)
        if opens != whole:
            cut.append(f"the first starts at {opens:%Y-%m-%d %H:%M}")
    if closes is not None:
        final = _bounds(closes.date(), time_trunc)[1]
        whole = datetime.combine(final, _DAY_END.replace(second=0))
        if closes < whole and final < _today():
            cut.append(f"the last ends at {closes:%Y-%m-%d %H:%M}")
    if cut:
        _log.warning(
            "ESIOS combines only the values between start and end, so the %s at "
            "the edge may be partial: %s",
            time_trunc,
            ", ".join(cut),
        )


def _areas(
    geo_ids: int | str | Iterable[int | str],
) -> int | str | list[int | str]:
    """
    This function returns the areas to ask for, any collection of them as a list.

    A generator can be read only once, and ``urlencode`` repeats a parameter
    only for values that have a length.

    Args:
        geo_ids (int | str | Iterable[int | str]): The areas as given.

    Returns:
        int | str | list[int | str]: The one id, or the list of ids.

    Raises:
        ValueError: If no area is named; ESIOS would answer with all of them.
    """
    if isinstance(geo_ids, str) or not isinstance(geo_ids, Iterable):
        areas: int | str | list[int | str] = geo_ids
        empty = not str(geo_ids).strip()
    else:
        areas = list(geo_ids)
        empty = not areas
    if empty:
        msg = "geo_ids is empty; leave it out for every area of the indicator"
        raise ValueError(msg)
    return areas


def _clean_token(token: str | None) -> str | None:
    """
    This function strips a token's surrounding whitespace and refuses control characters.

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
    This function returns the EsiosError for a ``requests`` error, without the token.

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


def _archive_day(value: str | date) -> str:
    """
    This function returns the ``YYYY-MM-DD`` text of an archive day.

    Args:
        value (str | date): A date, a datetime or ``YYYY-MM-DD`` text (a longer
            ISO datetime is cut to its date).

    Returns:
        str: The day as ``YYYY-MM-DD``.

    Raises:
        ValueError: If the value is not a calendar date.
    """
    text = value.isoformat() if isinstance(value, date) else str(value)
    day = text[:_ISO_DATE_LENGTH]
    msg = f"An archive day must be YYYY-MM-DD, got {text!r}"
    # ``fromisoformat`` alone would also take the basic form ``20260901``.
    if not _DAY.fullmatch(day):
        raise ValueError(msg)
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ValueError(msg) from None
    return day


def _attachment_name(header: str | None) -> str | None:
    """
    This function returns the bare file name a ``Content-Disposition`` header gives.

    Only the last path component is kept, so a name such as ``../x.zip`` cannot
    write outside the folder it is saved into.

    Args:
        header (str | None): The ``Content-Disposition`` value, if any.

    Returns:
        str | None: The file name, or ``None`` if the header names none.
    """
    match = _FILENAME.search(header or "")
    if not match:
        return None
    name = urllib.parse.unquote(match[1]).replace("\\", "/").rsplit("/", 1)[-1]
    name = name.strip()
    return None if name in {"", ".", ".."} else name


class EsiosClient(BaseClient):
    """
    This class is the client for the ESIOS API.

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
        ValueError: If ``base_url`` is not an ``https`` URL (plain ``http``
            only for localhost), the token holds a control character inside
            it, or ``retry_backoff`` is not a positive number.
        RateLimitError: If ``throttle`` asks for more than one request per
            second (a ``ValueError`` subclass from ``wrapkit.http``).
    """

    distribution = "pyesios-client"
    project_url = "https://github.com/hmorao95/pyesios-client"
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
    # A caller's session keeps its own User-Agent; the session the client
    # creates carries it in its headers.
    force_user_agent = False
    session_user_agent = True
    # max_retries and retry_backoff can be changed after construction.
    live_retry_policy = True
    # _on_give_up hears of a Retry-After over 120 s on the last attempt too,
    # so _check's message says "not retrying" then as well.
    give_up_on_last = True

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
        This method stores the settings; see the class docstring for the arguments.

        Raises:
            ValueError: If ``base_url`` is not an ``https`` URL (plain
                ``http`` only for localhost), the token holds a control
                character inside it, or ``retry_backoff`` is not a positive
                number.
        """
        # The token is checked first, as before: a control character in it is
        # a ValueError whatever the other arguments.
        clean = _clean_token(token or os.environ.get("ESIOS_TOKEN"))
        root = base_url.rstrip("/")
        # Only web URLs: fail early with a clear message for anything else.
        parts = urllib.parse.urlsplit(root)
        if parts.scheme not in _ALLOWED_SCHEMES:
            msg = f"base_url must be an http(s) URL, got {base_url!r}"
            raise ValueError(msg)
        if parts.scheme == "http" and parts.hostname not in _LOOPBACK_HOSTS:
            msg = (
                "base_url must use https (plain http is only accepted for "
                f"localhost), so the token is never sent in clear: {base_url!r}"
            )
            raise ValueError(msg)
        # The only origin the token is ever sent to (see ``_same_origin``).
        self._origin = (parts.scheme, parts.netloc.lower())
        # Read by _retry_policy, for every request (live_retry_policy).
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.throttle = throttle
        # The give-up _on_give_up noted for the answer _check gets next.
        self._gave_up: GiveUpEvent | None = None
        super().__init__(
            # "" rather than None: the environment has been read already.
            api_key=clean or "",
            base_url=root,
            timeout=timeout,
            session=session,
            requests_per_second=1.0 / throttle if throttle else None,
        )

    # -- settings ----------------------------------------------------------
    @override
    def _user_agent(self) -> str:
        """
        This method returns the package's User-Agent, ``pyesios-client (+<project URL>)``.

        Returns:
            str: The User-Agent sent unless a caller's session has its own.
        """
        return _USER_AGENT

    @override
    def _throttle_key(self) -> str:
        """
        This method returns the key the throttle shares its request history under.

        Returns:
            str: The base URL's network location (host and any port): one
            budget per host, shared with every other client in the process.
        """
        return urllib.parse.urlsplit(self.base_url).netloc

    @override
    def _retry_policy(self) -> RetryPolicy:
        """
        This method returns the retry rules for the current ``max_retries`` and ``retry_backoff``.

        Returns:
            RetryPolicy: HTTP 429, 500, 502, 503 and 504 and network errors
            are retried up to ``max_retries`` times, retry number ``k + 1``
            waiting ``retry_backoff ** k`` seconds, or a 429's or 503's
            numeric ``Retry-After`` in full.

        Raises:
            ValueError: If ``retry_backoff`` is not a positive number.
        """
        if not self.retry_backoff > 0:
            msg = f"retry_backoff must be positive, got {self.retry_backoff!r}"
            raise ValueError(msg)
        return dataclasses.replace(
            _RETRY_POLICY, max_retries=self.max_retries, growth=self.retry_backoff
        )

    @override
    def _repr_fields(self) -> dict[str, object]:
        """
        This method returns what ``repr`` shows: the base URL, whether a token is set, the timeout.

        Returns:
            dict[str, object]: ``base_url``, then ``api_key`` (``set`` or
            ``unset``, never the token) and ``timeout``.
        """
        return {"base_url": self.base_url, **super()._repr_fields()}

    # -- low level ---------------------------------------------------------
    def _headers_for_request(self) -> dict[str, str]:
        """
        This method builds the request headers other than the token (BaseClient adds it).

        Returns:
            dict[str, str]: The headers ESIOS expects.

        Raises:
            EsiosAuthError: If no token was given or found in the environment,
                and the answers do not come from a wrapkit snapshot.
        """
        if not self._api_key and not self._replaying:
            msg = (
                "No ESIOS token. Pass token=... or set the ESIOS_TOKEN "
                "environment variable (request a free personal token at "
                "https://www.esios.ree.es/es/token)."
            )
            raise EsiosAuthError(msg)
        return {"Accept": _ACCEPT, "Content-Type": "application/json"}

    def raw(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """
        This method GETs an arbitrary ESIOS path and returns the decoded JSON ``dict``.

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
            ValueError: If ``path`` does not start with ``/``, or would send
                the request (and the token) to a host other than ``base_url``'s.
        """  # ruff: ignore[extraneous-docstring-exception] - the HTTP errors are raised by _check, inside _send
        if not path.startswith("/"):
            msg = f"path must start with '/', got {path!r}"
            raise ValueError(msg)
        url = f"{self.base_url}{path}"
        # "/x" cannot change the host after an origin with no path, but check
        # the URL as sent rather than rely on how it was built (``base_url``
        # may have been changed after construction).
        if not self._same_origin(url):
            msg = f"path {path!r} leaves {self.base_url}"
            raise ValueError(msg)
        # Encode the query here (not via requests' ``params=``) so the URL that
        # is sent, logged and named in errors is exactly ``urlencode(doseq)``.
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        headers = self._headers_for_request()
        # A transport error comes without a link (cause or context) to the
        # error ``requests`` raised, whose text may quote the token.
        resp = self._follow(url, headers)
        payload: dict[str, Any] = json.loads(resp.content)
        return payload

    def _same_origin(self, url: str) -> bool:
        """
        This method tells whether ``url`` has the construction-time ``base_url``'s scheme and host (and port).

        Args:
            url (str): An absolute URL.

        Returns:
            bool: True if the token may be sent to ``url``.
        """
        parts = urllib.parse.urlsplit(url)
        return (parts.scheme, parts.netloc.lower()) == self._origin

    def _follow(self, url: str, headers: dict[str, str]) -> requests.Response:
        """
        This method GETs ``url``, following redirects only within ``base_url``'s scheme and host.

        Each hop goes through :meth:`_send` with ``allow_redirects=False``
        (throttle, retries and ``_check`` included): the token travels in a
        custom header, which requests would otherwise forward to any host a
        redirect names. At most five redirects are followed.

        Args:
            url (str): The full request URL, query string included.
            headers (dict[str, str]): The request headers other than the token.

        Returns:
            requests.Response: The final, non-redirect answer.

        Raises:
            EsiosHTTPError: If a redirect points to another scheme or host, or
                there are more than five in a row.
        """
        current = url
        for _ in range(_MAX_REDIRECTS + 1):
            resp = self._send("GET", current, headers=headers, allow_redirects=False)
            if not resp.is_redirect:
                return resp
            target = urllib.parse.urljoin(current, resp.headers["Location"])
            resp.close()
            if not self._same_origin(target):
                where = urllib.parse.urlsplit(target)
                msg = (
                    f"ESIOS redirected the request to {where.scheme}://"
                    f"{where.netloc}; not followed, so the token is not sent "
                    "outside the API's own host"
                )
                raise EsiosHTTPError(msg)
            self.logger.debug("Redirected to %s", target)
            current = target
        msg = f"ESIOS redirected more than {_MAX_REDIRECTS} times for {url}"
        raise EsiosHTTPError(msg)

    @override
    def _announce(
        self,
        method: str,
        label: str,
        pairs: list[tuple[str, Any]],
        body: object = None,
    ) -> None:
        """
        This method logs a request at DEBUG: the method and the full URL.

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
    def _describe_answer(
        self, resp: requests.Response, label: str, seconds: float
    ) -> str:
        """
        This method returns the DEBUG answer line: ``HTTP <status> in <seconds>s``.

        Args:
            resp (requests.Response): The answer.
            label (str): The request URL (not logged).
            seconds (float): Seconds the attempt took.

        Returns:
            str: The status and the seconds, to two decimals.
        """
        del label
        return f"HTTP {resp.status_code} in {seconds:.2f}s"

    @override
    def _on_retry(self, event: RetryEvent) -> None:
        """
        This method logs a retry at WARNING: ``<reason>; retrying in <s>s (attempt <n> of <total>)``.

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
        This method notes, without logging, a ``Retry-After`` too long to wait out.

        Called on any attempt, the last included (``event.last``, which
        ``give_up_on_last`` asks for). The answer then goes to
        :meth:`_check`, whose error message says so.

        Args:
            event (GiveUpEvent): The header and the seconds read from it.
        """
        self._gave_up = event

    @override
    def _no_attempts(self, label: str) -> Exception:
        """
        This method returns the error for a negative ``max_retries``: no request is sent.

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
        This method returns the error for a request that could not be sent.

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
        This method raises the package's error for an HTTP error answer.

        Args:
            resp (requests.Response): The final answer.
            label (str): The request URL.

        Raises:
            EsiosAuthError: If ESIOS rejects the token (HTTP 401).
            EsiosHTTPError: On any other HTTP error; the message names the
                status and the URL, and says so when a ``Retry-After`` over
                120 s was not waited out.
        """
        gave_up, self._gave_up = self._gave_up, None
        status = resp.status_code
        if status < _HTTP_BAD_REQUEST:
            return
        if status == _HTTP_UNAUTHORIZED:
            msg = "ESIOS rejected the token (HTTP 401)."
            raise EsiosAuthError(msg)
        msg = f"ESIOS returned HTTP {status} for {label}"
        if gave_up is not None:
            msg += f" and asks to retry after {gave_up.retry_after} s; not retrying"
        raise EsiosHTTPError(msg)

    # -- archives ----------------------------------------------------------
    def _archive_response(
        self, archive_id: int | str, day: str | date, locale: str
    ) -> requests.Response:
        """
        This method downloads one day of an archive and checks that a file came back.

        The request goes through the same path as every other (throttle,
        retries, same-origin redirects and ``_check``); the token is sent only
        when the client has one, since archives need none.

        Args:
            archive_id (int | str): Numeric ESIOS archive id.
            day (str | date): The day, ``YYYY-MM-DD`` or a date.
            locale (str): ``"es"`` or ``"en"``.

        Returns:
            requests.Response: The answer carrying the file.

        Raises:
            EsiosNoFileError: If ESIOS has no file for that day (it answers
                HTTP 200 with a JSON message instead of a file).
        """
        text = _archive_day(day)
        query = urllib.parse.urlencode({"date": text, "locale": locale})
        path = f"/archives/{urllib.parse.quote(str(archive_id), safe='')}/download"
        url = f"{self.base_url}{path}?{query}"
        resp = self._follow(url, {"Accept": _ARCHIVE_ACCEPT})
        if "json" in resp.headers.get("Content-Type", "").lower():
            try:
                body = json.loads(resp.content)
            except ValueError:
                body = None
            detail = (
                str(body.get("message", "")).strip() if isinstance(body, dict) else ""
            )
            msg = f"ESIOS has no file for archive {archive_id} on {text}"
            raise EsiosNoFileError(f"{msg}: {detail}" if detail else msg)
        self.logger.info(
            "Fetched %d bytes of archive %s for %s", len(resp.content), archive_id, text
        )
        return resp

    def archive(
        self, archive_id: int | str, day: str | date, *, locale: str = "es"
    ) -> bytes:
        """
        This method downloads one day's file of an ESIOS archive, without needing a token.

        Archives are the operator's daily files, such as ``34`` (I90DIA: unit
        programmes and redispatch by restriction type, published 90 days after
        the day). Most come as a zip of CSV or Excel sheets.

        Args:
            archive_id (int | str): Numeric ESIOS archive id, e.g. ``34``.
            day (str | date): The day, ``YYYY-MM-DD`` or a date.
            locale (str): ``"es"`` (default) or ``"en"``.

        Returns:
            bytes: The file as served.
        """
        return self._archive_response(archive_id, day, locale).content

    def save_archive(
        self,
        path: str | Path,
        archive_id: int | str,
        day: str | date,
        *,
        locale: str = "es",
    ) -> Path:
        """
        This method downloads one day's archive file and writes it to disk.

        Args:
            path (str | Path): Destination file or folder. In a folder the file
                keeps the name ESIOS gives it (for example
                ``34-I90DIA-2026-09-01T23-59-59Z+00-00.zip``). A folder is one
                that exists, or text that ends in a slash (``"raw/"``), which
                is created if needed. ``Path("raw/")`` has lost its slash, so
                it is a folder only if ``raw`` exists. Missing parent folders
                of a file path are created.
            archive_id (int | str): Numeric ESIOS archive id, e.g. ``34``.
            day (str | date): The day, ``YYYY-MM-DD`` or a date.
            locale (str): ``"es"`` (default) or ``"en"``.

        Returns:
            Path: The file that was written.
        """
        resp = self._archive_response(archive_id, day, locale)
        target = Path(path)
        if target.is_dir() or str(path).endswith(("/", os.sep)):
            name = _attachment_name(resp.headers.get("Content-Disposition"))
            target /= name or f"archive-{archive_id}-{_archive_day(day)}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(resp.content)
        self.logger.info("Wrote archive %s to %s", archive_id, target)
        return target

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
        This method lists indicators, optionally filtered by a free-text ``text`` search.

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
        This method searches the indicator catalog by name (e.g. ``"restricciones"``).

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
        time_agg: str | None = None,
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
        time_agg: str | None = None,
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
        time_agg: str | None = None,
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
        time_agg: str | None = None,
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
        time_agg: str | None = None,
        geo_ids: int | str | Iterable[int | str] | None = None,
        as_dataframe: bool = True,
        tidy: bool = False,
        as_polars: bool = False,
        **extra: Any,
    ) -> pd.DataFrame | dict[str, Any] | pl.DataFrame:
        """
        This method fetches one indicator's time series.

        With ``tidy=True`` the result is a long DataFrame with exactly the
        columns ``date``, ``indicator_id``, ``geo_id``, ``geo_name``,
        ``value`` and ``unit``, the shape shared by the other API wrappers.
        ``unit`` is missing: ESIOS names the quantity (``magnitud``, such as
        ``Precio``) but no unit. ESIOS timestamps carry a
        UTC offset: for sub-daily data (``hour``, ...) ``date`` is the period
        start converted to **UTC, then tz-naive**; for ``day``, ``month`` and
        ``year`` it is the local (Spanish) calendar period start, so a month
        is dated on its 1st rather than at 23:00 UTC the day before. With
        ``time_trunc=None`` (the indicator's own granularity) timestamps that
        are all local midnights are read as calendar periods, others as
        sub-daily.

        ESIOS combines only the values between ``start`` and ``end``: with
        ``time_trunc="month"`` a start of 15 June gives the value of 15 to 30
        June. The range is sent as given, with a warning in the log when it
        cuts its first or last day, month or year; the period that is still
        running is partial in any case. :meth:`update_csv` and
        :meth:`new_observations` ask for whole periods instead.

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
            time_agg (str | None): How ESIOS combines the values that fall in
                one ``time_trunc`` period: ``"sum"`` or ``"average"``. It is
                sent only when given; ESIOS documents ``sum`` as its default,
                so ask for ``"average"`` when grouping a price.
            geo_ids (int | str | Iterable[int | str] | None): An id or iterable
                of the indicator's own geo ids (e.g. ``8741`` for peninsular
                Spain in ``1001``, ``3`` for Spain in ``600``). Omit for every
                area of the indicator, one row per period and area.
            as_dataframe (bool): Return a :class:`pandas.DataFrame` (default)
                or the raw ``indicator`` dict.
            tidy (bool): Return the tidy long DataFrame described above.
            as_polars (bool): Return a polars DataFrame (needs the ``polars``
                extra); works with ``tidy`` too.
            **extra (Any): Further query parameters passed through to ESIOS.

        Returns:
            pd.DataFrame | dict[str, Any] | pl.DataFrame: The values
            (``datetime`` parsed to UTC), the tidy frame, a polars frame, or
            the raw dict. The pandas frames have ``indicator_id``, ``name``
            and ``magnitud`` in ``attrs``.

        Raises:
            ValueError: If ``tidy`` or ``as_polars`` is combined with
                ``as_dataframe=False``, or ``geo_ids`` is empty.
        """
        if (tidy or as_polars) and not as_dataframe:
            msg = "tidy and as_polars need as_dataframe=True"
            raise ValueError(msg)
        _warn_partial(start, end, time_trunc)
        params: dict[str, Any] = {}
        if start is not None:
            params["start_date"] = _fmt(start, end_of_day=False)
        if end is not None:
            params["end_date"] = _fmt(end, end_of_day=True)
        if time_trunc:
            params["time_trunc"] = time_trunc
        if time_agg is not None:
            params["time_agg"] = time_agg
        if geo_ids is not None:
            params["geo_ids[]"] = _areas(geo_ids)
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
            frame = _to_tidy(ind, indicator_id, time_trunc)
        else:
            frame = pd.DataFrame(ind.get("values", []))
            if not frame.empty and "datetime" in frame:
                frame["datetime"] = pd.to_datetime(
                    frame["datetime"], utc=True, errors="coerce"
                )
        # A NumPy integer cannot be written to Parquet with the attrs.
        frame.attrs["indicator_id"] = (
            int(indicator_id)
            if isinstance(indicator_id, numbers.Integral)
            else indicator_id
        )
        frame.attrs["name"] = ind.get("name")
        frame.attrs["magnitud"] = _quantity(ind)
        return as_polars_frame(frame) if as_polars else frame

    # -- files and incremental updates -------------------------------------
    def _frame(self, indicator_id: int | str, **kwargs: Any) -> pd.DataFrame:
        """
        This method fetches an indicator as a pandas DataFrame (default or tidy shape).

        Args:
            indicator_id (int | str): Numeric ESIOS indicator id.
            **kwargs (Any): Forwarded to :meth:`indicator` (``start``, ``end``,
                ``time_trunc``, ``time_agg``, ``geo_ids``, ``tidy``, extra
                query parameters).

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

    def _update_rows(
        self,
        existing: pd.DataFrame | str | Path,
        indicator_id: int | str,
        *,
        start: str | date | None = None,
        end: str | date | None = None,
        **kwargs: Any,
    ) -> pd.DataFrame:
        """
        This method fetches the rows to compare with a prior extract: whole periods only.

        The range is widened by :func:`_whole_periods`. If a range of days,
        months or years begins after the last one stored for the same series,
        that one is fetched as well: it may have been stored before it was
        over. Without a start they go on from that one (:func:`_range_from`).

        Args:
            existing (pd.DataFrame | str | Path): The prior extract or a CSV
                path.
            indicator_id (int | str): Numeric ESIOS indicator id.
            start (str | date | None): The start, as in :meth:`indicator`.
                ``None`` with days, months or years: the last one stored.
            end (str | date | None): The end, inclusive, as in
                :meth:`indicator`.
            **kwargs (Any): Forwarded to :meth:`indicator`.

        Returns:
            pd.DataFrame: The fetched rows, with the ``attrs`` of one answer.
        """
        if not kwargs.get("tidy"):
            check_indicator(existing, indicator_id)
        if kwargs.get("geo_ids") is not None:
            # Read a generator once: there may be two requests.
            kwargs["geo_ids"] = _areas(kwargs["geo_ids"])
        step = kwargs.get("time_trunc", "hour")
        if step != "hour" and step not in CALENDAR_TRUNCS:
            # The indicator's own granularity, or a finer step: nothing to widen.
            return self._frame(indicator_id, start=start, end=end, **kwargs)
        held = None
        if start is None and step in CALENDAR_TRUNCS:
            held = held_rows(existing, indicator_id, kwargs.get("geo_ids"))
            if (latest := last_time(held)) is not None:
                start, end = _range_from(latest, end)
        first, last = _whole_periods(start, end, step)
        fresh = self._frame(indicator_id, start=first, end=last, **kwargs)
        if held is not None:
            warn_new_areas(held, fresh)
        if step == "hour":
            return fresh
        stored = own_rows(existing, fresh)
        latest = last_time(stored)
        if latest is not None and latest.isoformat() < str(first):
            first, last = _whole_periods(latest, latest, step)
            more = self._frame(indicator_id, start=first, end=last, **kwargs)
            if not more.empty:
                fresh = pd.concat([more, fresh], ignore_index=True)
                fresh.attrs = more.attrs
        check_periods(existing, stored, fresh, step)
        return fresh

    def to_parquet(
        self, path: str | Path, indicator_id: int | str, **kwargs: Any
    ) -> Path:
        """
        This method fetches an indicator and writes it to a Parquet file in one step.

        Args:
            path (str | Path): Destination ``.parquet`` path.
            indicator_id (int | str): Numeric ESIOS indicator id.
            **kwargs (Any): Forwarded to :meth:`indicator` (``start``, ``end``,
                ``time_trunc``, ``time_agg``, ``geo_ids``, ``tidy``, ...).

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
        This method fetches only the values missing from an already-extracted set.

        ``existing`` is a DataFrame or a CSV path in the same shape as the fetch
        (default or ``tidy=True``). Rows are matched on every column except
        ``value`` and ``unit`` (timestamps compared in UTC, other keys as
        text); with ``include_revisions`` rows whose value changed are returned
        too. This is the file-free building block of :meth:`update_csv`: it
        asks for whole periods as that does, and refuses the same extracts. A
        DataFrame from :meth:`indicator` carries its indicator in ``attrs``.

        Args:
            existing (pd.DataFrame | str | Path): The prior extract or a CSV
                path; a missing file counts as empty.
            indicator_id (int | str): Numeric ESIOS indicator id.
            include_revisions (bool): Also return values that have changed.
            **kwargs (Any): Forwarded to :meth:`indicator`.

        Returns:
            pd.DataFrame: The new (and revised) rows; empty when up to date.
        """
        fresh = self._update_rows(existing, indicator_id, **kwargs)
        return new_rows(existing, fresh, include_revisions=include_revisions)

    def update_csv(
        self, path: str | Path, indicator_id: int | str, **kwargs: Any
    ) -> pd.DataFrame:
        """
        This method incrementally updates a CSV of indicator values.

        The first run writes the full extract. Later runs read the file, fetch
        again, upsert on the row key (every column but ``value``/``unit`` and
        the contributing ``geo_ids`` of a ``geo_agg`` request),
        overwrite revised values, append new rows and keep stored rows outside
        the fetched range. If nothing changed the file is left untouched.

        ESIOS combines only the values between the two dates, so the range is
        widened to whole periods: the start moves back to the beginning of its
        hour, day, month or year and the end on to the last instant, or to the
        end of today while the period is open. If a range of days, months or
        years begins after the last one stored, that one is fetched again too,
        since it may have been stored before it was over. Without ``start``
        these three go on from the last one stored for the indicator (and
        ``geo_ids``), to the end of today unless ``end`` is given. With nothing
        to go on from they raise ``ValueError``, since ESIOS would choose the
        range.

        A file with rows that a whole period would not replace raises
        ``ValueError``: one that version 0.5.0 or earlier updated from inside a
        period, or one made with a finer ``time_trunc``. A coarser one is not
        noticed, and neither is another ``time_agg``.

        The rows of the default shape do not name the indicator, so such a file
        holds one: it is noted beside the file, in ``<file>.indicator.json``,
        and another raises ``ValueError``. A file without that note is taken
        for the indicator asked for, with a warning in the log. A tidy file
        can hold several indicators.

        Version 0.5.0 and earlier stored the quantity (``magnitud``) as the
        ``unit`` of a tidy file; the update empties it for this indicator.

        Args:
            path (str | Path): The CSV to create or update in place.
            indicator_id (int | str): Numeric ESIOS indicator id.
            **kwargs (Any): Forwarded to :meth:`indicator` (``start``, ``end``,
                ``time_trunc``, ``time_agg``, ``geo_ids``, ``tidy``, ...).

        Returns:
            pd.DataFrame: The new and revised rows (all rows on the first run);
            empty when the file was already up to date.
        """
        fresh = self._update_rows(path, indicator_id, **kwargs)
        changed = update_csv_file(path, fresh)
        empty_quantity_units(path, fresh)
        return changed


def _quantity(ind: dict[str, Any]) -> str | None:
    """
    This function returns what an indicator measures (the name of its first ``magnitud``).

    Args:
        ind (dict[str, Any]): The raw ``indicator`` object.

    Returns:
        str | None: The quantity in Spanish, e.g. ``"Precio"``, or ``None`` if
        not given. It is not a unit, and the answer has none.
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
    This function reshapes a raw indicator into the tidy long format.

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
        """
        This function returns a value column, or an all-missing one if absent.

        Returns:
            pd.Series: The ``values`` column, or all ``None`` if it is absent.
        """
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
            "unit": None,
        },
        index=values.index,
    )
    return finish_tidy(frame, TIDY_DIMENSIONS)
