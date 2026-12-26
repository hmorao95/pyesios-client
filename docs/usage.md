# Usage

## Search, then fetch

Find indicator ids with {py:meth}`~pyesios.EsiosClient.search`, then pull a time
series with {py:meth}`~pyesios.EsiosClient.indicator`.

```python
from pyesios import EsiosClient

client = EsiosClient()  # token from ESIOS_TOKEN

# Find indicator ids by name
client.search("restricciones")[["id", "name"]]

# A monthly time series as a tidy DataFrame (columns: datetime, value, geo_id, ...)
cost = client.indicator(
    884,
    start="2021-01-01",
    end="2025-12-31",
    time_trunc="month",
    time_agg="average",
)

# The day-ahead spot price in Spain (geo id 3 of this indicator), hourly averages
df = client.indicator(
    600,
    start="2025-01-01",
    end="2025-01-31",
    time_trunc="hour",
    time_agg="average",
    geo_ids=3,
)
```

An indicator has its own areas, so look at the `geo_id` and `geo_name` columns of a
short answer before you filter with `geo_ids`. The spot price (600) is given by
country and has no `8741`, the id of the peninsular system in other indicators.
Without `geo_ids` every area comes back, one row per period and area, and not a
national series: five systems for the PVPC tariff (1001), six countries for the spot
price. Choose one before you add up or average the rows.

ESIOS combines the values that fall in one `time_trunc` period as `time_agg`
says: `"sum"` or `"average"`. The client sends `time_agg` only when you give it,
and ESIOS documents `sum` as its default. A sum suits energy (MWh) but not
prices: pass `time_agg="average"` whenever `time_trunc` is coarser than a price's
own step. That includes the default `time_trunc="hour"` for quarter-hourly prices.

