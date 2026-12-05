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
import hashlib
import json
import os
import re
import stat
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NoReturn, overload

import pandas as pd
import requests
from wrapkit.http import RateLimit, RetryPolicy, Throttle
from wrapkit.log import RedactFilter, package_logger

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
    from collections.abc import Iterable
    from datetime import date

    import polars as pl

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
# Reads a numeric ``Retry-After`` on a 429 or 503. A wait it gives is honoured
# in full up to ``max_retry_after`` (120 s); a longer one is not retried.
_RETRY_AFTER = RetryPolicy()
_ALLOWED_SCHEMES = ("http", "https")
# Version prefix of on-disk cache filenames. Bump it whenever the key scheme
# changes so entries written under an older scheme can never be served.
_CACHE_KEY_VERSION = "v2"
# How long after a request's end date before its answer is final and may be
# cached. The cache never expires, and ESIOS keeps adding hours and corrections
# for recent days, so a range that ended more recently (or has no end) is
# always fetched again.
_SETTLE = pd.Timedelta(days=7)

# Sent by every session the client creates. A caller's ``session=`` is used as
# passed, its headers untouched.
_USER_AGENT = "esios-api (+https://github.com/hmorao95/esios-api)"

# Transient transport failures worth retrying (where ``urllib``'s ``URLError``
# and socket errors were caught before). A connect timeout is a
# ``ConnectionError`` too; a read timeout only a ``Timeout``.
_NETWORK_ERRORS = (
    requests.ConnectionError,
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
)

# Start/end text at year, quarter or month precision; see ``_fmt``.
_YEAR = re.compile(r"(\d{4})")
_QUARTER = re.compile(r"(\d{4})-?[Qq]([1-4])")
_MONTH = re.compile(r"(\d{4})-(0[1-9]|1[0-2])")

# The package logger. As a library it only emits records; its NullHandler keeps
# them silent until an application (or the CLI, see ``cli._configure_logging``)
# attaches a handler, e.g. ``logging.getLogger("pyesios").setLevel("DEBUG")``.
_log = package_logger("pyesios")

# One redaction filter for the process. The token travels only in the
# ``x-api-key`` header, never in a URL, so no query-parameter pattern is needed;
# every token a client uses is registered on it (``_register_secret``; tokens
# shorter than eight characters are ignored, real ESIOS tokens have 64) and
# replaced with ``***`` wherever it appears. It sits on the package logger and
# on the HTTP loggers (``urllib3.connectionpool`` and ``urllib3.util.retry``,
# which log URLs at DEBUG, plus ``httpx``) as a safety net.
_REDACT_FILTER = RedactFilter().install("pyesios")
_register_secret = _REDACT_FILTER.register


def _cache_key(prefix: str, path: str, params: dict[str, Any]) -> str:
    """
    Derive an on-disk cache file stem from the full request.

    The key hashes the API path together with *every* query parameter, so two
    requests that differ in any parameter (``geo_ids[]``, ``locale``, a time
    of day, ...) never share a cache entry. Parameters are normalised the way
    ``urlencode(..., doseq=True)`` sends them: values become strings, a scalar
    equals a one-element list, and list values are sorted, so key order and
    list order do not matter. The token travels in a header and is not part of
    ``path`` or ``params``, so it never enters the key.

    Args:
        prefix (str): A readable stem, e.g. ``"ind_44"``.
        path (str): The API path, e.g. ``"/indicators/44"``.
        params (dict[str, Any]): The query parameters of the request.

    Returns:
        str: ``"<version>_<prefix>_<hash>"``, safe as a filename stem.
    """
    normalised = {
        str(key): sorted(
            str(v)
            for v in (
                value if isinstance(value, (list, tuple, set, frozenset)) else [value]
            )
        )
        for key, value in params.items()
    }
    blob = json.dumps([path, normalised], sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]
    return f"{_CACHE_KEY_VERSION}_{prefix}_{digest}"


