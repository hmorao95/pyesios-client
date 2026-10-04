"""pyesios: a small, friendly Python client for the ESIOS API (Red Eléctrica de España)."""

from .client import EsiosClient
from .exceptions import EsiosAuthError, EsiosError, EsiosHTTPError

__all__ = ["EsiosClient", "EsiosError", "EsiosAuthError", "EsiosHTTPError"]
__version__ = "0.1.0"
