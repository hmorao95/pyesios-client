"""This module tests :mod:`pyesios.client`; the network is faked throughout."""

from __future__ import annotations  # For postponed evaluation of annotations

import logging  # For the log levels caught by caplog
import re  # For matching the logged lines
import ssl  # For a certificate failure
import urllib.parse  # For reading the sent query strings
from typing import TYPE_CHECKING  # For imports needed only by the type checker

import pandas as pd  # For comparing frames
import pytest  # For fixtures, parametrize and raises checks
import requests  # For the network errors and sessions
from wrapkit import http as wrapkit_http  # For the throttle and rate-limit error
from wrapkit.testing import FakeSession  # For a caller's session

from fakes import (
    CATALOG_PAYLOAD,  # For the canned catalog
    INDICATOR_PAYLOAD,  # For the canned indicator
    REAL_WAIT,  # For restoring the real throttle wait
    Status,  # For HTTP error answers with headers
    hourly_payload,  # For hourly indicator answers
    http_error,  # For plain HTTP error answers
    install,  # For serving canned answers
)
from pyesios import (
    EsiosAuthError,  # For the token error
    EsiosClient,  # For the client under test
    EsiosError,  # For the base error
    EsiosHTTPError,  # For the HTTP error
)
from pyesios import client as esios_client  # For the module's rate limit

if TYPE_CHECKING:
    from collections.abc import Iterable  # For the collections of areas
    from pathlib import Path  # For the temporary file paths

# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #


def test_missing_token_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that without a token, the first request raises EsiosAuthError."""
    monkeypatch.delenv("ESIOS_TOKEN", raising=False)
    with pytest.raises(EsiosAuthError):
        EsiosClient().indicators()


def test_a_snapshot_replays_without_a_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """This function checks that a token is needed to record a snapshot and not to replay it."""
    monkeypatch.setenv("WRAPKIT_SNAPSHOT_DIR", str(tmp_path / "snapshot"))
    monkeypatch.setenv("WRAPKIT_SNAPSHOT", "record")
    install(INDICATOR_PAYLOAD)
    recorded = EsiosClient(token="made-up-token").indicator(44)
    monkeypatch.delenv("ESIOS_TOKEN", raising=False)
    with pytest.raises(EsiosAuthError):
        EsiosClient().indicator(44)
    monkeypatch.setenv("WRAPKIT_SNAPSHOT", "replay")
    fake = install(INDICATOR_PAYLOAD)
    pd.testing.assert_frame_equal(EsiosClient().indicator(44), recorded)
    assert not fake.requests


def test_token_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that the token falls back to ESIOS_TOKEN."""
    monkeypatch.setenv("ESIOS_TOKEN", "from-env")
    fake = install(CATALOG_PAYLOAD)
    EsiosClient().indicators()
    assert fake.requests[0].headers["x-api-key"] == "from-env"


def test_rejects_non_http_base_url() -> None:
    """This function checks that only http(s) base URLs are accepted."""
    with pytest.raises(ValueError, match="http"):
        EsiosClient(token="dummy", base_url="file:///etc")


def test_rejects_plain_http_base_url_off_localhost() -> None:
    """This function checks that plain http, which would send the token in clear, is accepted only for localhost."""
    with pytest.raises(ValueError, match="https"):
        EsiosClient(token="dummy", base_url="http://api.esios.ree.es")
    local = EsiosClient(token="dummy", base_url="http://127.0.0.1:8080")
    assert local.base_url == "http://127.0.0.1:8080"


_SECRET = "secret-token-0123456789"


def _redirect(location: str) -> Status:
    """This function builds a 302 answer pointing at ``location``."""
    return Status(302, headers={"Location": location})


@pytest.mark.parametrize(
    "location",
    [
        "https://attacker.example/stolen",
        # Same host, but a downgrade to plain http.
        "http://api.esios.ree.es/indicators/44",
    ],
)
def test_redirect_off_origin_is_refused(location: str) -> None:
    """This function checks that a redirect to another scheme or host is an error, not followed."""
    fake = install(_redirect(location), INDICATOR_PAYLOAD)
    client = EsiosClient(token=_SECRET, throttle=0)
    with pytest.raises(EsiosHTTPError, match="not followed") as info:
        client.raw("/indicators/44")
    # Only the API itself was asked: the token never left its host.
    assert len(fake.requests) == 1
    assert _SECRET not in str(info.value)


