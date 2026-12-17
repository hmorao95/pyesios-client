"""Tests for :mod:`pyesios.exceptions`."""

from __future__ import annotations

from wrapkit import http

import pyesios
from pyesios import exceptions


def test_hierarchy() -> None:
    """The exception classes keep their bases and their re-exports."""
    assert issubclass(exceptions.EsiosError, Exception)
    assert issubclass(exceptions.EsiosAuthError, exceptions.EsiosError)
    assert issubclass(exceptions.EsiosHTTPError, exceptions.EsiosError)
    assert exceptions.RateLimitError is http.RateLimitError
    for name in exceptions.__all__:
        assert getattr(pyesios, name) is getattr(exceptions, name)
