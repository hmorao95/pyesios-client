# Usage

## Search, then fetch

Find indicator ids with {py:meth}`~pyesios.EsiosClient.search`, then pull a time
series with {py:meth}`~pyesios.EsiosClient.indicator`.

```python
from pyesios import EsiosClient

client = EsiosClient(cache_dir="~/.cache/esios")  # token from ESIOS_TOKEN

# Find indicator ids by name
client.search("restricciones")[["id", "name"]]

# A monthly time series as a tidy DataFrame (columns: datetime, value, geo_id, ...)
cost = client.indicator(884, start="2021-01-01", end="2025-12-31", time_trunc="month")

# Filter to peninsular Spain (geo id 8741), hourly
df = client.indicator(
    600, start="2025-01-01", end="2025-01-31", time_trunc="hour", geo_ids=8741
)
```

`indicator(...)` accepts `start`, `end` (`"YYYY-MM-DD"` or ISO), `time_trunc`
(`"hour" | "day" | "month" | "year"`), and `geo_ids`. The `datetime` column is
parsed to UTC, and a bare end date is padded so it covers the whole day. Pass
`as_dataframe=False` for the raw `indicator` dict, or use
{py:meth}`client.raw(path, params) <pyesios.EsiosClient.raw>` for any endpoint.
Errors raise {py:class}`~pyesios.EsiosAuthError` (missing or rejected token),
{py:class}`~pyesios.EsiosHTTPError` (non-retryable HTTP error) or their base
class {py:class}`~pyesios.EsiosError`.

Some indicators:

| id | series |
|----|--------|
| 884 | Day-ahead technical-restriction cost component (€/MWh) |
| 885 | Real-time technical-restriction cost component (€/MWh) |
| 9  | Combined-cycle generation, base day-ahead programme (PBF) |
| 44 | Combined-cycle generation, post-redispatch viable programme (PVP) |

Run `client.search(...)` to discover the rest of the catalog.

## Tidy output

`tidy=True` (opt-in; the default frame is unchanged) returns a long DataFrame
with exactly the columns `date`, `indicator_id`, `geo_id`, `geo_name`, `value`
and `unit`, the same shape as the author's other API wrappers, so extracts can
be stacked:

```python
tidy = client.indicator(
    884, start="2024-01-01", end="2024-12-31", time_trunc="month", tidy=True
)
```