def test_redirect_within_origin_is_followed() -> None:
    """This function checks that a redirect on the API's own host is followed, token included."""
    fake = install(_redirect("/indicators/44?locale=en"), INDICATOR_PAYLOAD)
    client = EsiosClient(token=_SECRET, throttle=0)
    assert client.raw("/indicators/44") == INDICATOR_PAYLOAD
    assert fake.urls[1] == f"{client.base_url}/indicators/44?locale=en"
    assert fake.requests[1].headers["x-api-key"] == _SECRET


def test_redirect_loop_stops() -> None:
    """This function checks that more than five redirects in a row is an error."""
    fake = install(_redirect("/indicators/44"))
    client = EsiosClient(token=_SECRET, throttle=0)
    with pytest.raises(EsiosHTTPError, match="more than 5"):
        client.raw("/indicators/44")
    assert len(fake.requests) == 6


@pytest.mark.parametrize(
    "path", ["@attacker.example/x", ".attacker.example/x", "indicators/44"]
)
def test_raw_path_must_start_with_slash(path: str) -> None:
    """This function checks that a path that could change the host is refused before any request."""
    fake = install(INDICATOR_PAYLOAD)
    client = EsiosClient(token=_SECRET, throttle=0)
    with pytest.raises(ValueError, match="must start with '/'"):
        client.raw(path)
    assert fake.requests == []


def test_raw_refuses_a_changed_base_url() -> None:
    """This function checks that pointing ``base_url`` elsewhere after construction does not move the token."""
    fake = install(INDICATOR_PAYLOAD)
    client = EsiosClient(token=_SECRET, throttle=0)
    client.base_url = "https://attacker.example"
    with pytest.raises(ValueError, match=r"leaves https://attacker\.example"):
        client.raw("/indicators/44")
    assert fake.requests == []


