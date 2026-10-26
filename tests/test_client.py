"""
Unit tests for :mod:`pyesios`.

The tests never touch the network: ``urllib.request.urlopen`` is replaced by a
fake that returns canned JSON or raises the errors ESIOS would. One smoke test
against the real API is marked ``live`` and deselected by default.
"""

from __future__ import annotations

import io
import json
import os
import runpy
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any

import fire
import pandas as pd
import pytest

import pyesios
from pyesios import EsiosAuthError, EsiosClient, EsiosError, EsiosHTTPError
from pyesios import cli as esios_cli
from pyesios import client as esios_client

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
    assert (tmp_path / "ind_44_2024-01-01_2024-01-31_hour.json").exists()
    pd.testing.assert_frame_equal(first, second)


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
