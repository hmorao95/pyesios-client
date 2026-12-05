"""
Unit tests for :mod:`pyesios`.

The tests never touch the network: the ``responses`` library intercepts every
``requests`` call (an autouse fixture, so an unexpected request fails instead of
leaving the machine), and a fake API answers with canned JSON or the errors
ESIOS would. One smoke test against the real API is marked ``live`` and
deselected by default.
"""

from __future__ import annotations

import json
import logging
import os
import re
import runpy
import stat
import sys
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import colorlog
import fire
import pandas as pd
import pytest
import requests
import responses
from wrapkit import http as wrapkit_http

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
# A fake ESIOS behind ``responses``
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Status:
    """An HTTP error answer: a status code and an (optional) body."""

    code: int
    body: str = ""
    headers: dict[str, str] | None = None


Item = dict[str, Any] | _Status | Exception


class FakeApi:
    """
    A ``responses`` callback standing in for ESIOS that records each request.

    Each call pops the next queued item (the last one repeats): a dict is
    answered as a 200 JSON body, a :class:`_Status` as that HTTP error, and an
    exception (e.g. ``requests.ConnectionError``) is raised from the transport.
    """

    def __init__(self, *items: Item) -> None:
        """Queue the answers to hand out, in order."""
        self.items = list(items)
        self.requests: list[requests.PreparedRequest] = []
        self.urls: list[str] = []

    def __call__(
        self, request: requests.PreparedRequest
    ) -> tuple[int, dict[str, str], str]:
        """Record the request and return or raise the next answer."""
        self.requests.append(request)
        self.urls.append(str(request.url))
        item = self.items.pop(0) if len(self.items) > 1 else self.items[0]
        if isinstance(item, Exception):
            raise item
        if isinstance(item, _Status):
            return item.code, dict(item.headers or {}), item.body
        return 200, {"Content-Type": "application/json"}, json.dumps(item)

    def timeout(self, index: int = 0) -> object:
        """Return the ``timeout`` that request ``index`` was sent with."""
        # responses stores the keyword arguments of each send on the request.
        return vars(self.requests[index])["req_kwargs"]["timeout"]


@pytest.fixture(autouse=True)
def _offline() -> Iterator[None]:
    """Route every ``requests`` call to ``responses``; unmatched ones fail."""
    responses.start()
    yield
    responses.stop()
    responses.reset()


# The real ``Throttle.wait``, kept before ``throttle_waits`` replaces it.
_REAL_WAIT = wrapkit_http.Throttle.wait


@pytest.fixture(autouse=True)
def throttle_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """
    Record each throttle turn (its spacing) instead of waiting.

    The throttle is shared by host across clients, so without this the suite
    would sleep a second between most requests. Tests of the spacing itself
    call ``_REAL_WAIT``.
    """
    waits: list[float] = []
    monkeypatch.setattr(
        wrapkit_http.Throttle, "wait", lambda self: waits.append(self.interval)
    )
    monkeypatch.setattr(wrapkit_http, "_SHARED", {})
    return waits


def _http_error(code: int) -> _Status:
    """Build an HTTP error answer with the given status code."""
    return _Status(code)


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record sleeps instead of sleeping."""
    slept: list[float] = []
    monkeypatch.setattr("pyesios.client.time.sleep", slept.append)
    return slept


def _install(*items: Item) -> FakeApi:
    """Serve ``items`` for every GET (replacing any earlier fake) and return it."""
    fake = FakeApi(*items)
    responses.reset()
    responses.add_callback(responses.GET, re.compile(r"https?://.*"), callback=fake)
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
    fake = _install(INDICATOR_PAYLOAD)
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


def test_indicator_geo_ids_and_raw_dict(monkeypatch: pytest.MonkeyPatch) -> None:
    """geo_ids lists repeat in the query; as_dataframe=False returns the dict."""
    fake = _install(INDICATOR_PAYLOAD)
    client = EsiosClient(token="dummy", throttle=0)
    ind = client.indicator(44, geo_ids=[8741, 8742], as_dataframe=False, locale="en")
    assert ind["name"] == "Combined cycle PVP"
    url = fake.urls[0]
    assert "geo_ids%5B%5D=8741&geo_ids%5B%5D=8742" in url
    assert "locale=en" in url
    client.indicator(44, geo_ids=8741, time_trunc=None)
    assert "time_trunc" not in fake.urls[1]


def test_search_returns_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """search() filters the catalog and returns a frame or the raw rows."""
    fake = _install(CATALOG_PAYLOAD)
    client = EsiosClient(token="dummy", throttle=0)
    df = client.search("restricciones")
    assert int(df.iloc[0]["id"]) == 884
    assert "text=restricciones" in fake.urls[0]
    assert client.search("x", as_dataframe=False)[0]["id"] == 884


def test_cache_round_trip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A cached response is read from disk instead of the network."""
    fake = _install(INDICATOR_PAYLOAD)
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
    fake = _install(_named("first"), _named("second"))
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
    fake = _install(_named("first"), _named("second"))
    client = EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path)
    end = "2024-01-31"  # long past, so the answers are cached
    one = client.indicator(
        44, geo_ids=[8741, 8742], locale="en", tz="UTC", end=end, as_dataframe=False
    )
    two = client.indicator(
        44, tz="UTC", end=end, geo_ids=(8742, 8741), locale="en", as_dataframe=False
    )
    three = client.indicator(
        44, geo_ids={"8742", "8741"}, end=end, tz="UTC", locale="en", as_dataframe=False
    )
    assert one["name"] == two["name"] == three["name"] == "first"
    assert len(fake.requests) == 1
    # A scalar is sent exactly like a one-element list, so it shares the entry.
    client.indicator(44, geo_ids=8741, end=end, as_dataframe=False)
    client.indicator(44, geo_ids=[8741], end=end, as_dataframe=False)
    assert len(fake.requests) == 2


