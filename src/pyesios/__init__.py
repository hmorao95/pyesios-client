"""
Public package interface for :mod:`pyesios`.

pyesios is a small, friendly Python client for the ESIOS API of Red Eléctrica
de España. The implementation lives in :mod:`pyesios.client` and
:mod:`pyesios.exceptions`; the names most callers need are re-exported here, so
``from pyesios import EsiosClient`` is enough.

Exports:
    EsiosClient: The client for the indicator catalog and time series.
    EsiosError: Base error for pyesios.
    EsiosAuthError: The token is missing or was rejected.
    EsiosHTTPError: A non-retryable HTTP error was returned by ESIOS.
    RateLimitError: A ``throttle`` faster than the request limit was asked for.
    main: Entry point for the ``python-fire`` command-line interface.
"""

from __future__ import annotations

from pyesios.cli import main
from pyesios.client import EsiosClient
from pyesios.exceptions import (
    EsiosAuthError,
    EsiosError,
    EsiosHTTPError,
    RateLimitError,
)

__all__ = [
    "EsiosAuthError",
    "EsiosClient",
    "EsiosError",
    "EsiosHTTPError",
    "RateLimitError",
    "main",
]

#: The package version (kept equal to pyproject.toml and CITATION.cff).
__version__ = "0.4.0"
