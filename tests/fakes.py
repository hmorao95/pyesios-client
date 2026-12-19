"""
This module provides a fake ESIOS behind ``responses``, and canned answers, for the tests.

:class:`FakeApi` stands in for ESIOS and records each request; :func:`install`
serves it for every GET. The payloads are synthetic: the layout of ESIOS
answers with made-up values.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import json  # For the fake's JSON bodies
import re  # For matching every URL
from dataclasses import dataclass  # For the Status and File answer types
from pathlib import Path  # For the repository root
from typing import Any  # For the canned JSON payload hints

import requests  # For the recorded prepared requests
import responses  # For registering the fake ESIOS callback
from wrapkit import http as wrapkit_http  # For the real throttle wait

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
class Status:
    """This class is an HTTP error answer: a status code and an (optional) body."""

    code: int
    body: str = ""
    headers: dict[str, str] | None = None


@dataclass(frozen=True)
class File:
    """This class is a 200 answer carrying a file: raw bytes and their headers."""

    body: bytes
    headers: dict[str, str] | None = None


Item = dict[str, Any] | Status | File | Exception


class FakeApi:
    """
    This class is a ``responses`` callback standing in for ESIOS that records each request.

    Each call pops the next queued item (the last one repeats): a dict is
    answered as a 200 JSON body, a :class:`File` as a 200 file answer, a
    :class:`Status` as that HTTP error, and an
    exception (e.g. ``requests.ConnectionError``) is raised from the transport.
    """

    def __init__(self, *items: Item) -> None:
        """This method queues the answers to hand out, in order."""
        self.items = list(items)
        self.requests: list[requests.PreparedRequest] = []
        self.urls: list[str] = []

    def __call__(
        self, request: requests.PreparedRequest
    ) -> tuple[int, dict[str, str], str | bytes]:
        """This method records the request and returns or raises the next answer."""
        self.requests.append(request)
        self.urls.append(str(request.url))
        item = self.items.pop(0) if len(self.items) > 1 else self.items[0]
        if isinstance(item, Exception):
            raise item
        if isinstance(item, Status):
            return item.code, dict(item.headers or {}), item.body
        if isinstance(item, File):
            return 200, dict(item.headers or {}), item.body
        return 200, {"Content-Type": "application/json"}, json.dumps(item)

    def timeout(self, index: int = 0) -> object:
        """This method returns the ``timeout`` that request ``index`` was sent with."""
        # responses stores the keyword arguments of each send on the request.
        return vars(self.requests[index])["req_kwargs"]["timeout"]


# The real ``Throttle.wait``, kept before ``throttle_waits`` replaces it.
REAL_WAIT = wrapkit_http.Throttle.wait


def http_error(code: int) -> Status:
    """This function builds an HTTP error answer with the given status code."""
    return Status(code)


def install(*items: Item) -> FakeApi:
    """This function serves ``items`` for every GET (replacing any earlier fake) and returns it."""
    fake = FakeApi(*items)
    responses.reset()
    responses.add_callback(responses.GET, re.compile(r"https?://.*"), callback=fake)
    return fake


def hourly_payload(
    *values: float, geo_name: str | None = "Península"
) -> dict[str, Any]:
    """This function returns an hourly indicator payload with one value per hour from 2024-01-01."""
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