def test_cache_key_never_contains_the_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Neither the cache filename nor its content includes the token."""
    token = "s3cr3t-token-value-that-must-not-leak"
    _install(INDICATOR_PAYLOAD)
    client = EsiosClient(token=token, throttle=0, cache_dir=tmp_path)
    window: dict[str, Any] = {"start": "2024-01-01", "end": "2024-01-31"}
    client.indicator(44, **window, geo_ids=8741, locale="en")
    [cached] = tmp_path.glob("*.json")
    assert token not in cached.name
    assert token not in cached.read_text(encoding="utf-8")
    # The key depends only on path and params, so another token reuses it.
    other = EsiosClient(token="another-token-entirely", throttle=0, cache_dir=tmp_path)
    other.indicator(44, **window, geo_ids=8741, locale="en")
    assert list(tmp_path.glob("*.json")) == [cached]


def test_old_cache_entries_are_not_served(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A file under the pre-fix key scheme is ignored, not returned."""
    stale = tmp_path / "ind_44_2024-01-01_2024-01-31_hour.json"
    stale.write_text(json.dumps(_named("stale")), encoding="utf-8")
    fake = _install(_named("fresh"))
    client = EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path)
    ind = client.indicator(44, start="2024-01-01", end="2024-01-31", as_dataframe=False)
    assert ind["name"] == "fresh"
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    "end_days", [-3, 2, None], ids=["ended-lately", "ends-ahead", "no-end"]
)
def test_recent_range_is_fetched_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, end_days: int | None
) -> None:
    """A range that has not settled is never cached, so new hours arrive."""
    fake = _install(_named("first"), _named("second"))
    client = EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path)
    today = pd.Timestamp.now(tz="UTC").floor("D").tz_localize(None)
    window: dict[str, Any] = {"start": str((today - pd.Timedelta(days=5)).date())}
    if end_days is not None:
        window["end"] = str((today + pd.Timedelta(days=end_days)).date())
    one = client.indicator(44, **window, as_dataframe=False)
    two = client.indicator(44, **window, as_dataframe=False)
    assert (one["name"], two["name"]) == ("first", "second")
    assert len(fake.requests) == 2
    assert list(tmp_path.iterdir()) == []