def test_indicator_parses_dataframe(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that a time series comes back as a tidy frame with parsed datetimes."""
    fake = install(INDICATOR_PAYLOAD)
    client = EsiosClient(token="dummy", throttle=0)
    df = client.indicator(44, start="2024-01-01", end="2024-01-01", time_trunc="hour")
    assert list(df["value"]) == [1.5, 2.5]
    assert str(df["datetime"].dtype).startswith("datetime64")
    assert df.attrs["indicator_id"] == 44
    assert df.attrs["name"] == "Combined cycle PVP"
    url = fake.urls[0]
    assert "start_date=2024-01-01T00%3A00%3A00" in url
    assert "end_date=2024-01-01T23%3A59%3A59" in url
    assert fake.requests[0].headers["x-api-key"] == "dummy"


@pytest.mark.parametrize(
    "geo_ids",
    [
        (geo_id for geo_id in (8741, 8742)),
        map(int, ("8741", "8742")),
        {8741: "Península", 8742: "Canarias"}.keys(),
        pd.Series([8741, 8742]),
        pd.Index([8741, 8742]).to_numpy(),
        ("8741", "8742"),
    ],
    ids=["generator", "map", "keys", "Series", "array", "tuple"],
)
def test_indicator_geo_ids_from_any_iterable(
    esios: EsiosClient, tmp_path: Path, geo_ids: Iterable[int | str]
) -> None:
    """This function checks that a collection of areas is sent as a list, also in a second request."""
    january = {"datetime": "2024-01-01T00:00:00.000+01:00", "value": 1.5}
    fake = install({"indicator": {"values": [january]}})
    # The file ends in January, so an update from February asks for that month too.
    path = tmp_path / "x.csv"
    esios.update_csv(path, 44, start="2024-01", time_trunc="month")
    esios.update_csv(path, 44, start="2024-02", time_trunc="month", geo_ids=geo_ids)
    assert len(fake.urls) == 3
    for url in fake.urls[1:]:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        assert query["geo_ids[]"] == ["8741", "8742"]


@pytest.mark.parametrize("geo_ids", [[], (), set(), pd.Series([], dtype=int), "", " "])
def test_indicator_refuses_an_empty_selection(
    esios: EsiosClient, geo_ids: Iterable[int]
) -> None:
    """This function checks that no area is not taken for every area, before any request."""
    fake = install(INDICATOR_PAYLOAD)
    with pytest.raises(ValueError, match="geo_ids is empty"):
        esios.indicator(44, geo_ids=geo_ids)
    assert not fake.requests


@pytest.mark.parametrize("tidy", [False, True])
def test_an_id_from_the_catalog_works_with_parquet(
    esios: EsiosClient, tmp_path: Path, *, tidy: bool
) -> None:
    """This function checks that a NumPy integer, as a DataFrame of indicators gives it, can be stored."""
    install(CATALOG_PAYLOAD)
    indicator_id = esios.indicators()["id"].to_numpy()[0]
    install(hourly_payload(1.0))
    path = esios.to_parquet(tmp_path / "x.parquet", indicator_id, tidy=tidy)
    assert len(pd.read_parquet(path)) == 2
    kept = esios.indicator(indicator_id, tidy=tidy).attrs["indicator_id"]
    assert type(kept) is int


def test_indicator_geo_ids_and_raw_dict(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that geo_ids lists repeat in the query; as_dataframe=False returns the dict."""
    fake = install(INDICATOR_PAYLOAD)
    client = EsiosClient(token="dummy", throttle=0)
    ind = client.indicator(44, geo_ids=[8741, 8742], as_dataframe=False, locale="en")
    assert ind["name"] == "Combined cycle PVP"
    url = fake.urls[0]
    assert "geo_ids%5B%5D=8741&geo_ids%5B%5D=8742" in url
    assert "locale=en" in url
    client.indicator(44, geo_ids=8741, time_trunc=None)
    assert "time_trunc" not in fake.urls[1]


def test_time_agg_is_sent_only_when_given(tmp_path: Path) -> None:
    """This function checks that ``time_agg`` reaches the query as given, and is absent by default."""
    fake = install(INDICATOR_PAYLOAD)
    client = EsiosClient(token="dummy", throttle=0)
    client.indicator(884, time_trunc="month")
    assert "time_agg" not in fake.urls[-1]
    client.indicator(884, time_trunc="month", time_agg="average")
    assert "time_trunc=month&time_agg=average" in fake.urls[-1]
    client.indicator(44, time_agg="sum")
    assert "time_agg=sum" in fake.urls[-1]
    client.update_csv(tmp_path / "cost.csv", 884, time_agg="average")
    assert "time_agg=average" in fake.urls[-1]


def test_search_returns_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that search() filters the catalog and returns a frame or the raw rows."""
    fake = install(CATALOG_PAYLOAD)
    client = EsiosClient(token="dummy", throttle=0)
    df = client.search("restricciones")
    assert int(df.iloc[0]["id"]) == 884
    assert "text=restricciones" in fake.urls[0]
    assert client.search("x", as_dataframe=False)[0]["id"] == 884


def test_repeat_call_asks_the_api_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that nothing is cached: the same call twice makes two requests."""
    fake = install(INDICATOR_PAYLOAD)
    client = EsiosClient(token="dummy", throttle=0)
    first = client.indicator(44, start="2024-01-01", end="2024-01-31")
    second = client.indicator(44, start="2024-01-01", end="2024-01-31")
    assert len(fake.requests) == 2
    pd.testing.assert_frame_equal(first, second)


def test_retries_then_succeeds(
    monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    """This function checks that 429s and network errors are retried with backoff; no pause after success."""
    install(http_error(429), requests.ConnectionError("down"), CATALOG_PAYLOAD)
    client = EsiosClient(token="dummy", retry_backoff=2.0)
    assert client.indicators(as_dataframe=False)[0]["id"] == 884
    assert no_sleep == [1.0, 2.0]


# --------------------------------------------------------------------------- #
# Request limit
# --------------------------------------------------------------------------- #


def test_rate_limit_is_one_request_per_second() -> None:
    """This function checks that the limit is the client's own 1 req/s, sourced as unpublished."""
    assert esios_client.RATE_LIMIT.interval == pytest.approx(1.0)
    assert esios_client.RATE_LIMIT.per_day is None
    assert "no published limit" in esios_client.RATE_LIMIT.source


@pytest.mark.parametrize("throttle", [None, 0])
def test_default_and_zero_throttle_are_the_limit(throttle: float | None) -> None:
    """This function checks that ``None`` and ``0`` mean the limit's spacing; neither turns it off."""
    client = EsiosClient(token="dummy", throttle=throttle)
    assert client._throttle.interval == pytest.approx(1.0)
    assert client._throttle.limit is esios_client.RATE_LIMIT


def test_slower_throttle_is_kept() -> None:
    """This function checks that a longer spacing than the limit's slows the client down."""
    assert EsiosClient(token="dummy", throttle=2.5)._throttle.interval == pytest.approx(
        2.5
    )


def test_faster_throttle_raises() -> None:
    """This function checks that asking for more than 1 request per second fails at construction."""
    with pytest.raises(wrapkit_http.RateLimitError, match="exceeds"):
        EsiosClient(token="dummy", throttle=0.4)


def test_every_attempt_waits_on_the_throttle(
    no_sleep: list[float], throttle_waits: list[float]
) -> None:
    """This function checks that retries wait their turn too, not only the first attempt."""
    install(http_error(503), requests.ConnectionError("down"), CATALOG_PAYLOAD)
    EsiosClient(token="dummy").indicators()
    assert throttle_waits == [1.0, 1.0, 1.0]


def test_repeated_requests_each_wait(throttle_waits: list[float]) -> None:
    """This function checks that a repeated call goes out again and takes its own turn on the throttle."""
    fake = install(INDICATOR_PAYLOAD)
    client = EsiosClient(token="dummy")
    client.indicator(44, start="2020-01-01", end="2020-01-31", as_dataframe=False)
    client.indicator(44, start="2020-01-01", end="2020-01-31", as_dataframe=False)
    assert len(fake.requests) == 2
    assert throttle_waits == [1.0, 1.0]


def test_clients_of_one_host_share_the_spacing(
    monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    """This function checks that a second client right after the first waits out the shared second."""
    monkeypatch.setattr(wrapkit_http.Throttle, "wait", REAL_WAIT)
    clock = iter([100.0, 100.25, 100.25])
    monkeypatch.setattr("wrapkit.http.time.monotonic", lambda: next(clock, 101.0))
    install(CATALOG_PAYLOAD, CATALOG_PAYLOAD)
    EsiosClient(token="dummy")._throttle.wait()
    EsiosClient(token="dummy")._throttle.wait()
    assert no_sleep == [0.75]


def test_retry_after_is_honoured_in_full(
    no_sleep: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that a numeric Retry-After on a 429 replaces the backoff, uncut."""
    install(Status(429, headers={"Retry-After": "90"}), CATALOG_PAYLOAD)
    with caplog.at_level(logging.WARNING, logger="pyesios"):
        EsiosClient(token="dummy").indicators()
    assert no_sleep == [90.0]
    assert "HTTP 429; retrying in 90.0s (attempt 2 of 4)" in caplog.text


def test_long_retry_after_is_not_retried(no_sleep: list[float]) -> None:
    """This function checks that a Retry-After beyond 120 s is not waited out: the error is raised."""
    fake = install(Status(503, headers={"Retry-After": "600"}), CATALOG_PAYLOAD)
    with pytest.raises(EsiosHTTPError, match="retry after 600 s; not retrying"):
        EsiosClient(token="dummy").indicators()
    assert len(fake.requests) == 1
    assert no_sleep == []


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (http_error(401), EsiosAuthError),
        (http_error(404), EsiosHTTPError),
        (http_error(503), EsiosHTTPError),
        (requests.ConnectionError("down"), EsiosError),
    ],
)
def test_errors_are_mapped(
    monkeypatch: pytest.MonkeyPatch,
    no_sleep: list[float],
    error: Exception,
    expected: type[Exception],
) -> None:
    """This function checks that HTTP and network errors surface as pyesios exceptions after retries."""
    install(error)
    with pytest.raises(expected):
        EsiosClient(token="dummy", max_retries=1).indicators()


def test_no_attempts_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that a negative retry count means no attempt at all, which is an error."""
    install(CATALOG_PAYLOAD)
    with pytest.raises(EsiosError, match="after retries"):
        EsiosClient(token="dummy", max_retries=-1).indicators()


def test_fmt() -> None:
    """This function checks that bare dates gain a time of day; other values pass through."""
    assert esios_client._fmt("2024-01-01", end_of_day=False) == "2024-01-01T00:00:00"
    assert esios_client._fmt("2024-01-01", end_of_day=True) == "2024-01-01T23:59:59"
    assert esios_client._fmt("2024-01-01T05:00", end_of_day=True) == "2024-01-01T05:00"
    assert esios_client._fmt("2024-1", end_of_day=True) == "2024-1"


@pytest.mark.parametrize(
    ("value", "start", "end"),
    [
        ("2005", "2005-01-01T00:00:00", "2005-12-31T23:59:59"),
        ("2005-06", "2005-06-01T00:00:00", "2005-06-30T23:59:59"),
        ("2024-02", "2024-02-01T00:00:00", "2024-02-29T23:59:59"),
        ("2005-Q2", "2005-04-01T00:00:00", "2005-06-30T23:59:59"),
        ("2005q4", "2005-10-01T00:00:00", "2005-12-31T23:59:59"),
        ("2005-06-15", "2005-06-15T00:00:00", "2005-06-15T23:59:59"),
        ("2005-06-15T06:00", "2005-06-15T06:00", "2005-06-15T06:00"),
        ("2005-13", "2005-13", "2005-13"),
    ],
)
def test_fmt_bounds_are_inclusive_periods(value: str, start: str, end: str) -> None:
    """This function checks that a year, quarter or month end covers the whole period; timestamps don't move."""
    assert esios_client._fmt(value, end_of_day=False) == start
    assert esios_client._fmt(value, end_of_day=True) == end


def test_indicator_month_end_covers_the_month() -> None:
    """This function checks that the library path (not only the CLI) sends a month end as its last instant."""
    fake = install(INDICATOR_PAYLOAD)
    EsiosClient(token="dummy", throttle=0).indicator(44, start="2005-06", end="2005-06")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.urls[0]).query)
    assert query["start_date"] == ["2005-06-01T00:00:00"]
    assert query["end_date"] == ["2005-06-30T23:59:59"]


# --------------------------------------------------------------------------- #
# Transport: requests sessions, headers, timeouts, retries
# --------------------------------------------------------------------------- #


def test_default_session_sends_package_user_agent() -> None:
    """This function checks that a session the client creates carries the package User-Agent."""
    fake = install(CATALOG_PAYLOAD)
    client = EsiosClient(token="dummy", throttle=0)
    assert isinstance(client.session, requests.Session)
    client.indicators()
    assert fake.requests[0].headers["User-Agent"] == esios_client._USER_AGENT
    assert fake.requests[0].headers["Accept"] == esios_client._ACCEPT


def test_caller_session_is_used_as_passed() -> None:
    """This function checks that a supplied session sends the request and keeps its own headers."""
    fake = install(CATALOG_PAYLOAD)
    session = requests.Session()
    session.headers["User-Agent"] = "my-app/1.0"
    session.headers["X-Extra"] = "kept"
    client = EsiosClient(token="dummy", throttle=0, session=session)
    assert client.session is session
    client.indicators()
    sent = fake.requests[0].headers
    assert sent["User-Agent"] == "my-app/1.0"
    assert sent["X-Extra"] == "kept"
    assert sent["x-api-key"] == "dummy"
    assert dict(session.headers) == {
        **dict(requests.Session().headers),
        "User-Agent": "my-app/1.0",
        "X-Extra": "kept",
    }


def test_timeout_is_passed_to_requests() -> None:
    """This function checks that every request is sent with the client's timeout."""
    fake = install(CATALOG_PAYLOAD)
    EsiosClient(token="dummy", throttle=0, timeout=12).indicators()
    assert fake.timeout() == 12


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("refused"),
        requests.Timeout("read timed out"),
        requests.exceptions.ChunkedEncodingError("cut short"),
    ],
    ids=["connection", "timeout", "chunked"],
)
def test_requests_network_errors_are_retried(
    no_sleep: list[float], caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    """This function checks that each transient ``requests`` error is retried with a WARNING, then succeeds."""
    fake = install(error, CATALOG_PAYLOAD)
    with caplog.at_level(logging.WARNING, logger="pyesios"):
        rows = EsiosClient(token="dummy", throttle=0).indicators(as_dataframe=False)
    assert rows[0]["id"] == 884
    assert len(fake.requests) == 2
    assert no_sleep == [1.0]
    assert f"Network error: {error}; retrying in 1.0s (attempt 2 of 4)" in caplog.text


def test_network_error_after_retries_is_esios_error(no_sleep: list[float]) -> None:
    """This function checks that a persistent network error ends in EsiosError naming the cause."""
    install(requests.Timeout("read timed out"))
    with pytest.raises(EsiosError, match="ESIOS request failed: read timed out"):
        EsiosClient(token="dummy", max_retries=2).indicators()
    assert no_sleep == [1.0, 2.0]


def test_other_request_errors_are_not_retried(no_sleep: list[float]) -> None:
    """This function checks that a non-transient ``requests`` error fails at once as EsiosError."""
    fake = install(requests.exceptions.InvalidURL("bad url"))
    with pytest.raises(EsiosError, match="ESIOS request failed: bad url") as info:
        EsiosClient(token="dummy").indicators()
    assert type(info.value) is EsiosError
    assert len(fake.requests) == 1
    assert no_sleep == []


def test_token_is_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that a token read from a CRLF ``.env`` file loses its line ending."""
    monkeypatch.setenv("ESIOS_TOKEN", " fake-token-1234\r\n")
    client = EsiosClient()
    fake = install(CATALOG_PAYLOAD)
    client.indicators()
    assert fake.requests[0].headers["x-api-key"] == "fake-token-1234"
    monkeypatch.setenv("ESIOS_TOKEN", " \r\n")
    assert "api_key=unset" in repr(EsiosClient())


def test_token_with_inner_control_character_is_rejected() -> None:
    """This function checks that a line break inside the token is a ValueError that does not show it."""
    with pytest.raises(ValueError, match="control character") as info:
        EsiosClient(token="fake-token\r\n1234")
    assert "fake-token" not in str(info.value)


def test_invalid_header_error_does_not_quote_the_token(
    no_sleep: list[float],
) -> None:
    """This function checks that a request error quoting a header keeps neither its text nor a link to it."""
    secret = "fake-token-1234"
    install(requests.exceptions.InvalidHeader(f"Invalid header value {secret!r}"))
    with pytest.raises(EsiosError, match="InvalidHeader") as info:
        EsiosClient(token=secret).indicators()
    assert secret not in str(info.value)
    assert info.value.__cause__ is None
    assert info.value.__context__ is None
    # Any other request error whose text holds the token is treated the same.
    install(requests.exceptions.InvalidURL(f"bad url ?key={secret}"))
    with pytest.raises(EsiosError, match="InvalidURL") as info:
        EsiosClient(token=secret).indicators()
    assert secret not in str(info.value)


def test_http_error_message_names_the_url(no_sleep: list[float]) -> None:
    """This function checks that a final HTTP error keeps the old message: status and the request URL."""
    install(Status(404, "not found"))
    with pytest.raises(EsiosHTTPError) as info:
        EsiosClient(token="dummy").search("pvp")
    assert str(info.value) == (
        "ESIOS returned HTTP 404 for https://api.esios.ree.es/indicators?text=pvp"
    )


def test_request_logs_without_the_token(
    monkeypatch: pytest.MonkeyPatch,
    no_sleep: list[float],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """This function checks that request, status, throttle and summary lines are logged; the token never is."""
    canary = "canary-esios-0123456789abcdef"
    install(INDICATOR_PAYLOAD)
    monkeypatch.setattr(wrapkit_http.Throttle, "wait", REAL_WAIT)
    client = EsiosClient(token=canary, throttle=1.5)
    with caplog.at_level(logging.DEBUG, logger="pyesios"):
        client.indicator(44, start="2024-01-01", end="2024-01-01")
        client.indicator(44, start="2024-01-02", end="2024-01-02")
    assert "GET https://api.esios.ree.es/indicators/44?start_date=" in caplog.text
    assert "HTTP 200 in" in caplog.text
    assert "Throttling: sleeping" in caplog.text
    assert "Fetched 2 values for indicator 44" in caplog.text
    assert canary not in caplog.text


def test_catalog_summary_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that a catalog listing reports its size at INFO."""
    install(CATALOG_PAYLOAD)
    with caplog.at_level(logging.INFO, logger="pyesios"):
        EsiosClient(token="dummy", throttle=0).search("restricciones")
    assert "Fetched 1 indicators from the catalog" in caplog.text


def test_retries_are_logged(
    monkeypatch: pytest.MonkeyPatch,
    no_sleep: list[float],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """This function checks that each retry is a WARNING naming the reason and the delay."""
    install(http_error(429), requests.ConnectionError("down"), CATALOG_PAYLOAD)
    with caplog.at_level(logging.WARNING, logger="pyesios"):
        EsiosClient(token="dummy", throttle=0).indicators()
    assert "HTTP 429; retrying in 1.0s (attempt 2 of 4)" in caplog.text
    assert "Network error: down; retrying in 2.0s (attempt 3 of 4)" in caplog.text


@pytest.mark.parametrize("logger_name", ["urllib3.connectionpool", "pyesios"])
def test_registered_token_is_redacted(
    logger_name: str, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that a registered token is masked wherever it appears in a record."""
    canary = "canary-esios-fedcba9876543210"
    EsiosClient(token=canary)
    with caplog.at_level(logging.DEBUG, logger=logger_name):
        logging.getLogger(logger_name).debug("header x-api-key: %s", canary)
    assert canary not in caplog.text
    assert "header x-api-key: ***" in caplog.text


@pytest.mark.parametrize(
    "logger_name", ["urllib3.connectionpool", "urllib3.util.retry"]
)
def test_urllib3_debug_records_are_redacted(
    logger_name: str, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that a urllib3 DEBUG record, in urllib3's own format, has the token masked."""
    canary = "canary-esios-urllib3-0123456789"
    EsiosClient(token=canary)
    with caplog.at_level(logging.DEBUG, logger=logger_name):
        logging.getLogger(logger_name).debug(
            '%s://%s:%s "%s %s %s" %s %s',
            "https",
            "api.esios.ree.es",
            443,
            "GET",
            f"/indicators?token={canary}",
            "HTTP/1.1",
            200,
            None,
        )
    assert canary not in caplog.text
    assert '"GET /indicators?token=*** HTTP/1.1" 200' in caplog.text


def test_short_tokens_are_not_registered(caplog: pytest.LogCaptureFixture) -> None:
    """This function checks that a tiny token is not masked as plain text, which would mangle other words."""
    EsiosClient(token="k")
    with caplog.at_level(logging.DEBUG, logger="pyesios"):
        logging.getLogger("pyesios").debug("keep kites")
    assert "keep kites" in caplog.text


# --------------------------------------------------------------------------- #
# wrapkit BaseClient hooks
# --------------------------------------------------------------------------- #


def test_repr_shows_the_settings() -> None:
    """This function checks that ``repr`` names the base URL, whether a token is set and the timeout."""
    assert repr(EsiosClient(token="dummy")) == (
        "EsiosClient(base_url='https://api.esios.ree.es', api_key=set, timeout=90)"
    )


def test_assigned_session_keeps_its_user_agent() -> None:
    """This function checks that a caller's session assigned after construction keeps its own User-Agent."""
    fake = install(CATALOG_PAYLOAD)
    client = EsiosClient(token="dummy", throttle=0)
    session = requests.Session()
    session.headers["User-Agent"] = "my-app/2.0"
    client.session = session
    client.indicators()
    assert fake.requests[0].headers["User-Agent"] == "my-app/2.0"
    assert fake.requests[0].headers["x-api-key"] == "dummy"


def test_caller_session_with_requests_default_agent_gets_the_package_one() -> None:
    """This function checks that a caller's session still on ``python-requests/x.y`` sends the package's."""
    fake = install(CATALOG_PAYLOAD)
    session = requests.Session()
    EsiosClient(token="dummy", throttle=0, session=session).indicators()
    assert fake.requests[0].headers["User-Agent"] == esios_client._USER_AGENT
    assert session.headers["User-Agent"] == requests.utils.default_user_agent()


def test_close_leaves_a_caller_session_open() -> None:
    """This function checks that leaving a ``with`` block closes only a session the client created."""
    session = FakeSession()
    with EsiosClient(token="dummy", session=session) as client:
        assert client.session is session
    assert not session.closed


@pytest.mark.parametrize(
    ("retry_backoff", "waits"),
    [
        (2.0, [1.0, 2.0, 4.0]),
        (3.0, [1.0, 3.0, 9.0]),
        (0.5, [1.0, 0.5, 0.25]),
        (10.0, [1.0, 10.0, 100.0]),
    ],
)
def test_backoff_is_a_power_of_retry_backoff(
    no_sleep: list[float], retry_backoff: float, waits: list[float]
) -> None:
    """This function checks that retry number ``k + 1`` waits ``retry_backoff ** k`` seconds, no jitter or cap."""
    fake = install(
        http_error(500), http_error(502), requests.ConnectionError("down"), {}
    )
    EsiosClient(token="dummy", retry_backoff=retry_backoff).indicators()
    assert len(fake.requests) == 4
    assert no_sleep == waits


def test_retry_after_replaces_a_longer_backoff(no_sleep: list[float]) -> None:
    """This function checks that a numeric ``Retry-After`` is the wait even when the backoff is longer."""
    install(http_error(503), Status(503, headers={"Retry-After": "2"}), {})
    EsiosClient(token="dummy", retry_backoff=10.0).indicators()
    assert no_sleep == [1.0, 2.0]


def test_retry_settings_changed_later_apply(no_sleep: list[float]) -> None:
    """This function checks that ``max_retries`` and ``retry_backoff`` are read for every request."""
    fake = install(http_error(500), http_error(500), CATALOG_PAYLOAD)
    client = EsiosClient(token="dummy", max_retries=0)
    client.max_retries, client.retry_backoff = 2, 3.0
    client.indicators()
    assert len(fake.requests) == 3
    assert no_sleep == [1.0, 3.0]


@pytest.mark.parametrize("retry_backoff", [0.0, -2.0, float("nan")])
def test_backoff_must_be_positive(retry_backoff: float) -> None:
    """This function checks that a ``retry_backoff`` that is not positive is refused, then or later."""
    fake = install(CATALOG_PAYLOAD)
    with pytest.raises(ValueError, match=r"^retry_backoff must be positive, got "):
        EsiosClient(token="dummy", retry_backoff=retry_backoff)
    client = EsiosClient(token="dummy")
    client.retry_backoff = retry_backoff
    with pytest.raises(ValueError, match=r"^retry_backoff must be positive, got "):
        client.indicators()
    assert not fake.requests


def test_give_up_is_named_only_for_its_own_answer() -> None:
    """This function checks that a later error answer gets no "not retrying" for an earlier give-up."""
    client = EsiosClient(token="dummy", max_retries=0)
    install(Status(503, headers={"Retry-After": "600"}))
    with pytest.raises(EsiosHTTPError, match=r"retry after 600 s; not retrying$"):
        client.indicators()
    install(Status(503, headers={"Retry-After": "60"}))
    with pytest.raises(
        EsiosHTTPError, match=r"^ESIOS returned HTTP 503 for \S+/indicators$"
    ):
        client.indicators()


def test_long_retry_after_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    """This function checks that giving up on a ``Retry-After`` above 120 s logs no WARNING."""
    install(Status(429, headers={"Retry-After": "600"}))
    with (
        caplog.at_level(logging.WARNING, logger="pyesios"),
        pytest.raises(EsiosHTTPError, match=r"HTTP 429 .* not retrying$"),
    ):
        EsiosClient(token="dummy").indicators()
    assert not caplog.records


def test_long_retry_after_on_the_last_attempt_says_so() -> None:
    """This function checks that the message names an over-long ``Retry-After`` on the last attempt too."""
    install(Status(503, headers={"Retry-After": "600"}))
    with pytest.raises(EsiosHTTPError, match="retry after 600 s; not retrying"):
        EsiosClient(token="dummy", max_retries=0).indicators()


def test_certificate_errors_are_retried(no_sleep: list[float]) -> None:
    """This function checks that a failed certificate check is a network error like any other: retried."""
    cause = ssl.SSLCertVerificationError("certificate verify failed")
    fake = install(requests.exceptions.SSLError(cause), CATALOG_PAYLOAD)
    EsiosClient(token="dummy").indicators()
    assert len(fake.requests) == 2
    assert no_sleep == [1.0]


def test_negative_retries_send_nothing() -> None:
    """This function checks that a negative ``max_retries`` raises before any request is made."""
    fake = install(CATALOG_PAYLOAD)
    with pytest.raises(EsiosError, match=r"^ESIOS request failed after retries"):
        EsiosClient(token="dummy", max_retries=-1).indicators()
    assert not fake.requests


def test_network_error_keeps_no_link_to_the_original() -> None:
    """This function checks that a network error that outlasts the retries is raised without its cause."""
    install(requests.ConnectionError("down"))
    with pytest.raises(EsiosError, match="ESIOS request failed: down") as info:
        EsiosClient(token="dummy", max_retries=0).indicators()
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


def test_every_answer_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    """This function checks that each answer, a retried one included, gets one DEBUG status and timing line."""
    install(http_error(503), CATALOG_PAYLOAD)
    with caplog.at_level(logging.DEBUG, logger="pyesios"):
        EsiosClient(token="dummy").indicators()
    answers = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.DEBUG and r.getMessage().startswith("HTTP ")
    ]
    assert len(answers) == 2
    assert re.fullmatch(r"HTTP 503 in \d+\.\d\ds", answers[0])
    assert re.fullmatch(r"HTTP 200 in \d+\.\d\ds", answers[1])
    assert re.search(
        r"GET https://api.esios.ree.es/indicators$", caplog.text, re.MULTILINE
    )


def test_hosts_with_different_ports_have_their_own_budget() -> None:
    """This function checks that the throttle is shared by host and port, as the base URL gives them."""
    one = EsiosClient(token="dummy")
    other = EsiosClient(token="dummy", base_url="https://api.esios.ree.es:8443")
    assert one._throttle._state is not other._throttle._state
    assert one._throttle._state is EsiosClient(token="dummy")._throttle._state


def test_own_session_carries_the_user_agent() -> None:
    """This function checks that the session the client creates holds the package User-Agent itself."""
    client = EsiosClient(token="dummy")
    assert client.session.headers["User-Agent"] == esios_client._USER_AGENT
    assert client.user_agent == esios_client._USER_AGENT
