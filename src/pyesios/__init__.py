"""
This module provides the public package interface for :mod:`pyesios`.

pyesios is a small, friendly Python client for the ESIOS API of Red Eléctrica
de España. The implementation lives in :mod:`pyesios.client` and
:mod:`pyesios.exceptions`; the names most callers need are re-exported here, so
``from pyesios import EsiosClient`` is enough.

Exports:
    EsiosClient: The client for the indicator catalog, time series and
        archive files.
    EsiosError: Base error for pyesios.
    EsiosAuthError: The token is missing or was rejected.
    EsiosHTTPError: A non-retryable HTTP error was returned by ESIOS.
    EsiosNoFileError: ESIOS has no archive file for the requested day.
    RateLimitError: A ``throttle`` faster than the request limit was asked for.
    main: Entry point for the ``python-fire`` command-line interface.
"""

from __future__ import annotations  # For postponed evaluation of annotations

from pyesios.cli import main  # For re-export as the console-script entry point
from pyesios.client import EsiosClient  # For re-export of the client
from pyesios.exceptions import (
    EsiosAuthError,  # For re-export of the token error
    EsiosError,  # For re-export of the base error
    EsiosHTTPError,  # For re-export of the HTTP error
    EsiosNoFileError,  # For re-export of the missing-archive-file error
    RateLimitError,  # For re-export of the rate-limit error
)

__all__ = [
    "EsiosAuthError",
    "EsiosClient",
    "EsiosError",
    "EsiosHTTPError",
    "EsiosNoFileError",
    "RateLimitError",
    "main",
]

#: The package version (kept equal to pyproject.toml and CITATION.cff).
__version__ = "0.6.0"
