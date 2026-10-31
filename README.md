# esios-api

[![CI](https://github.com/hmorao95/esios-api/actions/workflows/ci.yml/badge.svg)](https://github.com/hmorao95/esios-api/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Checked with mypy](https://img.shields.io/badge/mypy-checked-2a6db2.svg)](https://mypy-lang.org/)
[![pre-commit](https://img.shields.io/badge/pre--commit-enabled-brightgreen?logo=pre-commit)](https://github.com/pre-commit/pre-commit)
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
- Pads bare dates so an end date covers the whole day.
- Retries HTTP 429/5xx answers and network errors with exponential backoff,
  and throttles between requests.
- Caches raw JSON responses on disk for reproducibility.
- Keeps your token out of your code.

## Installation

Requires Python 3.10 or later. Install from GitHub with
[uv](https://docs.astral.sh/uv/):

```bash
uv add git+https://github.com/hmorao95/esios-api.git
# or, with pip:
pip install git+https://github.com/hmorao95/esios-api.git
```

To work on the code instead:

```bash
git clone https://github.com/hmorao95/esios-api.git
cd esios-api
uv sync
```

### Token

The ESIOS `/indicators` endpoint needs a free personal token. Request one by
emailing `consultasios@ree.es`, then expose it as an environment variable:

```bash
export ESIOS_TOKEN=xxxxxxxx        # macOS / Linux
set ESIOS_TOKEN=xxxxxxxx           # Windows (session only)
```

The client reads the token from `ESIOS_TOKEN` (or a `token=` argument). It is
**never written to disk**, and `.gitignore` blocks the usual secret files.

## Usage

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
(`"hour" | "day" | "month" | "year"`), and `geo_ids`. Pass `as_dataframe=False`
for the raw `indicator` dict, or use `client.raw(path, params)` for any endpoint.
Errors raise `EsiosAuthError` (missing or rejected token), `EsiosHTTPError`
(non-retryable HTTP error) or their base class `EsiosError`.

See [`examples/quickstart.py`](examples/quickstart.py) for a runnable script.

### Some indicators

| id | series |
|----|--------|
| 884 | Day-ahead technical-restriction cost component (€/MWh) |
| 885 | Real-time technical-restriction cost component (€/MWh) |
| 9  | Combined-cycle generation, base day-ahead programme (PBF) |
| 44 | Combined-cycle generation, post-redispatch viable programme (PVP) |

Run `client.search(...)` to discover the rest of the catalog.

## Command line

Every method of the CLI is a subcommand; run `uv run pyesios --help` (or
`uv run python -m pyesios --help`). The token comes from `ESIOS_TOKEN`.

| Command | Does |
|---|---|
| `indicators [--text]` | list the indicator catalog (id and name) |
| `search TEXT` | search the catalog by name |
| `indicator ID [--start] [--end] [--time_trunc] [--geo_ids] [--out]` | fetch a time series |
| `raw PATH [--params]` | GET any path and print the JSON |

```bash
uv run pyesios search restricciones
uv run pyesios indicator 884 --start 2024-01-01 --end 2024-12-31 --time_trunc month
uv run pyesios indicator 44 --start 2024-01-01 --end 2024-01-31 --time_trunc day --out pvp.csv
uv run pyesios --cache_dir ~/.cache/esios indicator 9 --start 2024-01-01 --end 2024-01-07
```

A bare `--out` filename is written into the `outputs/` folder (its contents are
gitignored); pass a path with a directory to write elsewhere. A `.json` suffix
writes JSON records, anything else CSV. `--geo_ids` takes one id or a list:
`--geo_ids '[8741,8742]'`.

`--log-level` and `--log-file` work with any command; see [Logging](#logging).

## Logging

The library logs to the `pyesios` logger and stays silent until you attach a
handler. Requests (the URL, which carries no token), HTTP status and timing,
cache hits and throttle sleeps go out at `DEBUG`; retries at `WARNING`; one
summary line per fetch (and per file the CLI writes) at `INFO`. The token
travels only in the `x-api-key` header and is never logged; as a safety net, a
registered token that reaches the `pyesios` or `urllib3.connectionpool` loggers
is masked as `***`.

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

## Development

The project uses [uv](https://docs.astral.sh/uv/), [ruff](https://docs.astral.sh/ruff/),
[ty](https://docs.astral.sh/ty/) and [mypy](https://mypy-lang.org/).

```bash
uv sync
uv run pytest               # network-mocked tests + coverage
uv run pytest -m live       # one smoke test against the real API (needs ESIOS_TOKEN)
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

> Morão, H. (2026). *esios-api* (version 0.1.0). https://github.com/hmorao95/esios-api

## License

MIT. The data are published by Red Eléctrica de España through ESIOS. This
project is not affiliated with or endorsed by Red Eléctrica de España.