def test_cache_entry_saved_before_the_range_settled_is_refetched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An entry written while its range was recent is replaced, then served."""
    fake = _install(_named("stale"), _named("final"), _named("never"))
    client = EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path)
    window: dict[str, Any] = {"start": "2024-01-01", "end": "2024-01-31"}
    client.indicator(44, **window, as_dataframe=False)
    [entry] = tmp_path.glob("*.json")
    written = pd.Timestamp("2024-01-15T12:00Z").timestamp()  # mid-range
    os.utime(entry, (written, written))
    assert client.indicator(44, **window, as_dataframe=False)["name"] == "final"
    assert entry.stat().st_mtime > written
    assert client.indicator(44, **window, as_dataframe=False)["name"] == "final"
    assert len(fake.requests) == 2


def _temp_files(directory: Path) -> list[str]:
    """List the names of the ``*.tmp`` files in ``directory``, sorted."""
    return sorted(p.name for p in directory.iterdir() if p.suffix == ".tmp")


def _link_or_skip(kind: str, link: Path, target: Path) -> None:
    """
    Create a hard or symbolic link, or skip the test where the OS refuses.

    Creating a symlink on Windows needs a privilege (or Developer Mode); a hard
    link does not.
    """
    try:
        if kind == "hard":
            link.hardlink_to(target)
        else:
            link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a {kind} link here: {exc}")


@pytest.mark.parametrize("kind", ["hard", "symbolic"])
def test_cache_write_never_goes_through_a_planted_link(
    tmp_path: Path, kind: str
) -> None:
    """A link planted at the entry name mid-request, and its target, stay as they were."""
    directory = tmp_path / "cache"
    client = EsiosClient(token="dummy", throttle=0, cache_dir=directory)
    entry = directory / "k.json"
    canary = tmp_path / "canary.txt"
    canary.write_text("CANARY", encoding="utf-8")
    # Skip up front where this kind of link cannot be made at all.
    probe = tmp_path / "probe"
    _link_or_skip(kind, probe, canary)
    probe.unlink()
    fake = _install(_named("fresh"))

    def _plant(request: requests.PreparedRequest) -> tuple[int, dict[str, str], str]:
        """Plant the link while the request is in flight, then answer it."""
        # The old writer opened this very name once the answer came back, so
        # anyone who can write the directory could put a link there first.
        _link_or_skip(kind, entry, canary)
        return fake(request)

    responses.reset()
    responses.add_callback(responses.GET, re.compile(r"https?://.*"), callback=_plant)
    assert client.raw("/x", cache_key="k")["indicator"]["name"] == "fresh"
    assert canary.read_text(encoding="utf-8") == "CANARY"
    assert stat.S_ISREG(entry.lstat().st_mode)
    assert not entry.samefile(canary)
    # The bytes on disk are what the old writer produced.
    assert entry.read_bytes() == json.dumps(_named("fresh")).encode("utf-8")
    assert _temp_files(directory) == []


def test_cache_writes_never_share_a_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second write of the same entry, landing mid-write, uses its own temp file."""
    _install(_named("first"), _named("second"))
    client = EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path)
    real_replace = Path.replace
    temps: list[Path] = []

    def _replace(self: Path, target: Path) -> Path:
        """Run a whole second request between the first one's write and its swap."""
        temps.append(self)
        if len(temps) == 1:
            assert client.raw("/x", cache_key="k")["indicator"]["name"] == "second"
        return real_replace(self, target)

    monkeypatch.setattr("pathlib.Path.replace", _replace)
    assert client.raw("/x", cache_key="k")["indicator"]["name"] == "first"
    first, second = temps
    assert first != second
    for temp in temps:
        assert temp.parent == tmp_path
        assert temp.name.startswith("k.json.")
        assert temp.name.endswith(".tmp")
        assert temp.name != f"k.json.{os.getpid()}.tmp"
    # Each write swapped in its own complete file, so the last swap wins.
    assert json.loads((tmp_path / "k.json").read_text(encoding="utf-8")) == _named(
        "first"
    )
    assert _temp_files(tmp_path) == []


@pytest.mark.parametrize(
    "error", [OSError("disk full"), KeyboardInterrupt()], ids=["oserror", "interrupt"]
)
def test_failed_cache_write_leaves_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    """A write that fails at the swap raises and leaves neither entry nor temp file."""
    _install(_named("fresh"))
    client = EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path)

    def _fail(*_a: object, **_k: object) -> None:
        """Simulate the swap failing (disk full, interrupted process)."""
        raise error

    monkeypatch.setattr("pathlib.Path.replace", _fail)
    with pytest.raises(type(error)):
        client.raw("/x", cache_key="k")
    assert list(tmp_path.iterdir()) == []


