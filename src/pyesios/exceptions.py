"""Exception types raised by pyesios."""


class EsiosError(Exception):
    """Base error for pyesios."""


class EsiosAuthError(EsiosError):
    """The ESIOS token is missing or was rejected."""


class EsiosHTTPError(EsiosError):
    """A non-retryable HTTP error was returned by ESIOS."""
