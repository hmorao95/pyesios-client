# Installation

Requires Python 3.12 or later.

The package is not on PyPI yet, so install it from GitHub with
[uv](https://docs.astral.sh/uv/) or pip:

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

## Optional extras

`polars` adds polars output (`as_polars=True`):

```bash
pip install polars
# or, together with this package from GitHub:
pip install "esios-api[polars] @ git+https://github.com/hmorao95/esios-api.git"
```

This package is not on PyPI, and the PyPI name `esios-api` belongs to an
unrelated project: `pip install "esios-api[polars]"` would install that project.

## Token

The ESIOS `/indicators` endpoint needs a free personal token. Request one by
emailing `consultasios@ree.es`, then expose it as an environment variable:

```bash
export ESIOS_TOKEN=xxxxxxxx        # macOS / Linux
set ESIOS_TOKEN=xxxxxxxx           # Windows (session only)
```

The client reads the token from `ESIOS_TOKEN` (or a `token=` argument). It is
**never written to disk**. A missing token is only an error when a request is
actually made, and the test suite needs none.
