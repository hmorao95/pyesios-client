# Glossary

```{glossary}
indicator
  One ESIOS series, identified by a numeric id (e.g. `884`, the day-ahead
  technical-restriction cost component). Find ids with
  {py:meth}`~pyesios.EsiosClient.search` or
  {py:meth}`~pyesios.EsiosClient.indicators`; fetch one with
  {py:meth}`~pyesios.EsiosClient.indicator`.

time_trunc
  The resolution ESIOS aggregates an indicator to: `hour`, `day`, `month` or
  `year`.

time_agg
  How ESIOS combines the values in one `time_trunc` period: `sum` (its
  documented default) or `average`, the one to ask for with prices.

geo id
  A numeric geography code; an indicator's values can be filtered to one or more
  with `geo_ids` (e.g. `8741`, peninsular Spain).

magnitud
  The indicator's unit as ESIOS reports it (e.g. `€/MWh`); it becomes the
  `unit` column of the tidy shape.

token
  The free personal ESIOS API key, read from `ESIOS_TOKEN` or passed as
  `token=`. It is sent in the `x-api-key` header and never logged or written to
  disk.

tidy shape
  The long frame shared by the author's API wrappers: `date`, `indicator_id`,
  `geo_id`, `geo_name`, `value`, `unit`. Requested with `tidy=True`.
```
