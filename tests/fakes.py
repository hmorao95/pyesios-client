"""
This module provides a fake ESIOS behind ``responses``, and canned answers, for the tests.

:class:`FakeApi` stands in for ESIOS and records each request; :func:`install`
serves it for every GET. The payloads are synthetic: the layout of ESIOS
answers with made-up values.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import json  # For the fake's JSON bodies
import re  # For matching every URL
import urllib.parse  # For reading the query of a request
from dataclasses import dataclass  # For the Status and File answer types
from pathlib import Path  # For the repository root
from typing import Any  # For the canned JSON payload hints

import pandas as pd  # For the calendar of the grouping service
import requests  # For the recorded prepared requests
import responses  # For registering the fake ESIOS callback
from wrapkit import http as wrapkit_http  # For the real throttle wait

ROOT = Path(__file__).resolve().parents[1]

#: Zone of ESIOS's days.
ZONE = "Europe/Madrid"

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


def _instant(text: str) -> pd.Timestamp:
    """This function reads a date as UTC; without an offset it is Spanish time (summer time if both fit)."""
    stamp = pd.Timestamp(text)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize(ZONE, ambiguous=True)
    return stamp.tz_convert("UTC")


class GroupingApi:
    """
    This class is an ESIOS that groups values as its documentation describes, and records each query.

    Only the values between ``start_date`` and ``end_date`` count. Every
    quarter of an hour is worth 0.25, so a whole hour is worth 1 and a whole
    day 24 (23 or 25 on the days the clock changes); ``average`` gives 0.25.
    A group is dated at its first value, as in the examples of the
    documentation, or at the start of its period.
    """

    def __init__(
        self,
        *,
        first: str = "2020-01-01",
        until: str = "2030-12-31 23:45",
        dated: str = "first value",
    ) -> None:
        """This method sets the first and last value there is, and how groups are dated."""
        self.first = first
        self.until = until
        self.dated = dated
        self.queries: list[dict[str, str]] = []

    def __call__(
        self, request: requests.PreparedRequest
    ) -> tuple[int, dict[str, str], str]:
        """This method answers one request for an indicator."""
        url = urllib.parse.urlsplit(str(request.url))
        query = dict(urllib.parse.parse_qsl(url.query))
        self.queries.append(query)
        start = max(_instant(query["start_date"]), _instant(self.first))
        end = min(_instant(query["end_date"]), _instant(self.until))
        quarters = pd.Series(pd.date_range(start.ceil("15min"), end, freq="15min"))
        quarters = quarters.dt.tz_convert(ZONE)
        step = {"hour": "%Y%m%d%H%z", "day": "%Y%m%d", "month": "%Y%m", "year": "%Y"}
        groups = quarters.groupby(quarters.dt.strftime(step[query["time_trunc"]]))
        average = query.get("time_agg") == "average"
        values = [
            {
                "value": 0.25 if average else len(group) / 4,
                "datetime": self._date(group.iloc[0], query["time_trunc"]),
                "geo_id": 8741,
                "geo_name": "Península",
            }
            for _, group in groups
        ]
        payload = {
            "indicator": {
                "name": "Made-up energy",
                "magnitud": [{"name": "Energía", "id": 13}],
                "values": values,
            }
        }
        return 200, {"Content-Type": "application/json"}, json.dumps(payload)

    def _date(self, stamp: pd.Timestamp, step: str) -> str:
        """This method returns the timestamp of the group that begins at ``stamp``."""
        if self.dated == "period start":
            stamp = stamp.replace(minute=0)
            if step != "hour":
                period = stamp.tz_localize(None).to_period(step[0].upper())
                stamp = period.start_time.tz_localize(ZONE)
        return stamp.isoformat(timespec="milliseconds")


def install_grouping(api: GroupingApi) -> GroupingApi:
    """This function serves ``api`` for every GET (replacing any earlier fake) and returns it."""
    responses.reset()
    responses.add_callback(responses.GET, re.compile(r"https?://.*"), callback=api)
    return api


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
            "magnitud": [{"name": "Precio", "id": 23}],
            "values": rows,
        }
    }