ESIOS timestamps carry a UTC offset. For sub-daily data (`hour`, ...) `date` is
the period start converted to **UTC, then tz-naive**. For `day`, `month` and
`year` it is the local (Spanish) calendar period start, so a month is dated on
its 1st rather than 23:00 UTC the day before. With `time_trunc=None` (the
indicator's own granularity) timestamps that are all local midnights are dated
the same way; others count as sub-daily. The dimension columns are strings
(codes: `"884"`, `"8741"`), `value` is float64 and `unit` is the indicator's
`magnitud` (e.g. `€/MWh`), `<NA>` when ESIOS gives none.

## Polars

`as_polars=True` returns a `polars.DataFrame` (with `tidy=True` too). polars is
an optional extra: `pip install "esios-api[polars]"` (or the same extra with
`uv add`).

## Incremental updates

{py:meth}`~pyesios.EsiosClient.update_csv` keeps a CSV current: the first run
writes the full extract, later runs fetch again and upsert on the row key (every
column except `value` and `unit`; timestamps compared in UTC). Revised values
are overwritten, new rows appended and rows outside the fetched range kept. It
returns only the new or revised rows and leaves the file untouched when nothing
changed. {py:meth}`~pyesios.EsiosClient.new_observations` is the file-free
version.

```python
client.update_csv("pvp.csv", 44, start="2024-01-01", end="2024-12-31")
client.update_csv("pvp_tidy.csv", 44, start="2024-01-01", end="2024-12-31", tidy=True)
delta = client.new_observations("pvp.csv", 44, start="2024-06-01", end="2024-12-31")
```

## Parquet

```python
client.to_parquet("pvp.parquet", 44, start="2024-01-01", end="2024-12-31", tidy=True)
```

## Retries, throttling and caching

Every request goes through {py:meth}`~pyesios.EsiosClient.raw`, which:

- retries HTTP 429/5xx answers and network errors with exponential backoff
  (`max_retries`, default 3; `retry_backoff`, default 2.0), logging each retry
  at `WARNING`;
- waits its turn before every attempt, retries included, so that requests
  start at least `throttle` seconds apart (default and minimum 1 second; a
  smaller value raises `RateLimitError`; see "Request limits" below);
- waits out a numeric `Retry-After` on a 429 or 503 in full, and does not
  retry when it is over 120 seconds;
- caches the decoded JSON on disk when `cache_dir` is given, for
  reproducibility (no cache by default; a request that ends less than a
  week ago, or has no end date, is always fetched again);
- applies `timeout` (default 90 seconds) to each request.

```python
client = EsiosClient(cache_dir="~/.cache/esios", max_retries=5, throttle=2.0)
```

## Request limits

ESIOS publishes no request limit: its
[API documentation](https://api.esios.ree.es/) names none and the host serves
no robots.txt (read 5 December 2026). This client uses one request per second.

- Every request, retries included, waits until at least one second has passed
  since the previous one started. Cache hits do not wait. All clients for the
  same host in one process share this spacing, threads included.
- `throttle` sets the spacing in seconds. The default (`None`, or `0`) is the
  one second; a larger value slows down. A smaller value (faster than one
  request per second) raises `RateLimitError` when the client is built. The
  spacing cannot be turned off.
- A 429 or 503 with a numeric `Retry-After` is retried only after that many
  seconds, in full; a `Retry-After` over 120 seconds is not waited out and
  the error is raised. There is no daily quota, so `QuotaExhausted` is never
  raised.
- Separate processes do not coordinate: two scripts running at once each send
  up to one request per second.

## Command line

Every method of the CLI is a subcommand; run `uv run pyesios --help` (or
`uv run python -m pyesios --help`). The token comes from `ESIOS_TOKEN`.

| Command | Does |
|---|---|
| `indicators [--text]` | list the indicator catalog (id and name) |
| `search TEXT` | search the catalog by name |
| `indicator ID [--start] [--end] [--time_trunc] [--geo_ids] [--out] [--tidy]` | fetch a time series |
| `to-parquet PATH ID [--start] [--end] [--time_trunc] [--geo_ids] [--tidy]` | write a time series to Parquet |
| `update-csv PATH ID [--start] [--end] [--time_trunc] [--geo_ids] [--tidy]` | create or incrementally update a CSV |
| `raw PATH [--params]` | GET any path and print the JSON |

```bash
uv run pyesios search restricciones
uv run pyesios indicator 884 --start 2024-01-01 --end 2024-12-31 --time_trunc month
uv run pyesios indicator 44 --start 2024-01-01 --end 2024-01-31 --time_trunc day --out pvp.csv
uv run pyesios --cache_dir ~/.cache/esios indicator 9 --start 2024-01-01 --end 2024-01-07
uv run pyesios indicator 884 --start 2024 --end 2024 --time_trunc month --tidy --out r.parquet
uv run pyesios update-csv pvp.csv 44 --start 2024-01-01 --end 2024-12-31 --time_trunc day
```

A bare `--out` filename is written into the `outputs/` folder (its contents are
gitignored); pass a path with a directory to write elsewhere. A `.json` suffix
writes JSON records, `.parquet` Parquet, anything else CSV. `--geo_ids` takes
one id or a list: `--geo_ids '[8741,8742]'`.

`--log-level` and `--log-file` work with any command; see [Logging](#logging).

## Logging

The library logs to the `pyesios` logger and stays silent until you attach a
handler. Requests (the URL, which carries no token), HTTP status and timing,
cache hits and throttle sleeps go out at `DEBUG`; retries at `WARNING`; one
summary line per fetch (and per file the CLI writes) at `INFO`. The token
travels only in the `x-api-key` header and is never logged; as a safety net, a
registered token that reaches the library's loggers is masked as `***`.

```python
import logging

logging.basicConfig(format="%(asctime)s %(name)s %(levelname)s %(message)s")
logging.getLogger("pyesios").setLevel(logging.INFO)
```

On the command line, two flags work with any command (before or after it):

```bash
# Colored log lines on stderr; stdout keeps only the command's output
uv run pyesios indicator 884 --start 2024-01-01 --end 2024-01-31 --log-level info

# Also append a full DEBUG log with timestamps (bare names go to outputs/)
uv run pyesios --log-file esios.log indicator 44 --start 2024-01-01 --end 2024-01-31 --out pvp.csv
```

`--log-level` takes `debug`, `info`, `warning` (the default, which keeps the
CLI quiet) or `error`. When a command fails, the short error is printed as before
and the full traceback goes to the log (visible with `--log-level debug`, always
kept in `--log-file`).
