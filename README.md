# pyesios

A small, friendly Python client for the **ESIOS API** of Red Eléctrica de España
(the Spanish transmission system operator). It returns tidy `pandas` DataFrames,
caches responses for reproducibility, and keeps your token out of your code.

## Install

Requires Python 3.10 or later.

```bash
uv add git+https://github.com/hmorao95/pyesios.git
# or, with pip:
pip install git+https://github.com/hmorao95/pyesios.git
```

## Token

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
df = client.indicator(600, start="2025-01-01", end="2025-01-31", time_trunc="hour", geo_ids=8741)
```

`indicator(...)` accepts `start`, `end` (`"YYYY-MM-DD"` or ISO), `time_trunc`
(`"hour" | "day" | "month" | "year"`), and `geo_ids`. Pass `as_dataframe=False`
for the raw `indicator` dict, or use `client.raw(path, params)` for any endpoint.

## Some indicators

| id | series |
|----|--------|
| 884 | Day-ahead technical-restriction cost component (€/MWh) |
| 885 | Real-time technical-restriction cost component (€/MWh) |
| 9  | Combined-cycle generation, base day-ahead programme (PBF) |
| 44 | Combined-cycle generation, post-redispatch viable programme (PVP) |

Run `client.search(...)` to discover the rest of the ~1,900-indicator catalog.

## Development

The project uses [uv](https://docs.astral.sh/uv/), [ruff](https://docs.astral.sh/ruff/) and
[ty](https://docs.astral.sh/ty/) from Astral.

```bash
uv sync               # create the environment from uv.lock
uv run ruff format    # format
uv run ruff check     # lint
uv run ty check       # type-check
uv run pytest -q      # test
```

Tests mock the HTTP layer, so they need neither a token nor network access.

## License

MIT © Hugo Morão. Not affiliated with or endorsed by Red Eléctrica de España.