def test_unencodable_answer_creates_no_cache_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An answer JSON cannot encode raises before any file is created."""
    client = EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path)
    monkeypatch.setattr(client, "_get", lambda _url, _headers: {"values": {1, 2}})
    with pytest.raises(TypeError, match="not JSON serializable"):
        client.raw("/x", cache_key="k")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_cache_entry_is_owner_only(tmp_path: Path) -> None:
    """On POSIX a cache entry is created readable and writable by its owner only."""
    _install(_named("fresh"))
    EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path).raw("/x", cache_key="k")
    assert stat.S_IMODE((tmp_path / "k.json").stat().st_mode) == 0o600


@pytest.mark.parametrize("target_kind", ["file", "dangling"])
def test_symlinked_cache_entry_is_a_miss(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, target_kind: str
) -> None:
    """A symlink at the entry name is never followed: a miss, then replaced itself."""
    directory = tmp_path / "cache"
    client = EsiosClient(token="dummy", throttle=0, cache_dir=directory)
    entry = directory / "k.json"
    target = tmp_path / "elsewhere.json"
    planted = json.dumps(_named("planted"))
    target_exists = target_kind == "file"
    if target_exists:
        target.write_text(planted, encoding="utf-8")
    _link_or_skip("symbolic", entry, target)
    fake = _install(_named("fresh"))
    with caplog.at_level(logging.DEBUG, logger="pyesios"):
        assert client.raw("/x", cache_key="k")["indicator"]["name"] == "fresh"
    assert "Cache entry not a regular file, ignored: k.json" in caplog.text
    assert len(fake.requests) == 1
    assert not entry.is_symlink()
    # The link's target is neither read, rewritten nor created.
    if target_exists:
        assert target.read_text(encoding="utf-8") == planted
    else:
        assert not target.exists()


def test_cache_entry_that_is_not_a_file_is_never_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A directory at the entry name is a miss, decided without opening it."""
    client = EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path)
    entry = tmp_path / "k.json"
    entry.mkdir()
    fake = _install(_named("fresh"))

    def _no_read(*_a: object, **_k: object) -> str:
        """Fail the test if raw opens the entry."""
        msg = "raw opened a cache entry that is not a regular file"
        raise AssertionError(msg)

    monkeypatch.setattr("pathlib.Path.read_text", _no_read)
    # A miss, so the answer is fetched; swapping it in over a directory then
    # fails as any failed cache write does (EISDIR on POSIX, access denied on
    # Windows).
    with (
        caplog.at_level(logging.DEBUG, logger="pyesios"),
        pytest.raises((IsADirectoryError, PermissionError)),
    ):
        client.raw("/x", cache_key="k")
    assert "Cache entry not a regular file, ignored: k.json" in caplog.text
    assert len(fake.requests) == 1
    assert entry.is_dir()
    assert _temp_files(tmp_path) == []


def test_fifo_cache_entry_is_a_miss(tmp_path: Path) -> None:
    """A FIFO at the entry name is a miss, and replaced, instead of blocking the read."""
    if sys.platform == "win32":
        pytest.skip("FIFOs are POSIX only")
    client = EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path)
    entry = tmp_path / "k.json"
    os.mkfifo(entry)
    _install(_named("fresh"))
    assert client.raw("/x", cache_key="k")["indicator"]["name"] == "fresh"
    assert stat.S_ISREG(entry.lstat().st_mode)


