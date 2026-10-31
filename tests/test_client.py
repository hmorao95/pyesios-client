"""
Unit tests for :mod:`pyesios`.

The tests never touch the network: ``urllib.request.urlopen`` is replaced by a
fake that returns canned JSON or raises the errors ESIOS would. One smoke test
against the real API is marked ``live`` and deselected by default.
"""

from __future__ import annotations

import io
import json
import logging
import os
import runpy
import sys
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING, Any

import colorlog
import fire
import pandas as pd
import pytest

import pyesios
from pyesios import EsiosAuthError, EsiosClient, EsiosError, EsiosHTTPError
from pyesios import cli as esios_cli
from pyesios import client as esios_client
from pyesios._frames import finish_tidy  # ruff: ignore[import-private-name] - tests exercise the helper directly

if TYPE_CHECKING:
    from collections.abc import Iterator

ROOT = Path(__file__).resolve().parents[1]

INDICATOR_PAYLOAD: dict[str, Any] = {
    "indicator": {
        "name": "Combined cycle PVP",
        "values": [
            {"datetime": "2024-01-01T00:00:00.000+01:00", "value": 1.5, "geo_id": 8741},
            {"datetime": "2024-01-01T01:00:00.000+01:00", "value": 2.5, "geo_id": 8741},
        ],
    }
}
CATALOG_PAYLOAD: dict[str, Any] = {
    "indicators": [{"id": 884, "name": "Restricciones técnicas PBF", "short_name": "x"}]
}


# --------------------------------------------------------------------------- #
# A fake urlopen
# --------------------------------------------------------------------------- #


class FakeUrlopen:
    """
    Stand-in for ``urllib.request.urlopen`` that records each request.

    Each call pops the next item from ``responses``: a dict is returned as a JSON
    body, an exception is raised.
    """

    def __init__(self, *responses: dict[str, Any] | Exception) -> None:
        """Queue the responses to hand out, in order."""
        self.responses = list(responses)
        self.requests: list[urllib.request.Request] = []

    def __call__(
        self, req: urllib.request.Request, timeout: float | None = None
    ) -> io.BytesIO:
        """Record the request and return or raise the next response."""
        self.requests.append(req)
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        # io.BytesIO is already a context manager, as urlopen's response is.
        return io.BytesIO(json.dumps(item).encode("utf-8"))


def _http_error(code: int) -> urllib.error.HTTPError:
    """Build an HTTPError with the given status code."""
    return urllib.error.HTTPError("https://x", code, "err", Message(), None)


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record sleeps instead of sleeping."""
    slept: list[float] = []
    monkeypatch.setattr("pyesios.client.time.sleep", slept.append)
    return slept


def _install(
    monkeypatch: pytest.MonkeyPatch, *responses: dict[str, Any] | Exception
) -> FakeUrlopen:
    """Install a fake urlopen and return it."""
    fake = FakeUrlopen(*responses)
    monkeypatch.setattr("urllib.request.urlopen", fake)
    return fake


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #


def test_missing_token_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a token, the first request raises EsiosAuthError."""
    monkeypatch.delenv("ESIOS_TOKEN", raising=False)
    with pytest.raises(EsiosAuthError):
        EsiosClient().indicators()


