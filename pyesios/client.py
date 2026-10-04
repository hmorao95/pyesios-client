"""A thin, dependency-light client for the ESIOS API.

ESIOS (``https://api.esios.ree.es``) is the public information system of the
Spanish transmission system operator, Red Eléctrica de España. Its
``/indicators`` endpoint needs a free personal token, requested by email from
``consultasios@ree.es``. The token is read from the ``ESIOS_TOKEN`` environment
variable or passed to :class:`EsiosClient`; it is never written to disk.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .exceptions import EsiosAuthError, EsiosError, EsiosHTTPError

DEFAULT_BASE_URL = "https://api.esios.ree.es"
_ACCEPT = "application/json; application/vnd.esios-api-v2+json"


def _fmt(value, *, end_of_day):
    """Coerce a date/datetime into the ISO string ESIOS expects."""
    text = str(value)
    if "T" in text:
        return text
    if len(text) == 10:  # a bare YYYY-MM-DD
        return text + ("T23:59:59" if end_of_day else "T00:00:00")
    return text


class EsiosClient:
    """Client for the ESIOS API.

    Parameters
    ----------
    token:
        The ESIOS API token. If omitted, the ``ESIOS_TOKEN`` environment
        variable is used. A missing token is only an error when a request is
        actually made.
    base_url:
        API root, overridable for testing.
    cache_dir:
        If given, raw JSON responses are cached there for reproducibility.
    timeout, max_retries, retry_backoff, throttle:
        Networking knobs. Retries cover HTTP 429/5xx with exponential backoff.
    """

    def __init__(
        self,
        token=None,
        *,
        base_url=DEFAULT_BASE_URL,
        cache_dir=None,
        timeout=90,
        max_retries=3,
        retry_backoff=2.0,
        throttle=0.4,
    ):
        self._token = token or os.environ.get("ESIOS_TOKEN")
        self.base_url = base_url.rstrip("/")
        self.cache_dir = Path(cache_dir).expanduser() if cache_dir else None
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.throttle = throttle

    # -- low level ---------------------------------------------------------
    def _headers(self):
        if not self._token:
            raise EsiosAuthError(
                "No ESIOS token. Pass token=... or set the ESIOS_TOKEN "
                "environment variable (request a free token from "
                "consultasios@ree.es)."
            )
        return {
            "x-api-key": self._token,
            "Accept": _ACCEPT,
            "Content-Type": "application/json",
        }

    def raw(self, path, params=None, *, cache_key=None):
        """GET an arbitrary ESIOS path and return the decoded JSON ``dict``."""
        cache_file = None
        if self.cache_dir and cache_key:
            cache_file = self.cache_dir / f"{cache_key}.json"
            if cache_file.exists():
                return json.loads(cache_file.read_text(encoding="utf-8"))
        url = f"{self.base_url}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        req = urllib.request.Request(url, headers=self._headers())
        data = self._urlopen(req)
        if cache_file is not None:
            cache_file.write_text(json.dumps(data), encoding="utf-8")
        return data

    def _urlopen(self, req):
        last = None
        for attempt in range(self.max_retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    payload = json.load(resp)
                if self.throttle:
                    time.sleep(self.throttle)
                return payload
            except urllib.error.HTTPError as exc:
                if exc.code == 401:
                    raise EsiosAuthError("ESIOS rejected the token (HTTP 401).") from exc
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    time.sleep(self.retry_backoff**attempt)
                    last = exc
                    continue
                raise EsiosHTTPError(f"ESIOS returned HTTP {exc.code} for {req.full_url}") from exc
            except urllib.error.URLError as exc:
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff**attempt)
                    last = exc
                    continue
                raise EsiosError(f"ESIOS request failed: {exc}") from exc
        raise EsiosError(f"ESIOS request failed after retries: {last}")

    # -- catalog -----------------------------------------------------------
    def indicators(self, text=None, *, as_dataframe=True):
        """List indicators, optionally filtered by a free-text ``text`` search."""
        params = {"text": text} if text else None
        rows = self.raw("/indicators", params).get("indicators", [])
        if not as_dataframe:
            return rows
        import pandas as pd

        return pd.DataFrame(rows)

    # A friendlier alias for a filtered catalog lookup.
    def search(self, text, *, as_dataframe=True):
        """Search the indicator catalog by name (e.g. ``"restricciones"``)."""
        return self.indicators(text=text, as_dataframe=as_dataframe)

    # -- time series -------------------------------------------------------
    def indicator(
        self,
        indicator_id,
        *,
        start=None,
        end=None,
        time_trunc="hour",
        geo_ids=None,
        as_dataframe=True,
        **extra,
    ):
        """Fetch one indicator's time series.

        Parameters
        ----------
        indicator_id:
            Numeric ESIOS indicator id (e.g. ``884`` for the day-ahead
            technical-restriction cost, ``9``/``44`` for combined-cycle PBF/PVP).
        start, end:
            Dates as ``"YYYY-MM-DD"`` (or full ISO datetimes).
        time_trunc:
            One of ``"hour"``, ``"day"``, ``"month"``, ``"year"``.
        geo_ids:
            An id or iterable of ESIOS geo ids (e.g. ``8741`` for peninsular
            Spain). Omit for the national series.
        as_dataframe:
            Return a tidy :class:`pandas.DataFrame` (default) or the raw
            ``indicator`` dict.
        """
        params = {}
        if start is not None:
            params["start_date"] = _fmt(start, end_of_day=False)
        if end is not None:
            params["end_date"] = _fmt(end, end_of_day=True)
        if time_trunc:
            params["time_trunc"] = time_trunc
        if geo_ids is not None:
            params["geo_ids[]"] = (
                list(geo_ids) if isinstance(geo_ids, (list, tuple, set)) else geo_ids
            )
        params.update(extra)

        cache_key = None
        if self.cache_dir:
            cache_key = (
                f"ind_{indicator_id}_{params.get('start_date', '')[:10]}"
                f"_{params.get('end_date', '')[:10]}_{time_trunc}"
            )
        ind = self.raw(f"/indicators/{indicator_id}", params, cache_key=cache_key).get(
            "indicator", {}
        )
        if not as_dataframe:
            return ind

        import pandas as pd

        df = pd.DataFrame(ind.get("values", []))
        if not df.empty and "datetime" in df:
            df["datetime"] = pd.to_datetime(df["datetime"], utc=True, errors="coerce")
        df.attrs["indicator_id"] = indicator_id
        df.attrs["name"] = ind.get("name")
        return df