def test_cache_entry_dated_in_the_future_is_refetched(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An entry whose time is ahead of the clock counts as expired, not fresh."""
    fake = _install(_named("first"), _named("second"), _named("never"))
    client = EsiosClient(token="dummy", throttle=0, cache_dir=tmp_path)
    window: dict[str, Any] = {"start": "2024-01-01", "end": "2024-01-31"}
    client.indicator(44, **window, as_dataframe=False)
    [entry] = tmp_path.glob("*.json")
    ahead = time.time() + 86_400
    os.utime(entry, (ahead, ahead))
    with caplog.at_level(logging.DEBUG, logger="pyesios"):
        assert client.indicator(44, **window, as_dataframe=False)["name"] == "second"
    assert f"Cache entry dated in the future, ignored: {entry.name}" in caplog.text
    assert entry.stat().st_mtime <= time.time()
    # The replacement is dated now, so it is served from then on.
    assert client.indicator(44, **window, as_dataframe=False)["name"] == "second"
    assert len(fake.requests) == 2


def test_retries_then_succeeds(
    monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    """429s and network errors are retried with backoff; no pause after success."""
    _install(_http_error(429), requests.ConnectionError("down"), CATALOG_PAYLOAD)
    client = EsiosClient(token="dummy", retry_backoff=2.0)
    assert client.indicators(as_dataframe=False)[0]["id"] == 884
    assert no_sleep == [1.0, 2.0]


# --------------------------------------------------------------------------- #
# Request limit
# --------------------------------------------------------------------------- #


def test_rate_limit_is_one_request_per_second() -> None:
    """The limit is the client's own 1 req/s, sourced as unpublished."""
    assert esios_client.RATE_LIMIT.interval == pytest.approx(1.0)
    assert esios_client.RATE_LIMIT.per_day is None
    assert "no published limit" in esios_client.RATE_LIMIT.source


@pytest.mark.parametrize("throttle", [None, 0])
def test_default_and_zero_throttle_are_the_limit(throttle: float | None) -> None:
    """``None`` and ``0`` mean the limit's spacing; neither turns it off."""
    client = EsiosClient(token="dummy", throttle=throttle)
    assert client._throttle.interval == pytest.approx(1.0)
    assert client._throttle.limit is esios_client.RATE_LIMIT


def test_slower_throttle_is_kept() -> None:
    """A longer spacing than the limit's slows the client down."""
    assert EsiosClient(token="dummy", throttle=2.5)._throttle.interval == pytest.approx(
        2.5
    )


def test_faster_throttle_raises() -> None:
    """Asking for more than 1 request per second fails at construction."""
    with pytest.raises(wrapkit_http.RateLimitError, match="exceeds"):
        EsiosClient(token="dummy", throttle=0.4)


def test_every_attempt_waits_on_the_throttle(
    no_sleep: list[float], throttle_waits: list[float]
) -> None:
    """Retries wait their turn too, not only the first attempt."""
    _install(_http_error(503), requests.ConnectionError("down"), CATALOG_PAYLOAD)
    EsiosClient(token="dummy").indicators()
    assert throttle_waits == [1.0, 1.0, 1.0]


def test_cache_hits_do_not_wait(tmp_path: Path, throttle_waits: list[float]) -> None:
    """Only requests that go out take a turn on the throttle."""
    _install(INDICATOR_PAYLOAD)
    client = EsiosClient(token="dummy", cache_dir=tmp_path)
    client.indicator(44, start="2020-01-01", end="2020-01-31", as_dataframe=False)
    client.indicator(44, start="2020-01-01", end="2020-01-31", as_dataframe=False)
    assert throttle_waits == [1.0]


def test_clients_of_one_host_share_the_spacing(
    monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    """A second client right after the first waits out the shared second."""
    monkeypatch.setattr(wrapkit_http.Throttle, "wait", _REAL_WAIT)
    clock = iter([100.0, 100.25, 100.25])
    monkeypatch.setattr("wrapkit.http.time.monotonic", lambda: next(clock, 101.0))
    _install(CATALOG_PAYLOAD, CATALOG_PAYLOAD)
    EsiosClient(token="dummy")._throttle.wait()
    EsiosClient(token="dummy")._throttle.wait()
    assert no_sleep == [0.75]


def test_retry_after_is_honoured_in_full(
    no_sleep: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    """A numeric Retry-After on a 429 replaces the backoff, uncut."""
    _install(_Status(429, headers={"Retry-After": "90"}), CATALOG_PAYLOAD)
    with caplog.at_level(logging.WARNING, logger="pyesios"):
        EsiosClient(token="dummy").indicators()
    assert no_sleep == [90.0]
    assert "HTTP 429; retrying in 90.0s (attempt 2 of 4)" in caplog.text


def test_long_retry_after_is_not_retried(no_sleep: list[float]) -> None:
    """A Retry-After beyond 120 s is not waited out: the error is raised."""
    fake = _install(_Status(503, headers={"Retry-After": "600"}), CATALOG_PAYLOAD)
    with pytest.raises(EsiosHTTPError, match="retry after 600 s; not retrying"):
        EsiosClient(token="dummy").indicators()
    assert len(fake.requests) == 1
    assert no_sleep == []


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (_http_error(401), EsiosAuthError),
        (_http_error(404), EsiosHTTPError),
        (_http_error(503), EsiosHTTPError),
        (requests.ConnectionError("down"), EsiosError),
    ],
)
def test_errors_are_mapped(
    monkeypatch: pytest.MonkeyPatch,
    no_sleep: list[float],
    error: Exception,
    expected: type[Exception],
) -> None:
    """HTTP and network errors surface as pyesios exceptions after retries."""
    _install(error)
    with pytest.raises(expected):
        EsiosClient(token="dummy", max_retries=1).indicators()


def test_no_attempts_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A negative retry count means no attempt at all, which is an error."""
    _install(CATALOG_PAYLOAD)
    with pytest.raises(EsiosError, match="after retries"):
        EsiosClient(token="dummy", max_retries=-1).indicators()


def test_fmt() -> None:
    """Bare dates gain a time of day; other values pass through."""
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
    """A year, quarter or month end covers the whole period; timestamps don't move."""
    assert esios_client._fmt(value, end_of_day=False) == start
    assert esios_client._fmt(value, end_of_day=True) == end


def test_indicator_month_end_covers_the_month() -> None:
    """The library path (not only the CLI) sends a month end as its last instant."""
    fake = _install(INDICATOR_PAYLOAD)
    EsiosClient(token="dummy", throttle=0).indicator(44, start="2005-06", end="2005-06")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.urls[0]).query)
    assert query["start_date"] == ["2005-06-01T00:00:00"]
    assert query["end_date"] == ["2005-06-30T23:59:59"]