def test_token_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The token falls back to ESIOS_TOKEN."""
    monkeypatch.setenv("ESIOS_TOKEN", "from-env")
    assert EsiosClient()._token == "from-env"


def test_rejects_non_http_base_url() -> None:
    """Only http(s) base URLs are accepted."""
    with pytest.raises(ValueError, match="http"):
        EsiosClient(token="dummy", base_url="file:///etc")


def test_indicator_parses_dataframe(monkeypatch: pytest.MonkeyPatch) -> None:
    """A time series comes back as a tidy frame with parsed datetimes."""
    fake = _install(monkeypatch, INDICATOR_PAYLOAD)
    client = EsiosClient(token="dummy", throttle=0)
    df = client.indicator(44, start="2024-01-01", end="2024-01-01", time_trunc="hour")
    assert list(df["value"]) == [1.5, 2.5]
    assert str(df["datetime"].dtype).startswith("datetime64")
    assert df.attrs["indicator_id"] == 44
    assert df.attrs["name"] == "Combined cycle PVP"
    url = fake.requests[0].full_url
    assert "start_date=2024-01-01T00%3A00%3A00" in url
    assert "end_date=2024-01-01T23%3A59%3A59" in url
    assert fake.requests[0].get_header("X-api-key") == "dummy"


def test_indicator_geo_ids_and_raw_dict(monkeypatch: pytest.MonkeyPatch) -> None:
    """geo_ids lists repeat in the query; as_dataframe=False returns the dict."""
    fake = _install(monkeypatch, INDICATOR_PAYLOAD)
    client = EsiosClient(token="dummy", throttle=0)
    ind = client.indicator(44, geo_ids=[8741, 8742], as_dataframe=False, locale="en")
    assert ind["name"] == "Combined cycle PVP"
    url = fake.requests[0].full_url
    assert "geo_ids%5B%5D=8741&geo_ids%5B%5D=8742" in url
    assert "locale=en" in url
    client.indicator(44, geo_ids=8741, time_trunc=None)
    assert "time_trunc" not in fake.requests[1].full_url


def test_search_returns_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """search() filters the catalog and returns a frame or the raw rows."""
    fake = _install(monkeypatch, CATALOG_PAYLOAD)
    client = EsiosClient(token="dummy", throttle=0)
    df = client.search("restricciones")
    assert int(df.iloc[0]["id"]) == 884
    assert "text=restricciones" in fake.requests[0].full_url
    assert client.search("x", as_dataframe=False)[0]["id"] == 884


def test_cache_round_trip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A cached response is read from disk instead of the network."""
    fake = _install(monkeypatch, INDICATOR_PAYLOAD)
    client = EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path)
    first = client.indicator(44, start="2024-01-01", end="2024-01-31")
    second = client.indicator(44, start="2024-01-01", end="2024-01-31")
    assert len(fake.requests) == 1
    [cached] = tmp_path.glob("*.json")
    assert cached.name.startswith("v2_ind_44_")
    pd.testing.assert_frame_equal(first, second)


def _named(name: str) -> dict[str, Any]:
    """Build an indicator payload whose ``name`` identifies the response."""
    return {"indicator": {"name": name, "values": [{"value": 1.0}]}}


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"geo_ids": 8741}, {"geo_ids": 8742}),
        ({"geo_ids": [8741]}, {"geo_ids": [8741, 8742]}),
        ({}, {"geo_ids": 8741}),
        ({}, {"locale": "en"}),
        ({"locale": "es"}, {"locale": "en"}),
        ({"time_trunc": "hour"}, {"time_trunc": "day"}),
        ({"start": "2024-01-01T00:00:00"}, {"start": "2024-01-01T12:00:00"}),
    ],
)
def test_cache_misses_when_any_param_differs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    first: dict[str, Any],
    second: dict[str, Any],
) -> None:
    """Requests differing only in geo_ids or another parameter do not collide."""
    fake = _install(monkeypatch, _named("first"), _named("second"))
    client = EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path)
    base: dict[str, Any] = {"start": "2024-01-01", "end": "2024-01-31"}
    one = client.indicator(44, as_dataframe=False, **{**base, **first})
    two = client.indicator(44, as_dataframe=False, **{**base, **second})
    assert (one["name"], two["name"]) == ("first", "second")
    assert len(fake.requests) == 2
    assert len(list(tmp_path.glob("*.json"))) == 2


def test_cache_key_ignores_param_and_list_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Equivalent requests share an entry whatever the param or list order."""
    fake = _install(monkeypatch, _named("first"), _named("second"))
    client = EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path)
    one = client.indicator(
        44, geo_ids=[8741, 8742], locale="en", tz="UTC", as_dataframe=False
    )
    two = client.indicator(
        44, tz="UTC", geo_ids=(8742, 8741), locale="en", as_dataframe=False
    )
    three = client.indicator(
        44, geo_ids={"8742", "8741"}, tz="UTC", locale="en", as_dataframe=False
    )
    assert one["name"] == two["name"] == three["name"] == "first"
    assert len(fake.requests) == 1
    # A scalar is sent exactly like a one-element list, so it shares the entry.
    client.indicator(44, geo_ids=8741, as_dataframe=False)
    client.indicator(44, geo_ids=[8741], as_dataframe=False)
    assert len(fake.requests) == 2


def test_cache_key_never_contains_the_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Neither the cache filename nor its content includes the token."""
    token = "s3cr3t-token-value-that-must-not-leak"
    _install(monkeypatch, INDICATOR_PAYLOAD)
    client = EsiosClient(token=token, throttle=0, cache_dir=tmp_path)
    client.indicator(44, start="2024-01-01", geo_ids=8741, locale="en")
    [cached] = tmp_path.glob("*.json")
    assert token not in cached.name
    assert token not in cached.read_text(encoding="utf-8")
    # The key depends only on path and params, so another token reuses it.
    other = EsiosClient(token="another-token-entirely", throttle=0, cache_dir=tmp_path)
    other.indicator(44, start="2024-01-01", geo_ids=8741, locale="en")
    assert list(tmp_path.glob("*.json")) == [cached]