def _read_cache(cache_file: Path) -> tuple[bool, dict[str, Any]]:
    """
    Look up the answer cached at ``cache_file``.

    One ``lstat`` decides. A missing entry is a miss, and so is one that is not
    a regular file (a symlink, FIFO or directory), which is never followed or
    opened: :func:`_write_cache` only ever leaves a regular file there. The
    cache never expires, but an entry whose modification time is in the future
    counts as expired, since its age cannot be trusted; it is fetched again and
    replaced.

    Args:
        cache_file (Path): The cache entry, ``<cache_dir>/<cache_key>.json``.

    Returns:
        tuple[bool, dict[str, Any]]: ``(True, answer)`` on a hit, otherwise
        ``(False, {})``.
    """
    try:
        # lstat, not stat: a symlink at the entry name is not followed.
        info = cache_file.lstat()
    except OSError:
        return False, {}
    if not stat.S_ISREG(info.st_mode):
        # Anything else was put there by someone else. Reading it could follow
        # a link out of the cache directory or block for good on a FIFO.
        _log.debug("Cache entry not a regular file, ignored: %s", cache_file.name)
        return False, {}
    # The age comes from that same lstat. A negative one (a file time ahead of
    # the clock) is not taken as fresh. Compared in whole nanoseconds: in float
    # seconds, a file written a moment ago can look a hair ahead of the clock.
    if info.st_mtime_ns > time.time_ns():
        _log.debug("Cache entry dated in the future, ignored: %s", cache_file.name)
        return False, {}
    _log.debug("Cache hit: %s", cache_file.name)
    cached: dict[str, Any] = json.loads(cache_file.read_text(encoding="utf-8"))
    return True, cached


def _write_cache(cache_file: Path, data: dict[str, Any]) -> None:
    """
    Store an answer at ``cache_file`` by swapping in a new temp file.

    The answer is written to a temp file in the cache directory, which then
    replaces the entry, so a reader never sees a half-written entry and a failed
    write leaves none. The temp file is created exclusively, under a random name
    and with mode ``0o600`` on POSIX (which the entry keeps), so it is never a
    file or link someone else put there, nor the temp file of another write of
    the same entry. On any failure the temp file is removed and the error
    propagates.

    Args:
        cache_file (Path): The cache entry, ``<cache_dir>/<cache_key>.json``.
        data (dict[str, Any]): The decoded JSON answer.
    """
    # Encode first: an answer JSON cannot encode raises before any file exists.
    text = json.dumps(data)
    # mkstemp opens with O_CREAT | O_EXCL (plus O_NOFOLLOW where the OS has it)
    # and mode 0o600, drawing a new random name if one is taken.
    fd, name = tempfile.mkstemp(
        dir=cache_file.parent, prefix=f"{cache_file.name}.", suffix=".tmp"
    )
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        # A rename replaces whatever sits at the entry name, a symlink or hard
        # link included, without writing through it.
        temp.replace(cache_file)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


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


def _raise_request_error(exc: requests.RequestException, token: str | None) -> NoReturn:
    """
    Raise a non-transient ``requests`` error as EsiosError, without the token.

    An ``InvalidHeader`` quotes the header value, which can be the token, so
    for it (and for any error whose text holds the token) the message names
    only the exception type and keeps no link to the original. Any other error
    keeps its text and is chained as the cause. Call it outside the ``except``
    block that caught ``exc``, or the new error links back to it.

    Args:
        exc (requests.RequestException): The error ``requests`` raised.
        token (str | None): The client's token.

    Raises:
        EsiosError: Always.
    """
    detail = str(exc)
    if isinstance(exc, requests.exceptions.InvalidHeader) or (
        token and token in detail
    ):
        msg = f"ESIOS request failed ({type(exc).__name__}); check the token and the session settings."
        raise EsiosError(msg)
    msg = f"ESIOS request failed: {detail}"
    raise EsiosError(msg) from exc