# --------------------------------------------------------------------------- #
# Transport: requests sessions, headers, timeouts, retries
# --------------------------------------------------------------------------- #


def test_default_session_sends_package_user_agent() -> None:
    """A session the client creates carries the package User-Agent."""
    fake = _install(CATALOG_PAYLOAD)
    client = EsiosClient(token="dummy", throttle=0)
    assert isinstance(client.session, requests.Session)
    client.indicators()
    assert fake.requests[0].headers["User-Agent"] == esios_client._USER_AGENT
    assert fake.requests[0].headers["Accept"] == esios_client._ACCEPT


def test_caller_session_is_used_as_passed() -> None:
    """A supplied session sends the request and keeps its own headers."""
    fake = _install(CATALOG_PAYLOAD)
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
    """Every request is sent with the client's timeout."""
    fake = _install(CATALOG_PAYLOAD)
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
    """Each transient ``requests`` error is retried with a WARNING, then succeeds."""
    fake = _install(error, CATALOG_PAYLOAD)
    with caplog.at_level(logging.WARNING, logger="pyesios"):
        rows = EsiosClient(token="dummy", throttle=0).indicators(as_dataframe=False)
    assert rows[0]["id"] == 884
    assert len(fake.requests) == 2
    assert no_sleep == [1.0]
    assert f"Network error: {error}; retrying in 1.0s (attempt 2 of 4)" in caplog.text


def test_network_error_after_retries_is_esios_error(no_sleep: list[float]) -> None:
    """A persistent network error ends in EsiosError naming the cause."""
    _install(requests.Timeout("read timed out"))
    with pytest.raises(EsiosError, match="ESIOS request failed: read timed out"):
        EsiosClient(token="dummy", max_retries=2).indicators()
    assert no_sleep == [1.0, 2.0]


def test_other_request_errors_are_not_retried(no_sleep: list[float]) -> None:
    """A non-transient ``requests`` error fails at once as EsiosError."""
    fake = _install(requests.exceptions.InvalidURL("bad url"))
    with pytest.raises(EsiosError, match="ESIOS request failed: bad url") as info:
        EsiosClient(token="dummy").indicators()
    assert type(info.value) is EsiosError
    assert len(fake.requests) == 1
    assert no_sleep == []


def test_token_is_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A token read from a CRLF ``.env`` file loses its line ending."""
    monkeypatch.setenv("ESIOS_TOKEN", " fake-token-1234\r\n")
    client = EsiosClient()
    assert client._token == "fake-token-1234"
    fake = _install(CATALOG_PAYLOAD)
    client.indicators()
    assert fake.requests[0].headers["x-api-key"] == "fake-token-1234"
    monkeypatch.setenv("ESIOS_TOKEN", " \r\n")
    assert EsiosClient()._token is None


def test_token_with_inner_control_character_is_rejected() -> None:
    """A line break inside the token is a ValueError that does not show it."""
    with pytest.raises(ValueError, match="control character") as info:
        EsiosClient(token="fake-token\r\n1234")
    assert "fake-token" not in str(info.value)


def test_invalid_header_error_does_not_quote_the_token(
    no_sleep: list[float],
) -> None:
    """A request error quoting a header keeps neither its text nor a link to it."""
    secret = "fake-token-1234"
    _install(requests.exceptions.InvalidHeader(f"Invalid header value {secret!r}"))
    with pytest.raises(EsiosError, match="InvalidHeader") as info:
        EsiosClient(token=secret).indicators()
    assert secret not in str(info.value)
    assert info.value.__cause__ is None
    assert info.value.__context__ is None
    # Any other request error whose text holds the token is treated the same.
    _install(requests.exceptions.InvalidURL(f"bad url ?key={secret}"))
    with pytest.raises(EsiosError, match="InvalidURL") as info:
        EsiosClient(token=secret).indicators()
    assert secret not in str(info.value)


def test_http_error_message_names_the_url(no_sleep: list[float]) -> None:
    """A final HTTP error keeps the old message: status and the request URL."""
    _install(_Status(404, "not found"))
    with pytest.raises(EsiosHTTPError) as info:
        EsiosClient(token="dummy").search("pvp")
    assert str(info.value) == (
        "ESIOS returned HTTP 404 for https://api.esios.ree.es/indicators?text=pvp"
    )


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
    _install(CATALOG_PAYLOAD)
    for command in (["indicators"], ["search", "restricciones"]):
        text = fire.Fire(cli, command=command)
        assert "884" in text
        assert "short_name" not in text
    _install({"indicators": [{"other": 1}]})
    assert "other" in fire.Fire(cli, command=["indicators"])


def test_cli_indicator_and_raw(
    cli: esios_cli._Cli, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The indicator command prints or writes CSV/JSON; raw prints JSON."""
    _install(INDICATOR_PAYLOAD)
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


