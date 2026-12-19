"""
This module provides the exception types raised by pyesios.

Every error the API or the client raises derives from :class:`EsiosError`.
A ``throttle`` faster than the request limit raises wrapkit's
``RateLimitError``, re-exported here and from :mod:`pyesios`.
"""

from wrapkit.http import RateLimitError  # For re-export of wrapkit's rate-limit error

__all__ = [
    "EsiosAuthError",
    "EsiosError",
    "EsiosHTTPError",
    "EsiosNoFileError",
    "RateLimitError",
]


class EsiosError(Exception):
    """This class is the base error for pyesios."""


class EsiosAuthError(EsiosError):
    """This class signals that the ESIOS token is missing or was rejected."""


class EsiosHTTPError(EsiosError):
    """This class signals that ESIOS returned a non-retryable HTTP error."""


class EsiosNoFileError(EsiosError):
    """This class signals that ESIOS has no archive file for the requested day."""
