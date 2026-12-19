"""
This module provides shared pytest fixtures.

Every ``requests`` call goes to ``responses`` (an unexpected request fails
instead of leaving the machine), throttle turns are recorded instead of
waited, and a CLI run's log handlers are removed after each test.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import logging  # For resetting the package logger
from pathlib import Path  # For the tmp_path hint
from typing import TYPE_CHECKING  # For imports needed only by the type checker

import pytest  # For the fixtures
import responses  # For routing requests to the fake ESIOS
from wrapkit import http as wrapkit_http  # For recording throttle and retry waits

from pyesios import EsiosClient  # For the client fixture
from pyesios import cli as esios_cli  # For the CLI facade fixture and its handler flag

if TYPE_CHECKING:
    from collections.abc import Iterator  # For the generator fixture hints


@pytest.fixture(autouse=True)
def _offline(request: pytest.FixtureRequest) -> Iterator[None]:
    """
    This function routes every ``requests`` call to ``responses``; unmatched ones fail.

    Tests marked ``live`` are left on the real network, which is their point.
    """
    if request.node.get_closest_marker("live"):
        yield
        return
    responses.start()
    yield
    responses.stop()
    responses.reset()


# wrapkit's fixtures: fresh throttles and recorded (not slept) sleeps.
pytest_plugins = ["wrapkit.testing"]


@pytest.fixture(autouse=True)
def throttle_waits(
    monkeypatch: pytest.MonkeyPatch, wrapkit_fresh_throttles: None
) -> list[float]:
    """
    This function records each throttle turn (its spacing) instead of waiting.

    The throttle is shared by host across clients, so without this the suite
    would sleep a second between most requests. Each test starts with a fresh
    throttle history. Tests of the spacing itself call ``REAL_WAIT`` (in
    ``fakes.py``).
    """
    waits: list[float] = []
    monkeypatch.setattr(
        wrapkit_http.Throttle, "wait", lambda self: waits.append(self.interval)
    )
    return waits


@pytest.fixture(autouse=True)
def no_sleep(wrapkit_sleeps: list[float]) -> list[float]:
    """This function records wrapkit's retry and throttle sleeps instead of sleeping."""
    return wrapkit_sleeps


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> esios_cli._Cli:
    """This function returns the CLI facade over a stubbed client, run inside tmp_path."""
    monkeypatch.chdir(tmp_path)
    facade = esios_cli._Cli()
    facade._client = EsiosClient(token="dummy", throttle=0)
    return facade


@pytest.fixture(autouse=True)
def _reset_package_logger() -> Iterator[None]:
    """This function undoes any CLI logging setup a test made, so tests stay independent."""
    yield
    log = logging.getLogger("pyesios")
    for handler in list(log.handlers):
        if getattr(handler, esios_cli._CLI_HANDLER_FLAG, False):
            log.removeHandler(handler)
            handler.close()
    log.setLevel(logging.NOTSET)


@pytest.fixture
def esios() -> EsiosClient:
    """This function returns a client with a dummy token and the default throttle."""
    return EsiosClient(token="dummy", throttle=0)
