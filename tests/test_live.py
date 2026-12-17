"""Live smoke test against the real ESIOS API (run with ``pytest -m live``; needs ``ESIOS_TOKEN``)."""

from __future__ import annotations

import os

import pytest

from pyesios import EsiosClient


@pytest.mark.live
def test_live_day_ahead_restriction_cost() -> None:
    """Indicator 884 returns daily values for January 2024."""
    if not os.environ.get("ESIOS_TOKEN"):
        pytest.skip("ESIOS_TOKEN is not set")
    frame = EsiosClient().indicator(
        884, start="2024-01-01", end="2024-01-31", time_trunc="day"
    )
    assert not frame.empty
