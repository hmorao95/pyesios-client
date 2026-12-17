"""
Shared pytest fixtures.

Every ``requests`` call goes to ``responses`` (an unexpected request fails
instead of leaving the machine), throttle turns are recorded instead of
waited, and a CLI run's log handlers are removed after each test.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import responses
from wrapkit import http as wrapkit_http

from pyesios import EsiosClient
from pyesios import cli as esios_cli

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _offline() -> Iterator[None]:
    """Route every ``requests`` call to ``responses``; unmatched ones fail."""
    responses.start()
    yield
    responses.stop()
    responses.reset()


@pytest.fixture(autouse=True)
def throttle_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """
    Record each throttle turn (its spacing) instead of waiting.

    The throttle is shared by host across clients, so without this the suite
    would sleep a second between most requests. Tests of the spacing itself
    call ``REAL_WAIT`` (in ``fakes.py``).
    """
    waits: list[float] = []
    monkeypatch.setattr(
        wrapkit_http.Throttle, "wait", lambda self: waits.append(self.interval)
    )
    monkeypatch.setattr(wrapkit_http, "_SHARED", {})
    return waits


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record sleeps instead of sleeping."""
    slept: list[float] = []
    monkeypatch.setattr("pyesios.client.time.sleep", slept.append)
    return slept


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> esios_cli._Cli:
    """Return the CLI facade over a stubbed client, run inside tmp_path."""
    monkeypatch.chdir(tmp_path)
    facade = esios_cli._Cli()
    facade._client = EsiosClient(token="dummy", throttle=0)
    return facade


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


@pytest.fixture
def esios() -> EsiosClient:
    """A client with a dummy token and the default throttle."""
    return EsiosClient(token="dummy", throttle=0)