ESIOS combines only the values between `start` and `end`. With
`time_trunc="month"`, `start="2024-06-15"` gives the value of 15 to 30 June.
`indicator` and `to_parquet` send the range as given and log a warning when it
cuts the first or last day, month or year. `update_csv` and `new_observations`
ask for whole periods instead (see [Incremental updates](#incremental-updates)).
The period that is still running is partial in either case.

`indicator(...)` accepts `start`, `end` (`"YYYY-MM-DD"` or ISO), `time_trunc`
(`"hour" | "day" | "month" | "year"`), `time_agg` and `geo_ids`. The `datetime` column is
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

## Archive files

The `/archives` endpoint serves the operator's daily files, and it needs **no
token**. Archive `34` is I90DIA: unit-level programmes and redispatch, with the
restriction type of each technical-constraint redispatch (for example `SOT`,
transmission overvoltage, and `COT`, voltage control), published 90 days after
the day. `archive` returns the file's bytes; `save_archive` writes it to a file,
or into a folder under the name ESIOS gives it. A folder is one that exists, or a
name that ends in a slash, which is created if needed.

```python
from pyesios import EsiosClient, EsiosNoFileError

client = EsiosClient()  # no token needed for archives

zipped = client.archive(34, "2026-09-01")  # bytes of the I90DIA zip
client.save_archive("raw/", 34, "2026-09-01")
# -> raw/34-I90DIA-2026-09-01T23-59-59Z+00-00.zip

try:
    client.archive(34, "2030-01-01")
except EsiosNoFileError:
    pass  # ESIOS has no file for that day (not yet published, or none)
```

The day is `YYYY-MM-DD`, a `date` or a `datetime` (cut to its date); `locale`
is `"es"` (default) or `"en"`. ESIOS answers a day without a file with HTTP 200
and a JSON message instead of a file; the client raises `EsiosNoFileError` (a
subclass of `EsiosError`), so a loop over days can skip them. Downloads keep
to the same one request per second and retry rules as the JSON endpoints.

## Tidy output

`tidy=True` (opt-in; the default frame is unchanged) returns a long DataFrame
with exactly the columns `date`, `indicator_id`, `geo_id`, `geo_name`, `value`
and `unit`, the same shape as the author's other API wrappers, so extracts can
be stacked:

```python
tidy = client.indicator(
    884,
    start="2024-01-01",
    end="2024-12-31",
    time_trunc="month",
    time_agg="average",
    tidy=True,
)
```

ESIOS timestamps carry a UTC offset. For sub-daily data (`hour`, ...) `date` is
the period start converted to **UTC, then tz-naive**. For `day`, `month` and
`year` it is the local (Spanish) calendar period start, so a month is dated on
its 1st rather than 23:00 UTC the day before, also when its first value is later.
The default shape keeps the `datetime` ESIOS gives, which in the examples of its
documentation is that of the first value. With `time_trunc=None` (the
indicator's own granularity) timestamps that are all local midnights are dated
the same way; others count as sub-daily. The dimension columns are strings
(codes: `"884"`, `"8741"`), `value` is float64 and `unit` is
`<NA>`: ESIOS names the quantity in Spanish (`magnitud`, such as `Precio`) and gives
no unit. The quantity is in `tidy.attrs["magnitud"]`.

## Polars

`as_polars=True` returns a `polars.DataFrame` (with `tidy=True` too). polars is
an optional extra: `pip install "pyesios-client[polars]"` (or
`uv add "pyesios-client[polars]"`).

## Incremental updates

{py:meth}`~pyesios.EsiosClient.update_csv` keeps a CSV current: the first run
writes the full extract, later runs fetch again and upsert on the row key (every
column except `value` and `unit`; timestamps compared in UTC). Revised values
are overwritten, new rows appended and rows outside the fetched range kept. It
returns only the new or revised rows and leaves the file untouched when nothing
changed. The update is wrapkit's `update_frame`, so the file is sorted by the
key and has the same bytes on every run. Use the same `tidy` setting on every
run: a file of the other shape raises `wrapkit.incremental.SchemaChangeError`.
Use the same `time_trunc` and `time_agg` too: the file does not record them, so
another setting would mix months and days, or sums and averages.
{py:meth}`~pyesios.EsiosClient.new_observations` is the file-free version.

Whole periods are stored, whatever `start` and `end` fall on: the start moves back
to the beginning of its hour, day, month or year, and the end on to the last
instant of its own, or to the end of today while the period is open. If a range of
days, months or years begins after the last one stored, that one is fetched again
in a second request, because it may have been stored before it was over. An hour is
not: where values come every quarter of an hour, begin the next range no later than
the last hour stored.

Without `start`, an update by day, month or year goes on from the last one stored, to
the end of today unless you give `end`. Give a `start` to fetch older values again
that ESIOS may have revised. The first run needs one too, and so does an area in
`geo_ids` that the file does not hold: ESIOS would choose the range, so leaving
`start` out then raises `ValueError`.

A file with rows that a whole period would not replace also raises `ValueError`, such
as one that version 0.5.0 or earlier updated from the middle of a month, or one of
hours that is updated by month: delete it and fetch it again. The reverse, days added
to a file of months, is not noticed.

The rows of the default shape do not name the indicator, so such a file holds one.
It is noted beside the CSV, in `<file>.indicator.json`, and an update for another
indicator raises `ValueError`. Keep the two together when you move, rename or commit
the CSV: a file without its note, such as one from version 0.5.0 or earlier, is taken
for the indicator asked for, with a warning in the log. A tidy file can hold several
indicators and has no note.

```python
client.update_csv("pvp.csv", 44, start="2024-01-01", end="2024-12-31")
client.update_csv("pvp_tidy.csv", 44, start="2024-01-01", end="2024-12-31", tidy=True)
delta = client.new_observations("pvp.csv", 44, start="2024-06-01", end="2024-12-31")
```

## Parquet

```python
client.to_parquet("pvp.parquet", 44, start="2024-01-01", end="2024-12-31", tidy=True)
```

## Retries and throttling

Every request goes through {py:meth}`~pyesios.EsiosClient.raw`, which:

- retries HTTP 429/5xx answers and network errors with exponential backoff
  (`max_retries`, default 3; `retry_backoff`, default 2.0), logging each retry
  at `WARNING`;
- waits its turn before every attempt, retries included, so that requests
  start at least `throttle` seconds apart (default and minimum 1 second; a
  smaller value raises `RateLimitError`; see "Request limits" below);
- waits out a numeric `Retry-After` on a 429 or 503 in full, and does not
  retry when it is over 120 seconds;
- applies `timeout` (default 90 seconds) to each request.

Nothing is cached on disk: every call asks the API. Keep what you need with
`to_parquet`, `update_csv` or the CLI's `--out`.

```python
client = EsiosClient(max_retries=5, throttle=2.0)
```

## Request limits

ESIOS publishes no request limit: its
[API documentation](https://api.esios.ree.es/) names none and the host serves
no robots.txt (read 5 December 2026). This client uses one request per second.

- Every request, retries included, waits until at least one second has passed
  since the previous one started. All clients for the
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

Every method of the CLI is a subcommand; run `uv run pyesios-client --help` (or
`uv run python -m pyesios --help`). The token comes from `ESIOS_TOKEN`; the
`archive` command needs none.

| Command | Does |
|---|---|
| `indicators [--text]` | list the indicator catalog (id and name) |
| `search TEXT` | search the catalog by name |
| `indicator ID [--start] [--end] [--time_trunc] [--time_agg] [--geo_ids] [--out] [--tidy]` | fetch a time series |
| `to-parquet PATH ID [--start] [--end] [--time_trunc] [--time_agg] [--geo_ids] [--tidy]` | write a time series to Parquet |
| `update-csv PATH ID [--start] [--end] [--time_trunc] [--time_agg] [--geo_ids] [--tidy]` | create or incrementally update a CSV |
| `archive ID DAY [--out] [--locale]` | download one day's archive file (no token) |
| `raw PATH [--params]` | GET any path and print the JSON |

```bash
uv run pyesios-client search restricciones
uv run pyesios-client archive 34 2026-09-01   # I90DIA zip into outputs/
uv run pyesios-client indicator 884 --start 2024-01-01 --end 2024-12-31 --time_trunc month --time_agg average
uv run pyesios-client indicator 44 --start 2024-01-01 --end 2024-01-31 --time_trunc day --out pvp.csv
uv run pyesios-client indicator 884 --start 2024 --end 2024 --time_trunc month --time_agg average --tidy --out r.parquet
uv run pyesios-client update-csv pvp.csv 44 --start 2024-01-01 --end 2024-12-31 --time_trunc day
```

A bare `--out` filename is written into the `outputs/` folder (its contents are
gitignored); pass a path with a directory to write elsewhere. A `.json` suffix
writes JSON records, `.parquet` Parquet, anything else CSV. `--geo_ids` takes
one id or a list: `--geo_ids '[8741,8742]'`.

`--log-level` and `--log-file` work with any command; see [Logging](#logging).

## Logging

The library logs to the `pyesios` logger and stays silent until you attach a
handler. Requests (the URL, which carries no token), HTTP status and timing
and throttle sleeps go out at `DEBUG`; retries at `WARNING`; one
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
uv run pyesios-client indicator 884 --start 2024-01-01 --end 2024-01-31 --log-level info

# Also append a full DEBUG log with timestamps (bare names go to outputs/)
uv run pyesios-client --log-file esios.log indicator 44 --start 2024-01-01 --end 2024-01-31 --out pvp.csv
```

`--log-level` takes `debug`, `info`, `warning` (the default, which keeps the
CLI quiet) or `error`. When a command fails, the short error is printed as before
and the full traceback goes to the log (visible with `--log-level debug`, always
kept in `--log-file`).
