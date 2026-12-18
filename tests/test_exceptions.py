"""This module tests :mod:`pyesios.exceptions`."""

from __future__ import annotations  # For postponed evaluation of annotations

from wrapkit import http  # For wrapkit's rate-limit error

import pyesios  # For the package's re-exports
from pyesios import exceptions  # For the exception classes under test


def test_hierarchy() -> None:
    """This function checks that the exception classes keep their bases and their re-exports."""
    assert issubclass(exceptions.EsiosError, Exception)
    assert issubclass(exceptions.EsiosAuthError, exceptions.EsiosError)
    assert issubclass(exceptions.EsiosHTTPError, exceptions.EsiosError)
    assert exceptions.RateLimitError is http.RateLimitError
    for name in exceptions.__all__:
        assert getattr(pyesios, name) is getattr(exceptions, name)
