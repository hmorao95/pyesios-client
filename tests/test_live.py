"""This module is a live smoke test against the real ESIOS API (run with ``pytest -m live``; needs ``ESIOS_TOKEN``)."""

from __future__ import annotations  # For postponed evaluation of annotations

import os  # For the ESIOS_TOKEN variable

import pytest  # For the live marker and skip

from pyesios import EsiosClient  # For the client under test


@pytest.mark.live
def test_live_day_ahead_restriction_cost() -> None:
    """This function checks that indicator 884 returns daily values for January 2024."""
    if not os.environ.get("ESIOS_TOKEN"):
        pytest.skip("ESIOS_TOKEN is not set")
    frame = EsiosClient().indicator(
        884, start="2024-01-01", end="2024-01-31", time_trunc="day"
    )
    assert not frame.empty
