# esios-api

A small, friendly Python client for the **ESIOS API** of Red Eléctrica de España
(the Spanish transmission system operator). ESIOS publishes about 1,900
indicators on the Spanish electricity system: market prices, redispatch and
technical-restriction costs, generation programmes by technology, demand and
more. The `pyesios` package searches the indicator catalog by name, fetches an
indicator's time series into a [pandas](https://pandas.pydata.org/) DataFrame
(with an opt-in tidy shape and polars output), writes Parquet, keeps a CSV
current incrementally, retries transient failures, caches raw responses on disk,
and ships a [python-fire](https://github.com/google/python-fire) command-line
interface.

```python
from pyesios import EsiosClient

client = EsiosClient(cache_dir="~/.cache/esios")  # token from ESIOS_TOKEN
client.search("restricciones")[["id", "name"]]
client.indicator(884, start="2021-01-01", end="2025-12-31", time_trunc="month")
```

```{toctree}
:maxdepth: 2
:caption: Guide

installation
usage
```

```{toctree}
:maxdepth: 2
:caption: Reference

api
glossary
changelog
```
