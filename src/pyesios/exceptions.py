"""
Exception types raised by pyesios.

Every error the API or the client raises derives from :class:`EsiosError`.
A ``throttle`` faster than the request limit raises wrapkit's
``RateLimitError``, re-exported here and from :mod:`pyesios`.
"""

from wrapkit.http import RateLimitError

__all__ = ["EsiosAuthError", "EsiosError", "EsiosHTTPError", "RateLimitError"]


class EsiosError(Exception):
    """Base error for pyesios."""


class EsiosAuthError(EsiosError):
    """The ESIOS token is missing or was rejected."""


class EsiosHTTPError(EsiosError):
    """A non-retryable HTTP error was returned by ESIOS."""