@pytest.mark.parametrize("params", ["time_trunc=day", "[1,2]"])
def test_cli_raw_rejects_params_that_are_not_an_object(
    cli: esios_cli._Cli, params: str
) -> None:
    """``raw --params`` that fire cannot read as a dict is a clear ValueError."""
    fake = _install(INDICATOR_PAYLOAD)
    with pytest.raises(ValueError, match="--params must be a JSON object"):
        fire.Fire(cli, command=["raw", "/indicators/44", "--params", params])
    assert fake.requests == []


def test_cli_indicator_bare_year(
    cli: esios_cli._Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fire turns ``--start 2023`` into an int; it is read as the whole year."""
    fake = _install(INDICATOR_PAYLOAD)
    fire.Fire(cli, command=["indicator", "44", "--start", "2023", "--end", "2023"])
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.urls[-1]).query)
    assert query["start_date"] == ["2023-01-01T00:00:00"]
    assert query["end_date"] == ["2023-12-31T23:59:59"]


@pytest.mark.parametrize(
    ("start", "end", "first", "last"),
    [
        ("2023-06", "2023-06", "2023-06-01T00:00:00", "2023-06-30T23:59:59"),
        ("2023-Q1", "2023-Q2", "2023-01-01T00:00:00", "2023-06-30T23:59:59"),
    ],
)
def test_cli_indicator_month_and_quarter(
    cli: esios_cli._Cli, start: str, end: str, first: str, last: str
) -> None:
    """``--end 2023-06`` runs through June 30; a quarter end through its last day."""
    fake = _install(INDICATOR_PAYLOAD)
    fire.Fire(cli, command=["indicator", "44", "--start", start, "--end", end])
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.urls[-1]).query)
    assert query["start_date"] == [first]
    assert query["end_date"] == [last]


@pytest.mark.parametrize("value", ["20240101", "202401"])
def test_cli_indicator_rejects_other_digit_dates(
    cli: esios_cli._Cli, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Digits-only dates other than a year fail before any request is sent."""
    fake = _install(INDICATOR_PAYLOAD)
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
    fake = _install(INDICATOR_PAYLOAD)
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
    _install(INDICATOR_PAYLOAD)
    monkeypatch.setattr(wrapkit_http.Throttle, "wait", _REAL_WAIT)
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
    """A catalog listing reports its size at INFO."""
    _install(CATALOG_PAYLOAD)
    with caplog.at_level(logging.INFO, logger="pyesios"):
        EsiosClient(token="dummy", throttle=0).search("restricciones")
    assert "Fetched 1 indicators from the catalog" in caplog.text


def test_cache_hit_is_logged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A response served from the disk cache says so at DEBUG."""
    _install(INDICATOR_PAYLOAD)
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
    _install(_http_error(429), requests.ConnectionError("down"), CATALOG_PAYLOAD)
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


@pytest.mark.parametrize(
    "logger_name", ["urllib3.connectionpool", "urllib3.util.retry"]
)
def test_urllib3_debug_records_are_redacted(
    logger_name: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A urllib3 DEBUG record, in urllib3's own format, has the token masked."""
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
    _install(INDICATOR_PAYLOAD)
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
    _install(CATALOG_PAYLOAD)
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
    """A client with a dummy token, no cache and the default throttle."""
    return EsiosClient(token="dummy", throttle=0)


def test_indicator_default_output_unchanged(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """Without the switches the raw value columns come back as before."""
    _install(INDICATOR_PAYLOAD)
    frame = esios.indicator(44)
    assert list(frame.columns) == ["datetime", "value", "geo_id"]


def test_indicator_tidy_hourly_is_utc(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """Hourly tidy dates are UTC and tz-naive; rows sort by dimensions, date."""
    _install(_payload(1.0, 2.0))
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
    _install(payload)
    frame = esios.indicator(884, time_trunc="month", tidy=True)
    assert list(frame["date"]) == [
        pd.Timestamp("2024-06-01"),
        pd.Timestamp("2024-07-01"),
    ]
    assert pd.isna(frame["value"].iloc[1])
    assert frame["unit"].isna().all()
    assert frame["geo_id"].isna().all()


def test_indicator_tidy_native_granularity_follows_the_data(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """With time_trunc=None, local midnights keep their date; hours go to UTC."""
    daily = {
        "indicator": {
            "values": [
                {"datetime": "2024-06-01T00:00:00.000+02:00", "value": 1},
                {"datetime": "2024-06-02T00:00:00.000+02:00", "value": 2},
            ]
        }
    }
    _install(daily)
    frame = esios.indicator(1, time_trunc=None, tidy=True)
    assert list(frame["date"]) == [
        pd.Timestamp("2024-06-01"),
        pd.Timestamp("2024-06-02"),
    ]
    _install(_payload(1.0, 2.0))
    frame = esios.indicator(44, time_trunc=None, tidy=True)
    assert frame["date"].iloc[0] == pd.Timestamp("2023-12-31 23:00")


def test_indicator_tidy_empty(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """An indicator without values gives an empty frame with the tidy columns."""
    _install({"indicator": {"values": []}})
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
    _install(_payload(1.0))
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
    _install(_payload(1.0))
    monkeypatch.setitem(sys.modules, "polars", None)
    with pytest.raises(ImportError, match=r'pip install "esios-api\[polars\]"'):
        esios.indicator(44, as_polars=True)


@pytest.mark.parametrize("tidy", [False, True])
def test_to_parquet_round_trip(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path, *, tidy: bool
) -> None:
    """The Parquet file reads back equal to the fetched frame."""
    _install(_payload(1.0, 2.0))
    path = esios.to_parquet(tmp_path / "x.parquet", 44, tidy=tidy)
    expected = esios._frame(44, tidy=tidy)
    pd.testing.assert_frame_equal(pd.read_parquet(path), expected)


def test_frame_rejects_non_pandas(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient
) -> None:
    """The file methods need a pandas frame."""
    _install(_payload(1.0))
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
    _install(_payload(1.0, 2.0))
    assert len(esios.update_csv(path, 44, tidy=tidy)) == 4
    assert f"Created {path} with 4 rows" in caplog.text

    before = path.read_bytes()
    assert esios.update_csv(path, 44, tidy=tidy).empty
    assert path.read_bytes() == before
    assert "is already up to date" in caplog.text

    _install(_payload(1.0, 2.5, 3.0))
    changed = esios.update_csv(path, 44, tidy=tidy)
    assert sorted(changed["value"]) == [2.5, 3.0, 102.5, 103.0]
    assert "Upserted 4 new/revised rows" in caplog.text
    stored = pd.read_csv(path)
    assert len(stored) == 6
    assert 2.0 not in set(stored["value"])

    _install(_payload(1.0))
    assert esios.update_csv(path, 44, tidy=tidy).empty
    assert len(pd.read_csv(path)) == 6


def test_update_csv_empty_first_run_writes_no_blank_file(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path
) -> None:
    """An empty first fetch creates no file; the next fetch writes it whole."""
    path = tmp_path / "ind.csv"
    _install({"indicator": {"name": "n", "values": []}})
    assert esios.update_csv(path, 44).empty
    assert not path.exists()
    _install(_payload(1.0))
    assert len(esios.update_csv(path, 44)) == 2
    assert len(pd.read_csv(path)) == 2


@pytest.mark.parametrize(
    "content", [b"", b"\n", b"\r\n"], ids=["zero-byte", "lf", "crlf"]
)
def test_update_csv_blank_stored_file_is_no_prior_extract(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path, content: bytes
) -> None:
    """A blank file (as older versions wrote) counts as no prior extract."""
    path = tmp_path / "ind.csv"
    path.write_bytes(content)
    _install(_payload(1.0))
    assert len(esios.new_observations(path, 44)) == 2
    assert len(esios.update_csv(path, 44)) == 2
    assert len(pd.read_csv(path)) == 2


def test_new_observations(
    monkeypatch: pytest.MonkeyPatch, esios: EsiosClient, tmp_path: Path
) -> None:
    """Only missing (and optionally revised) rows come back, CSV or frame."""
    _install(_payload(1.0, 2.0, geo_name=None))
    existing = esios._frame(44)
    path = tmp_path / "prior.csv"
    existing.to_csv(path, index=False)
    assert len(esios.new_observations(tmp_path / "missing.csv", 44)) == 4
    _install(_payload(1.5, 2.0, 3.0, geo_name=None))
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
    _install(_payload(1.0, 2.0))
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
