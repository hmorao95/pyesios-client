"""
A fake ESIOS behind ``responses``, and canned answers, for the tests.

:class:`FakeApi` stands in for ESIOS and records each request; :func:`install`
serves it for every GET. The payloads are synthetic: the layout of ESIOS
answers with made-up values.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
import responses
from wrapkit import http as wrapkit_http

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
    """An HTTP error answer: a status code and an (optional) body."""

    code: int
    body: str = ""
    headers: dict[str, str] | None = None


Item = dict[str, Any] | Status | Exception


class FakeApi:
    """
    A ``responses`` callback standing in for ESIOS that records each request.

    Each call pops the next queued item (the last one repeats): a dict is
    answered as a 200 JSON body, a :class:`Status` as that HTTP error, and an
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
        if isinstance(item, Status):
            return item.code, dict(item.headers or {}), item.body
        return 200, {"Content-Type": "application/json"}, json.dumps(item)

    def timeout(self, index: int = 0) -> object:
        """Return the ``timeout`` that request ``index`` was sent with."""
        # responses stores the keyword arguments of each send on the request.
        return vars(self.requests[index])["req_kwargs"]["timeout"]


# The real ``Throttle.wait``, kept before ``throttle_waits`` replaces it.
REAL_WAIT = wrapkit_http.Throttle.wait


def http_error(code: int) -> Status:
    """Build an HTTP error answer with the given status code."""
    return Status(code)


def install(*items: Item) -> FakeApi:
    """Serve ``items`` for every GET (replacing any earlier fake) and return it."""
    fake = FakeApi(*items)
    responses.reset()
    responses.add_callback(responses.GET, re.compile(r"https?://.*"), callback=fake)
    return fake


def hourly_payload(
    *values: float, geo_name: str | None = "Península"
) -> dict[str, Any]:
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