class EsiosClient:
    """
    Client for the ESIOS API.

    Every request goes through :meth:`raw`, which adds the token header,
    optionally caches the decoded JSON on disk, retries transient failures and
    spaces requests to stay within :data:`RATE_LIMIT`.

    Args:
        token (str | None): The ESIOS API token. If omitted, the ``ESIOS_TOKEN``
            environment variable is used. A missing token is only an error when
            a request is actually made.
        base_url (str): API root, overridable for testing.
        cache_dir (str | os.PathLike[str] | None): If given, raw JSON responses
            are cached there for reproducibility. A request that ends less
            than a week ago, or has no end date, is always fetched again,
            since its data can still change.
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

    def __init__(
        self,
        token: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        cache_dir: str | os.PathLike[str] | None = None,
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
        self._token = _clean_token(token or os.environ.get("ESIOS_TOKEN"))
        _register_secret(self._token)
        self.base_url = base_url.rstrip("/")
        # Only web URLs: fail early with a clear message for anything else.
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
        # One budget per host, shared with every other client in the process.
        self._throttle = Throttle(
            1.0 / throttle if throttle else None,
            _log,
            limit=RATE_LIMIT,
            key=urllib.parse.urlsplit(self.base_url).netloc,
        )
        if session is None:
            session = requests.Session()
            # Assign rather than ``setdefault``: a fresh session already carries
            # requests' own ``python-requests/x.y`` User-Agent.
            session.headers["User-Agent"] = _USER_AGENT
        self.session = session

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

        With a ``cache_key`` and a ``cache_dir``, a cached answer is returned
        without a request. A cache entry that is not a regular file (a symlink,
        say), or whose modification time is in the future, is ignored, and the
        fresh answer replaces it.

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
            hit, cached = _read_cache(cache_file)
            if hit:
                return cached
        url = f"{self.base_url}{path}"
        # Encode the query here (not via requests' ``params=``) so the URL that
        # is sent, logged and named in errors is exactly ``urlencode(doseq)``.
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        headers = self._headers()
        # The URL carries no token (it travels in a header).
        _log.debug("GET %s", url)
        data = self._get(url, headers)
        if cache_file is not None:
            _write_cache(cache_file, data)
        return data

    def _backoff(
        self, attempt: int, reason: str, retry_after: float | None = None
    ) -> None:
        """
        Sleep before retry number ``attempt + 1``, logging why at WARNING.

        Args:
            attempt (int): The zero-based attempt that just failed.
            reason (str): What went wrong, e.g. ``HTTP 503``.
            retry_after (float | None): The server's ``Retry-After`` in
                seconds; when given it is the wait, in full.
        """
        delay = self.retry_backoff**attempt if retry_after is None else retry_after
        _log.warning(
            "%s; retrying in %.1fs (attempt %d of %d)",
            reason,
            delay,
            attempt + 2,
            self.max_retries + 1,
        )
        time.sleep(delay)

    def _send(self, url: str, headers: dict[str, str]) -> requests.Response:
        """
        Send one GET through the session, wrapping non-transient errors.

        A transient network error propagates as is, for the retry loop in
        :meth:`_get`; any other ``requests`` error becomes an EsiosError (see
        :func:`_raise_request_error`).

        Args:
            url (str): The full request URL, query string included.
            headers (dict[str, str]): Per-request headers (token, ``Accept``).

        Returns:
            requests.Response: The response, whatever its status.
        """
        try:
            return self.session.get(url, headers=headers, timeout=self.timeout)
        except _NETWORK_ERRORS:
            raise
        except requests.RequestException as exc:
            failure = exc
        # Raised here, outside the ``except`` block, so that an error that must
        # not quote ``failure`` keeps no link back to it.
        _raise_request_error(failure, self._token)

    def _get(self, url: str, headers: dict[str, str]) -> dict[str, Any]:
        """
        GET a URL, retrying transient failures with exponential backoff.

        The retries are this loop's own (the session's adapter does not retry),
        so each one is logged at WARNING by :meth:`_backoff`. Every attempt,
        retries included, first waits its turn on the client's throttle. A
        numeric ``Retry-After`` on a 429 or 503 sets the wait before the retry;
        one longer than 120 s is not waited out and the error is raised.

        Args:
            url (str): The full request URL, query string included.
            headers (dict[str, str]): Per-request headers (token, ``Accept``).

        Returns:
            dict[str, Any]: The decoded JSON response.

        Raises:
            EsiosAuthError: If ESIOS rejects the token (HTTP 401).
            EsiosHTTPError: On a non-retryable HTTP error, or a retryable one
                once the retries are used up.
            EsiosError: On a network error once the retries are used up, or on
                any other failure to send the request.
        """
        last: Exception | None = None
        for attempt in range(self.max_retries + 1):
            self._throttle.wait()
            started = time.monotonic()
            # Retrying needs the try inside the loop; the overhead is irrelevant
            # next to a network round trip.
            try:
                resp = self._send(url, headers)
            except _NETWORK_ERRORS as exc:
                if attempt < self.max_retries:
                    self._backoff(attempt, f"Network error: {exc}")
                    last = exc
                    continue
                msg = f"ESIOS request failed: {exc}"
                raise EsiosError(msg) from exc
            status = resp.status_code
            _log.debug("HTTP %s in %.2fs", status, time.monotonic() - started)
            if status >= _HTTP_BAD_REQUEST:
                if status == _HTTP_UNAUTHORIZED:
                    msg = "ESIOS rejected the token (HTTP 401)."
                    raise EsiosAuthError(msg)
                msg = f"ESIOS returned HTTP {status} for {url}"
                header = resp.headers.get("Retry-After")
                if _RETRY_AFTER.gives_up(status, header):
                    msg += f" and asks to retry after {header} s; not retrying"
                    raise EsiosHTTPError(msg)
                if status in _RETRYABLE_STATUS and attempt < self.max_retries:
                    wait = _RETRY_AFTER.retry_after(status, header)
                    self._backoff(attempt, f"HTTP {status}", wait)
                    last = EsiosHTTPError(msg)
                    continue
                raise EsiosHTTPError(msg)
            payload: dict[str, Any] = json.loads(resp.content)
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
        cache_key = self._settled_cache_key(indicator_id, path, params)
        ind: dict[str, Any] = self.raw(path, params, cache_key=cache_key).get(
            "indicator", {}
        )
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

    def _settled_cache_key(
        self, indicator_id: int | str, path: str, params: dict[str, Any]
    ) -> str | None:
        """
        Return the cache key for an indicator request, or ``None`` not to cache.

        The cache never expires, so it only holds requests whose ``end_date``
        is at least :data:`_SETTLE` in the past: the answer for a more recent
        range (or one with no end) can still grow, and caching it would serve
        that first, incomplete answer forever. A naive end date is read as UTC,
        which errs towards fetching again. An entry written before its range
        had settled (by an older version of this package) is removed, so it is
        fetched again.

        Args:
            indicator_id (int | str): Numeric ESIOS indicator id.
            path (str): The API path, e.g. ``"/indicators/44"``.
            params (dict[str, Any]): The query parameters of the request.

        Returns:
            str | None: The cache file stem, or ``None`` when the client has no
            ``cache_dir`` or the range is too recent to cache.
        """
        if not self.cache_dir:
            return None
        # The key covers the path and all query parameters (see _cache_key).
        key = _cache_key(f"ind_{indicator_id}", path, params)
        end = pd.to_datetime(str(params.get("end_date")), utc=True, errors="coerce")
        if pd.isna(end):
            _log.debug("Not cached, the request has no usable end date: %s", key)
            return None
        settled = (end + _SETTLE).timestamp()
        if time.time() < settled:
            _log.debug("Not cached, the range ended too recently: %s", key)
            return None
        cache_file = self.cache_dir / f"{key}.json"
        try:
            # lstat, not stat: a symlink at the entry name is not followed.
            info = cache_file.lstat()
        except OSError:
            return key
        # Only a regular file is removed, judged by that same lstat's time;
        # anything else is left for raw, which ignores and replaces it.
        if stat.S_ISREG(info.st_mode) and info.st_mtime < settled:
            _log.debug("Cache entry saved while recent, ignored: %s", cache_file.name)
            cache_file.unlink(missing_ok=True)
        return key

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
