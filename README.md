# pyesios-client
*This project is independent and not affiliated with or endorsed by Red Eléctrica.*
*It was built to make research data extraction from Red Eléctrica less burdensome and more reproducible: every request is rate-limited and logged.*

[![CI](https://github.com/hmorao95/pyesios-client/actions/workflows/ci.yml/badge.svg)](https://github.com/hmorao95/pyesios-client/actions/workflows/ci.yml)
[![Docs](https://github.com/hmorao95/pyesios-client/actions/workflows/docs.yml/badge.svg)](https://github.com/hmorao95/pyesios-client/actions/workflows/docs.yml)
[![PyPI](https://img.shields.io/pypi/v/pyesios-client.svg)](https://pypi.org/project/pyesios-client/)
[![GitHub release](https://img.shields.io/github/v/release/hmorao95/pyesios-client)](https://github.com/hmorao95/pyesios-client/releases)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Checked with mypy](https://img.shields.io/badge/mypy-checked-2a6db2.svg)](https://mypy-lang.org/)
[![pre-commit](https://img.shields.io/badge/pre--commit-enabled-brightgreen?logo=pre-commit)](https://github.com/pre-commit/pre-commit)
[![zizmor](https://img.shields.io/badge/%F0%9F%8C%88-zizmor-white?labelColor=white)](https://zizmor.sh/)
[![Keep a Changelog](https://img.shields.io/badge/changelog-Keep%20a%20Changelog-orange.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A small, friendly Python client for the **ESIOS API** of Red Eléctrica de España
(the Spanish transmission system operator).

ESIOS publishes about 1,900 indicators on the Spanish electricity system: market
prices, redispatch and technical-restriction costs, generation programmes by
technology, demand and more. This wrapper handles the API's details:

- Searches the indicator catalog by name.
- Fetches an indicator's time series into a tidy `pandas` DataFrame, with the
  `datetime` column parsed to UTC, at hourly, daily, monthly or yearly
  resolution and optionally filtered by geography.
- Treats start and end as inclusive periods: a bare date covers the whole day,
  and a year, quarter or month (`"2005"`, `"2005-Q2"`, `"2005-06"`) the whole
  period, so `end="2005-06"` runs through 2005-06-30 23:59:59.
- Retries HTTP 429/5xx answers and network errors with exponential backoff,
  honouring `Retry-After`, and keeps to one request per second (see
  [Request limits](#request-limits)).
- Caches nothing on disk: every call asks the API.
- Keeps your token out of your code.
- Downloads the operator's daily archive files (such as I90DIA, unit-level
  redispatch by restriction type) without a token.

## Installation

Requires Python 3.12 or later.

```bash
pip install pyesios-client      # or: uv add pyesios-client
```

The import name is `pyesios` and the console script `pyesios-client`. The
package was called `esios-api` before 0.4.0; the PyPI name `esios-api` belongs
to an unrelated project.

To work on the code instead, you need [git](https://git-scm.com/downloads) and
[uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/hmorao95/pyesios-client.git
cd pyesios-client
uv sync
```

### Token

The ESIOS `/indicators` endpoint needs a free personal token. Request one with
the form at <https://www.esios.ree.es/es/token> (or by emailing
`consultasios@ree.es`). The token is issued to you: do not share or commit it.
Expose it as an environment variable:

```bash
export ESIOS_TOKEN=xxxxxxxx        # macOS / Linux
set ESIOS_TOKEN=xxxxxxxx           # Windows (session only)
```

The client reads the token from `ESIOS_TOKEN` (or a `token=` argument). It is
**never written to disk**, and `.gitignore` blocks the usual secret files.

## Usage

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

`indicator(...)` accepts `start`, `end` (`"YYYY-MM-DD"`, ISO, or a year,
quarter or month such as `"2024"`, `"2024-Q2"`, `"2024-06"`), `time_trunc`
(`"hour" | "day" | "month" | "year"`), `time_agg` and `geo_ids`. Both bounds are
inclusive: an end date covers the whole day, and an end year, quarter or month
the whole period (`end="2024-06"` runs through 2024-06-30 23:59:59). Pass
`as_dataframe=False` for the raw `indicator` dict, or use
`client.raw(path, params)` for any endpoint. Errors raise `EsiosAuthError`
(missing or rejected token), `EsiosHTTPError` (non-retryable HTTP error) or
their base class `EsiosError`.

HTTP goes through [`requests`](https://requests.readthedocs.io/). Pass your
own `requests.Session` (proxies, adapters, headers) with
`EsiosClient(session=...)`; it is used as given (one still on requests' default
User-Agent sends the package's). Otherwise the client
creates one with the User-Agent `pyesios-client (+https://github.com/hmorao95/pyesios-client)`.

See [`examples/quickstart.py`](examples/quickstart.py) for a runnable script.

### Archive files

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

### Tidy output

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

### Polars

`as_polars=True` returns a `polars.DataFrame` (with `tidy=True` too). polars is
an optional extra: `pip install "pyesios-client[polars]"` (or
`uv add "pyesios-client[polars]"`).

### Incremental updates

`update_csv` keeps a CSV current: the first run writes the full extract, later
runs fetch again and upsert on the row key (every column except `value` and
`unit`; timestamps compared in UTC). Revised values are overwritten, new rows
appended and rows outside the fetched range kept. It returns only the new or
revised rows and leaves the file untouched when nothing changed. The update is
wrapkit's `update_frame`, so the file is sorted by the key and has the same bytes
on every run. Use the same `tidy` setting on every run: a file of the other
shape raises `wrapkit.incremental.SchemaChangeError`. Use the same `time_trunc`
and `time_agg` too: the file does not record them, so another setting would mix
months and days, or sums and averages. `new_observations` is the file-free version.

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

### Parquet

```python
client.to_parquet("pvp.parquet", 44, start="2024-01-01", end="2024-12-31", tidy=True)
```

### Some indicators

| id | series |
|----|--------|
| 884 | Day-ahead technical-restriction cost component (€/MWh) |
| 885 | Real-time technical-restriction cost component (€/MWh) |
| 9  | Combined-cycle generation, base day-ahead programme (PBF) |
| 44 | Combined-cycle generation, post-redispatch viable programme (PVP) |

Run `client.search(...)` to discover the rest of the catalog.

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

```python
client = EsiosClient(throttle=2.0)  # one request every 2 s
```

## Command line

Every method of the CLI is a subcommand; run `uv run pyesios-client --help` (or
`uv run python -m pyesios --help`). The token comes from `ESIOS_TOKEN`.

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
writes JSON records, `.parquet` Parquet, anything else CSV. `--geo_ids` takes one id or a list:
`--geo_ids '[8741,8742]'`.

`--log-level` and `--log-file` work with any command; see [Logging](#logging).

## Logging

The library logs to the `pyesios` logger and stays silent until you attach a
handler. Requests (the URL, which carries no token), HTTP status and timing
and throttle sleeps go out at `DEBUG`; retries at `WARNING`; one
summary line per fetch (and per file the CLI writes) at `INFO`. The token
travels only in the `x-api-key` header and is never logged; as a safety net, a
registered token that reaches the `pyesios`, `urllib3.connectionpool` or
`urllib3.util.retry` loggers is masked as `***`.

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

## Documentation

A Sphinx documentation site lives under `docs/`: installation, a usage guide,
the API reference generated from the docstrings, a glossary and the changelog.
CI builds it on every push and pull request
([Docs workflow](https://github.com/hmorao95/pyesios-client/actions/workflows/docs.yml),
warnings are errors) and publishes it to
<https://hmorao95.github.io/pyesios-client/> from `main`. To build it locally:

```bash
uv sync --group docs
uv run sphinx-build -W --keep-going -b html docs docs/_build/html
```

then open `docs/_build/html/index.html`.

## Layout

<!-- docs-layout-start -->

The package follows the [layout shared by every wrapkit-based
wrapper](https://github.com/hmorao95/wrapkit#wrapper-layout): `client.py` is
the only module that makes HTTP requests and `cli.py` holds the command line
and its entry point `pyesios.cli:cli`.

```text
src/pyesios/
  __init__.py         Public package interface for `pyesios`.
  __main__.py         Run the command-line interface as `python -m pyesios`.
  _frames.py          Private helpers for the opt-in outputs and the
                      incremental CSV updates.
  cli.py              Command-line interface for `pyesios`, built with
                      python-fire.
  client.py           A thin, dependency-light client for the ESIOS API.
  exceptions.py       Exception types raised by pyesios.
tests/
  conftest.py         Shared pytest fixtures.
  fakes.py            A fake ESIOS behind `responses`, and canned answers, for
                      the tests.
  test_archive.py     Tests for the archive downloads: the client methods and
                      the `archive` command.
  test_cli.py         Tests for `pyesios.cli`; the network is faked throughout.
  test_client.py      Tests for `pyesios.client`; the network is faked
                      throughout.
  test_exceptions.py  Tests for `pyesios.exceptions`.
  test_frames.py      Tests for `pyesios._frames`: tidy output, polars, Parquet
                      and incremental updates.
  test_init.py        Tests for the package interface: exports and versions.
  test_live.py        Live smoke tests against the real ESIOS API (run with
                      `pytest -m live`; the indicator test needs
                      `ESIOS_TOKEN`).
  test_main.py        Tests for `python -m pyesios`.
  test_periods.py     Tests for the periods the client asks for and stores:
                      whole hours, days, months and years.
docs/                 Sphinx site.
```

<!-- docs-layout-end -->

## Development

The project uses [uv](https://docs.astral.sh/uv/), [ruff](https://docs.astral.sh/ruff/),
[ty](https://docs.astral.sh/ty/) and [mypy](https://mypy-lang.org/).

```bash
uv sync
uv run pytest               # network-mocked tests + coverage
uv run pytest -m live       # two smoke tests against the real API (the indicator
                            # one needs ESIOS_TOKEN, the archive one none)
```

Full quality gate (mirrors CI):

```bash
uv run ruff check . && uv run ruff format --check .
uv run codespell src tests README.md CHANGELOG.md
uv run deptry src
uv run interrogate -c pyproject.toml src tests   # docstring coverage >= 95%
uv run mypy
uv run ty check
uv run pytest
```

Tests mock the HTTP layer, so they need neither a token nor network access.

## Citation

If you use this package, please cite it (see [CITATION.cff](CITATION.cff)):

> Morão, H. (2026). *pyesios-client* (version 0.5.0). https://github.com/hmorao95/pyesios-client

## Data and terms

The MIT License covers this code only, not the data. The data come from Red
Eléctrica de España (REE) through e·sios (<https://www.esios.ree.es>), whose
site links to REE's legal notice (<https://www.ree.es/es/aviso-legal>, read
5 December 2026). Under section 5.1 you may view the content and keep a
temporary private copy for personal use. Reproduction is allowed only for
informational, non-commercial purposes, and only if you:

- name Red Eléctrica clearly as the source of the data;
- do not alter the data or distort their meaning;
- state the date of the last update;
- use no logos or trademarks other than those that appear in the content.

Any other reproduction, transformation or distribution, commercial reuse
included, needs REE's express written authorisation. The ESIOS token is
personal to the person who registered it. This repository ships no data: the
test fixtures are synthetic. Not affiliated with or
endorsed by Red Eléctrica de España.