def test_old_cache_entries_are_not_served(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A file under the pre-fix key scheme is ignored, not returned."""
    stale = tmp_path / "ind_44_2024-01-01_2024-01-31_hour.json"
    stale.write_text(json.dumps(_named("stale")), encoding="utf-8")
    fake = _install(monkeypatch, _named("fresh"))
    client = EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path)
    ind = client.indicator(44, start="2024-01-01", end="2024-01-31", as_dataframe=False)
    assert ind["name"] == "fresh"
    assert len(fake.requests) == 1


def test_retries_then_succeeds(
    monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    """429s and network errors are retried with backoff; success throttles."""
    _install(
        monkeypatch, _http_error(429), urllib.error.URLError("down"), CATALOG_PAYLOAD
    )
    client = EsiosClient(token="dummy", throttle=0.1, retry_backoff=2.0)
    assert client.indicators(as_dataframe=False)[0]["id"] == 884
    assert no_sleep == [1.0, 2.0, 0.1]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (_http_error(401), EsiosAuthError),
        (_http_error(404), EsiosHTTPError),
        (_http_error(503), EsiosHTTPError),
        (urllib.error.URLError("down"), EsiosError),
    ],
)
def test_errors_are_mapped(
    monkeypatch: pytest.MonkeyPatch,
    no_sleep: list[float],
    error: Exception,
    expected: type[Exception],
) -> None:
    """HTTP and network errors surface as pyesios exceptions after retries."""
    _install(monkeypatch, error)
    with pytest.raises(expected):
        EsiosClient(token="dummy", max_retries=1).indicators()


def test_no_attempts_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A negative retry count means no attempt at all, which is an error."""
    _install(monkeypatch, CATALOG_PAYLOAD)
    with pytest.raises(EsiosError, match="after retries"):
        EsiosClient(token="dummy", max_retries=-1).indicators()


def test_fmt() -> None:
    """Bare dates gain a time of day; other values pass through."""
    assert esios_client._fmt("2024-01-01", end_of_day=False) == "2024-01-01T00:00:00"
    assert esios_client._fmt("2024-01-01", end_of_day=True) == "2024-01-01T23:59:59"
    assert esios_client._fmt("2024-01-01T05:00", end_of_day=True) == "2024-01-01T05:00"
    assert esios_client._fmt("2024-01", end_of_day=True) == "2024-01"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> esios_cli._Cli:
    """Return the CLI facade over a stubbed client, run inside tmp_path."""
    monkeypatch.chdir(tmp_path)
    facade = esios_cli._Cli()
    facade._client = EsiosClient(token="dummy", throttle=0)
    return facade


def test_cli_catalog(cli: esios_cli._Cli, monkeypatch: pytest.MonkeyPatch) -> None:
    """Catalog commands render id and name."""
    _install(monkeypatch, CATALOG_PAYLOAD)
    for command in (["indicators"], ["search", "restricciones"]):
        text = fire.Fire(cli, command=command)
        assert "884" in text
        assert "short_name" not in text
    _install(monkeypatch, {"indicators": [{"other": 1}]})
    assert "other" in fire.Fire(cli, command=["indicators"])


def test_cli_indicator_and_raw(
    cli: esios_cli._Cli, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The indicator command prints or writes CSV/JSON; raw prints JSON."""
    _install(monkeypatch, INDICATOR_PAYLOAD)
    assert "1.5" in fire.Fire(cli, command=["indicator", "44", "--start", "2024-01-01"])
    assert (
        fire.Fire(cli, command=["indicator", "44", "--out", "a.csv"])
        == f"Wrote 2 rows -> {Path('outputs') / 'a.csv'}"
    )
    assert len(pd.read_csv(tmp_path / "outputs" / "a.csv")) == 2
    target = tmp_path / "sub" / "a.json"
    target.parent.mkdir()
    fire.Fire(cli, command=["indicator", "44", "--out", str(target)])
    assert json.loads(target.read_text("utf-8"))[1]["value"] == pytest.approx(2.5)
    assert (
        json.loads(fire.Fire(cli, command=["raw", "/indicators/44"]))["indicator"][
            "name"
        ]
        == "Combined cycle PVP"
    )


def test_cli_indicator_bare_year(
    cli: esios_cli._Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fire turns ``--start 2023`` into an int; it is read as the whole year."""
    fake = _install(monkeypatch, INDICATOR_PAYLOAD)
    fire.Fire(cli, command=["indicator", "44", "--start", "2023", "--end", "2023"])
    query = urllib.parse.parse_qs(
        urllib.parse.urlsplit(fake.requests[-1].full_url).query
    )
    assert query["start_date"] == ["2023-01-01T00:00:00"]
    assert query["end_date"] == ["2023-12-31T23:59:59"]


@pytest.mark.parametrize("value", ["20240101", "202401"])
def test_cli_indicator_rejects_other_digit_dates(
    cli: esios_cli._Cli, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Digits-only dates other than a year fail before any request is sent."""
    fake = _install(monkeypatch, INDICATOR_PAYLOAD)
    with pytest.raises(ValueError, match="start must be YYYY-MM-DD"):
        fire.Fire(cli, command=["indicator", "44", "--start", value])
    assert fake.requests == []


def test_main_reports_bad_date_briefly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``main`` turns a digits-only non-year date into a one-line error."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ESIOS_TOKEN", "dummy")
    fake = _install(monkeypatch, INDICATOR_PAYLOAD)
    monkeypatch.setattr(
        sys, "argv", ["pyesios", "indicator", "44", "--end", "20240131"]
    )
    with pytest.raises(SystemExit) as info:
        esios_cli.main()
    assert info.value.code == 1
    err = capsys.readouterr().err
    assert err.startswith("Error: end must be YYYY-MM-DD")
    assert "Traceback" not in err
    assert fake.requests == []


def test_cli_init_reads_cache_dir(tmp_path: Path) -> None:
    """The facade passes --cache_dir to the client."""
    facade = esios_cli._Cli(cache_dir=str(tmp_path / "c"))
    assert facade._client.cache_dir == tmp_path / "c"


def test_main_turns_errors_into_exit_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Expected errors print one line and exit with code 1."""

    def boom(*_a: Any, **_k: Any) -> None:
        msg = "no token"
        raise EsiosAuthError(msg)

    monkeypatch.setattr(fire, "Fire", boom)
    with pytest.raises(SystemExit) as exc:
        esios_cli.main()
    assert exc.value.code == 1
    assert "Error: no token" in capsys.readouterr().err


def test_python_dash_m_runs_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """``python -m pyesios`` delegates to the Fire CLI."""
    calls: list[str] = []
    monkeypatch.setattr(fire, "Fire", lambda *_a, **k: calls.append(k["name"]))
    runpy.run_module("pyesios", run_name="__main__")
    assert calls == ["pyesios"]


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _reset_package_logger() -> Iterator[None]:
    """Undo any CLI logging setup a test made, so tests stay independent."""
    yield
    log = logging.getLogger("pyesios")
    for handler in list(log.handlers):
        if getattr(handler, esios_cli._CLI_HANDLER_FLAG, False):
            log.removeHandler(handler)
            handler.close()
    log.setLevel(logging.NOTSET)


def test_request_logs_without_the_token(
    monkeypatch: pytest.MonkeyPatch,
    no_sleep: list[float],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Request, status, throttle and summary lines are logged; the token never is."""
    canary = "canary-esios-0123456789abcdef"
    _install(monkeypatch, INDICATOR_PAYLOAD)
    client = EsiosClient(token=canary, throttle=0.4)
    with caplog.at_level(logging.DEBUG, logger="pyesios"):
        client.indicator(44, start="2024-01-01", end="2024-01-01")
    assert "GET https://api.esios.ree.es/indicators/44?start_date=" in caplog.text
    assert "HTTP 200 in" in caplog.text
    assert "Throttling: sleeping 0.400s" in caplog.text
    assert "Fetched 2 values for indicator 44" in caplog.text
    assert canary not in caplog.text


def test_catalog_summary_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A catalog listing reports its size at INFO."""
    _install(monkeypatch, CATALOG_PAYLOAD)
    with caplog.at_level(logging.INFO, logger="pyesios"):
        EsiosClient(token="dummy", throttle=0).search("restricciones")
    assert "Fetched 1 indicators from the catalog" in caplog.text


def test_cache_hit_is_logged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A response served from the disk cache says so at DEBUG."""
    _install(monkeypatch, INDICATOR_PAYLOAD)
    client = EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path)
    client.indicator(44, start="2024-01-01", end="2024-01-31")
    with caplog.at_level(logging.DEBUG, logger="pyesios"):
        client.indicator(44, start="2024-01-01", end="2024-01-31")
    [cached] = tmp_path.glob("*.json")
    assert f"Cache hit: {cached.name}" in caplog.text


def test_retries_are_logged(
    monkeypatch: pytest.MonkeyPatch,
    no_sleep: list[float],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Each retry is a WARNING naming the reason and the delay."""
    _install(
        monkeypatch, _http_error(429), urllib.error.URLError("down"), CATALOG_PAYLOAD
    )
    with caplog.at_level(logging.WARNING, logger="pyesios"):
        EsiosClient(token="dummy", throttle=0).indicators()
    assert "HTTP 429; retrying in 1.0s (attempt 2 of 4)" in caplog.text
    assert "Network error: down; retrying in 2.0s (attempt 3 of 4)" in caplog.text


@pytest.mark.parametrize("logger_name", ["urllib3.connectionpool", "pyesios"])
def test_registered_token_is_redacted(
    logger_name: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A registered token is masked wherever it appears in a record."""
    canary = "canary-esios-fedcba9876543210"
    EsiosClient(token=canary)
    with caplog.at_level(logging.DEBUG, logger=logger_name):
        logging.getLogger(logger_name).debug("header x-api-key: %s", canary)
    assert canary not in caplog.text
    assert "header x-api-key: ***" in caplog.text


def test_short_tokens_are_not_registered() -> None:
    """A tiny token is not masked as plain text, which would mangle other words."""
    EsiosClient(token="k")
    assert "k" not in esios_client._REDACT_FILTER.secrets


def test_cli_write_is_logged(
    cli: esios_cli._Cli,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Writing an extract is reported at INFO."""
    _install(monkeypatch, INDICATOR_PAYLOAD)
    with caplog.at_level(logging.INFO, logger="pyesios"):
        fire.Fire(cli, command=["indicator", "44", "--out", "a.csv"])
    assert f"Wrote 2 rows to {Path('outputs') / 'a.csv'}" in caplog.text


def test_configure_logging_rejects_unknown_level() -> None:
    """A misspelled level is a clear error, not a silent default."""
    with pytest.raises(ValueError, match="log_level must be one of"):
        esios_cli._configure_logging("loud")


def test_configure_logging_does_not_stack_handlers() -> None:
    """Reconfiguring replaces the CLI handlers instead of adding more."""
    esios_cli._configure_logging("INFO")
    esios_cli._configure_logging("DEBUG")
    log = logging.getLogger("pyesios")
    ours = [h for h in log.handlers if getattr(h, esios_cli._CLI_HANDLER_FLAG, False)]
    assert len(ours) == 1
    assert log.level == logging.DEBUG


def test_configure_logging_console_goes_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Console log lines go to stderr so stdout stays pipeable."""
    esios_cli._configure_logging("INFO")
    logging.getLogger("pyesios").info("hello from the log")
    captured = capsys.readouterr()
    assert "hello from the log" in captured.err
    assert "hello from the log" not in captured.out


def test_configure_logging_file_gets_debug(tmp_path: Path) -> None:
    """The log file records DEBUG lines even when the console is quieter."""
    log_file = tmp_path / "run.log"
    esios_cli._configure_logging("WARNING", str(log_file))
    logging.getLogger("pyesios").debug("detail for the file")
    text = log_file.read_text(encoding="utf-8")
    assert "pyesios - DEBUG - detail for the file" in text


@pytest.mark.parametrize(
    "command",
    [
        ["--log-level", "info", "indicators"],
        ["indicators", "--log-level", "info"],
    ],
)
def test_cli_log_level_flag(
    command: list[str],
    monkeypatch: pytest.MonkeyPatch,
    no_sleep: list[float],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--log-level works before or after the subcommand."""
    monkeypatch.setenv("ESIOS_TOKEN", "dummy")
    _install(monkeypatch, CATALOG_PAYLOAD)
    out = fire.Fire(esios_cli._Cli, command=command)
    assert "884" in out
    assert logging.getLogger("pyesios").level == logging.INFO
    captured = capsys.readouterr()
    assert "Fetched 1 indicators" in captured.err
    assert "Fetched 1 indicators" not in captured.out


def test_cli_bare_log_file_goes_to_outputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A bare --log-file name is written into ``outputs/``."""
    monkeypatch.chdir(tmp_path)
    esios_cli._Cli(log_file="run.log")
    logging.getLogger("pyesios").debug("into the file")
    assert "into the file" in (tmp_path / "outputs" / "run.log").read_text("utf-8")


def _raise_kaboom() -> None:
    """Raise an error, so a test can log a real traceback."""
    msg = "kaboom"
    raise RuntimeError(msg)


def test_log_file_traceback_has_no_color(tmp_path: Path) -> None:
    """A traceback colored on the console is written plain to the log file."""
    log_file = tmp_path / "run.log"
    esios_cli._configure_logging("DEBUG", str(log_file))
    log = logging.getLogger("pyesios")
    for handler in log.handlers:
        if isinstance(handler.formatter, colorlog.ColoredFormatter):
            handler.formatter.force_color = True
    try:
        _raise_kaboom()
    except RuntimeError as exc:
        log.debug("Command failed", exc_info=exc)
    text = log_file.read_text(encoding="utf-8")
    assert "RuntimeError: kaboom" in text
    assert "\x1b[" not in text


def test_main_writes_traceback_to_log_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """On an expected error the log file keeps the full traceback."""
    log_file = tmp_path / "esios.log"
    monkeypatch.setattr(
        sys, "argv", ["pyesios", "--log-file", str(log_file), "indicators"]
    )
    monkeypatch.delenv("ESIOS_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        esios_cli.main()
    text = log_file.read_text(encoding="utf-8")
    assert "Command failed" in text
    assert "Traceback" in text


# --------------------------------------------------------------------------- #
# Metadata
# --------------------------------------------------------------------------- #


def test_version_matches_citation_and_readme() -> None:
    """pyproject, CITATION.cff, the README citation and __version__ agree."""
    pyproject = (ROOT / "pyproject.toml").read_text("utf-8")
    # tomllib is 3.11+; the first `version = "..."` line is the project's.
    version = pyproject.split('version = "', 1)[1].split('"', 1)[0]
    assert f'version: "{version}"' in (ROOT / "CITATION.cff").read_text("utf-8")
    assert f"(version {version})" in (ROOT / "README.md").read_text("utf-8")
    assert pyesios.__version__ == version


# --------------------------------------------------------------------------- #
# Live smoke test (opt in with -m live; needs ESIOS_TOKEN)
# --------------------------------------------------------------------------- #


@pytest.mark.live
def test_live_day_ahead_restriction_cost() -> None:
    """Indicator 884 returns daily values for January 2024."""
    if not os.environ.get("ESIOS_TOKEN"):
        pytest.skip("ESIOS_TOKEN is not set")
    frame = EsiosClient().indicator(
        884, start="2024-01-01", end="2024-01-31", time_trunc="day"
    )
    assert not frame.empty


# --------------------------------------------------------------------------- #
# Tidy, polars, parquet and incremental updates
# --------------------------------------------------------------------------- #


def _payload(*values: float, geo_name: str | None = "Península") -> dict[str, Any]:
    """An hourly indicator payload with one value per hour from 2024-01-01."""
    rows: list[dict[str, Any]] = []
    for hour, value in enumerate(values):
        for geo_id in (8742, 8741):
            row: dict[str, Any] = {
                "datetime": f"2024-01-01T{hour:02d}:00:00.000+01:00",
                "value": value + (0 if geo_id == 8741 else 100),
                "geo_id": geo_id,
            }
            if geo_name is not None:
                row["geo_name"] = geo_name if geo_id == 8741 else "Canarias"
            rows.append(row)
    return {
        "indicator": {
            "name": "Combined cycle PVP",
            "magnitud": [{"name": "€/MWh", "id": 23}],
            "values": rows,
        }
    }


@pytest.fixture
def esios() -> EsiosClient:
    """A client with a dummy token, no cache and no throttle."""
    return EsiosClient(token="dummy", throttle=0)


def test_indicator_default_output_unchanged(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """Without the switches the raw value columns come back as before."""
    _install(monkeypatch, INDICATOR_PAYLOAD)
    frame = esios.indicator(44)
    assert list(frame.columns) == ["datetime", "value", "geo_id"]


def test_indicator_tidy_hourly_is_utc(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """Hourly tidy dates are UTC and tz-naive; rows sort by dimensions, date."""
    _install(monkeypatch, _payload(1.0, 2.0))
    frame = esios.indicator(44, tidy=True)
    assert list(frame.columns) == [
        "date",
        "indicator_id",
        "geo_id",
        "geo_name",
        "value",
        "unit",
    ]
    assert frame["date"].dtype == "datetime64[ns]"
    for dim in ("indicator_id", "geo_id", "geo_name"):
        assert frame[dim].dtype == "string"
    assert frame["value"].dtype == "float64"
    assert isinstance(frame["unit"].dtype, pd.StringDtype)
    assert list(frame["geo_id"]) == ["8741", "8741", "8742", "8742"]
    assert frame["date"].iloc[0] == pd.Timestamp("2023-12-31 23:00")
    assert set(frame["indicator_id"]) == {"44"}
    assert set(frame["unit"]) == {"€/MWh"}


def test_indicator_tidy_daily_keeps_local_calendar_date(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """Daily and longer periods are dated on their local start, not UTC."""
    payload = {
        "indicator": {
            "values": [
                {"datetime": "2024-07-01T00:00:00.000+02:00", "value": "x"},
                {"datetime": "2024-06-01T00:00:00.000+02:00", "value": 3},
            ]
        }
    }
    _install(monkeypatch, payload)
    frame = esios.indicator(884, time_trunc="month", tidy=True)
    assert list(frame["date"]) == [
        pd.Timestamp("2024-06-01"),
        pd.Timestamp("2024-07-01"),
    ]
    assert pd.isna(frame["value"].iloc[1])
    assert frame["unit"].isna().all()
    assert frame["geo_id"].isna().all()


def test_indicator_tidy_empty(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """An indicator without values gives an empty frame with the tidy columns."""
    _install(monkeypatch, {"indicator": {"values": []}})
    frame = esios.indicator(1, tidy=True)
    assert frame.empty
    assert frame.columns[0] == "date"


def test_tidy_integer_codes_with_gaps() -> None:
    """Float-typed integer codes (gaps make pandas use floats) keep their text."""
    frame = pd.DataFrame(
        {"date": ["2024-01-01"] * 2, "g": [8741.0, None], "value": [1, 2], "unit": None}
    )
    assert list(finish_tidy(frame, ["g"])["g"].fillna("NA")) == ["8741", "NA"]


def test_indicator_switches_need_a_dataframe(esios: EsiosClient) -> None:
    """tidy/as_polars with as_dataframe=False is an error, before any request."""
    with pytest.raises(ValueError, match="as_dataframe=True"):
        esios.indicator(44, as_dataframe=False, tidy=True)


def test_indicator_as_polars(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """as_polars returns polars frames in both shapes."""
    pl = pytest.importorskip("polars")
    _install(monkeypatch, _payload(1.0))
    default = esios.indicator(44, as_polars=True)
    assert isinstance(default, pl.DataFrame)
    assert "datetime" in default.columns
    tidy = esios.indicator(44, tidy=True, as_polars=True)
    assert tidy.columns == [
        "date",
        "indicator_id",
        "geo_id",
        "geo_name",
        "value",
        "unit",
    ]


def test_indicator_as_polars_missing(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """Without polars, the ImportError names the extra to install."""
    _install(monkeypatch, _payload(1.0))
    monkeypatch.setitem(sys.modules, "polars", None)
    with pytest.raises(ImportError, match=r'pip install "esios-api\[polars\]"'):
        esios.indicator(44, as_polars=True)


@pytest.mark.parametrize("tidy", [False, True])
def test_to_parquet_round_trip(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path, *, tidy: bool
) -> None:
    """The Parquet file reads back equal to the fetched frame."""
    _install(monkeypatch, _payload(1.0, 2.0))
    path = esios.to_parquet(tmp_path / "x.parquet", 44, tidy=tidy)
    expected = esios._frame(44, tidy=tidy)
    pd.testing.assert_frame_equal(pd.read_parquet(path), expected)


def test_frame_rejects_non_pandas(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """The file methods need a pandas frame."""
    _install(monkeypatch, _payload(1.0))
    with pytest.raises(TypeError, match="not supported"):
        esios.to_parquet("never.parquet", 44, as_polars=True)


@pytest.mark.parametrize("tidy", [False, True])
def test_update_csv_cycle(
    monkeypatch: pytest.MonkeyPatch,
    esios: EsiosClient,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    *,
    tidy: bool,
) -> None:
    """First run, idempotent rerun, a revision plus a new hour, kept history."""
    caplog.set_level(logging.INFO, logger="pyesios")
    path = tmp_path / "ind.csv"
    _install(monkeypatch, _payload(1.0, 2.0))
    assert len(esios.update_csv(path, 44, tidy=tidy)) == 4
    assert f"Created {path} with 4 rows" in caplog.text

    before = path.read_bytes()
    assert esios.update_csv(path, 44, tidy=tidy).empty
    assert path.read_bytes() == before
    assert "is already up to date" in caplog.text

    _install(monkeypatch, _payload(1.0, 2.5, 3.0))
    changed = esios.update_csv(path, 44, tidy=tidy)
    assert sorted(changed["value"]) == [2.5, 3.0, 102.5, 103.0]
    assert "Upserted 4 new/revised rows" in caplog.text
    stored = pd.read_csv(path)
    assert len(stored) == 6
    assert 2.0 not in set(stored["value"])

    _install(monkeypatch, _payload(1.0))
    assert esios.update_csv(path, 44, tidy=tidy).empty
    assert len(pd.read_csv(path)) == 6


def test_new_observations(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path
) -> None:
    """Only missing (and optionally revised) rows come back, CSV or frame."""
    _install(monkeypatch, _payload(1.0, 2.0, geo_name=None))
    existing = esios._frame(44)
    path = tmp_path / "prior.csv"
    existing.to_csv(path, index=False)
    assert len(esios.new_observations(tmp_path / "missing.csv", 44)) == 4
    _install(monkeypatch, _payload(1.5, 2.0, 3.0, geo_name=None))
    for prior in (existing, path):
        new = esios.new_observations(prior, 44)
        assert sorted(new["value"]) == [1.5, 3.0, 101.5, 103.0]
    only_new = esios.new_observations(path, 44, include_revisions=False)
    assert sorted(only_new["value"]) == [3.0, 103.0]
    with pytest.raises(ValueError, match="other shape"):
        esios.new_observations(path, 44, tidy=True)


def test_cli_tidy_parquet_and_update(
    cli: esios_cli._Cli, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """--tidy, .parquet output, to-parquet and update-csv work through fire."""
    _install(monkeypatch, _payload(1.0, 2.0))
    assert "€/MWh" in fire.Fire(cli, command=["indicator", "44", "--tidy"])
    fire.Fire(cli, command=["indicator", "44", "--out", "a.parquet"])
    assert len(pd.read_parquet(tmp_path / "outputs" / "a.parquet")) == 4
    status = fire.Fire(
        cli, command=["to-parquet", "b.parquet", "44", "--tidy", "--start", "2024"]
    )
    assert status == f"Wrote {Path('outputs') / 'b.parquet'}"
    assert "unit" in pd.read_parquet(tmp_path / "outputs" / "b.parquet").columns
    command = ["update-csv", "u.csv", "44", "--tidy", "--time-trunc", "hour"]
    assert fire.Fire(cli, command=command).startswith("Wrote 4 new/revised rows")
    assert fire.Fire(cli, command=command).startswith("Wrote 0 new/revised rows")
