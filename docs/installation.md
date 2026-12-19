# Installation

Requires Python 3.12 or later.

```bash
pip install pyesios-client      # or: uv add pyesios-client
```

The import name is `pyesios` and the console script `pyesios-client`.

To work on the code instead:

```bash
git clone https://github.com/hmorao95/pyesios-client.git
cd pyesios-client
uv sync
```

## Optional extras

`polars` adds polars output (`as_polars=True`):

```bash
pip install "pyesios-client[polars]"
```

The package was called `esios-api` before 0.4.0. That name on PyPI belongs to an
unrelated project, so do not install `esios-api`.

## Token

The ESIOS `/indicators` endpoint needs a free personal token. Request one with
the form at <https://www.esios.ree.es/es/token> (or by emailing
`consultasios@ree.es`). The token is issued to you: do not share or commit it.
Expose it as an environment variable:

```bash
export ESIOS_TOKEN=xxxxxxxx        # macOS / Linux
set ESIOS_TOKEN=xxxxxxxx           # Windows (session only)
```

The client reads the token from `ESIOS_TOKEN` (or a `token=` argument). It is
**never written to disk**. A missing token is only an error when a request is
actually made, and the test suite needs none.
