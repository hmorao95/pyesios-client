# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com),
and this project adheres to [Semantic Versioning](https://semver.org).

## [Unreleased]

## [0.6.0] - 2026-12-26

### Fixed

- `update_csv` spoiled a stored day, month or year when a later run began or ended
  inside it, for example with a start 45 days back and `time_trunc="month"`: ESIOS
  combines only the values between the two dates. The part of the month was stored
  in a second row, or replaced the whole month, without a message, and
  `new_observations` reported it as new. Both now ask for whole periods: the start
  moves back to the beginning of its hour, day, month or year and the end on to the
  last instant, or to the end of today while the period is open. If the range begins
  after the last day, month or year stored, that one is fetched again in a second
  request, so it does not stay partial.
- With `time_trunc` `day`, `month` or `year` and no `start`, `update_csv` and
  `new_observations` left the range to ESIOS, which need not cover whole periods. They
  now go on from the last day, month or year stored, to the end of today unless `end`
  is given. When the file has no row of the indicator, or of an area in `geo_ids`, they
  raise `ValueError`: a first run needs a `start`.
- `indicator` and `to_parquet` still send the range as given, and now log a warning
  when it cuts the first or last day, month or year.
- In the tidy shape a day, month or year is dated on its start, as documented. It had
  the time of its first value, so a month asked for from the 15th was dated on the
  15th, and two indicators for the same months could have different dates.
- `unit` in the tidy shape held the quantity, such as `Precio`, since ESIOS's
  `magnitud` was taken for a unit. ESIOS's answer has no unit, so `unit` is now
  missing, and the quantity is in the frame's `attrs["magnitud"]`. The next
  `update_csv` of a tidy file empties the unit of the rows of its indicator; these
  do not count as changed rows. Fetch tidy Parquet files again.
- The example for the spot price (indicator 600) asked for the area 8741, which that
  indicator does not have, and left out `time_agg="average"`, which quarter-hourly
  prices need. It now asks for Spain, 3. If you copied it with another area, check
  that you averaged. The documentation also said that leaving out `geo_ids` gives the
  national series: it gives every area of the indicator, so a sum over all rows
  counts each period several times.
- `save_archive("raw/", ...)`, the README's example, wrote a file called `raw` when
  there was no such folder, and each further day replaced it. A name that ends in a
  slash is now a folder and is created. The command `archive --out raw` wrote to
  `outputs/raw` although a folder `raw` was there; it now writes into the folder.
  Days saved to a missing folder have to be downloaded again, except the last.
- `update_csv` overwrote or mixed the rows of a file when it was called for another
  indicator, since the rows of the default shape do not name it. The indicator is now
  noted beside the CSV, in `<file>.indicator.json`, and another one raises
  `ValueError` before anything is fetched. A file without the note, from version
  0.5.0 or earlier, still updates: it is taken for the indicator asked for, with a
  warning. If one was ever updated for two indicators, delete it and fetch it again:
  nothing in it shows which rows belong to which. `new_observations` refuses a file of
  another indicator too, and a DataFrame that `indicator` returned for another one.
  Tidy files are not affected.
- With `geo_agg`, a period whose value gained an area after it had been stored got a
  second row beside the old one: `geo_ids`, the areas that contributed, counted as
  part of the row's key. It now revises the stored value. A file with two values for
  one period raises `ValueError`: delete it and fetch it again.
- `geo_ids` given as a generator or a `map` was sent as its description
  (`<generator object ...>`). Any collection is now sent as a list. An empty one, or
  blank text, returned every area of the indicator; it now raises `ValueError`.
- An indicator id taken from a DataFrame (`indicators()["id"].iloc[0]`), a NumPy
  integer, stopped `to_parquet` with a `TypeError`.
- The commands `search` and `indicators --text` read text with a comma as a list and
  `1e3` as a number. They now send it as typed.
- A `wrapkit` snapshot can be replayed without a token. Recording one still needs it.
- A start or end written `YYYYMMDD` is read as that day, and as an end covers all of
  it. It was sent as it stood.
- **Files to fetch again**, because of the faults above (every version up to 0.5.0):
  - **CSVs updated with `time_trunc` `day`, `month` or `year` and a start or end
    inside such a period, or without a start.** Look for two rows in one month (or
    day, or year), or for one that is too low. An update now raises `ValueError` for a
    file with two rows in one period, or with a tidy date that is not the start of its
    period: delete it and fetch it again. A partial value that is dated on the start
    of its period cannot be told from a whole one: run one update whose `start` lies
    on or before the first doubtful period, which puts it right. Files updated with
    the same start on every run have whole periods except perhaps the first and the
    last one. So have files updated from the 1st of a month (for days: with dates that
    have no time of day), except also for any that was stored before it was over and
    that no later run covered.
  - **Tidy files made with these steps from inside a period**: their first date is
    not the start of its period. Fetch them again from the beginning of it.
  - **CSVs with `time_trunc="hour"`** of a series with values every quarter of an
    hour, if a start or end lay inside an hour, as `datetime.now()` does: that hour
    can be partial, or have a second row that is not on the hour. These are not
    detected. Delete the file and fetch it again.
  - Named above: tidy Parquet files (a word such as `Precio` in `unit`), files updated
    for two indicators or holding two values for one period, and archive days saved to
    a folder that did not exist.

### Changed

- The lock file for development moves to wrapkit 0.11.8. The supported range is
  unchanged.

## [0.5.0] - 2026-12-24

### Added

- `EsiosClient.indicator` takes `time_agg` (`"sum"` or `"average"`): how ESIOS
  combines the values in one `time_trunc` period. The `indicator`, `to-parquet`
  and `update-csv` commands take `--time_agg`, and `to_parquet`,
  `new_observations` and `update_csv` pass it on. It is sent only when given, so
  existing calls send the same request as before.

  ESIOS documents `sum` as its default, so a price fetched at a `time_trunc`
  coarser than its own step without `time_agg` is the sum of the prices, not
  their average. The README's monthly example for indicator 884 (€/MWh) had
  this problem and now asks for `time_agg="average"`. If you have files made
  that way, delete them and fetch them again with `time_agg="average"`.

### Changed

- `update_csv` runs on wrapkit's shared update, `update_frame`, instead of this
  package's own merge and write. What it adds, keeps and returns is unchanged,
  but:
  - the CSV is written through `wrapkit.io.write_frame` rather than
    `DataFrame.to_csv`, so the same extract has the same bytes on every run and
    operating system (`\n` line endings), and the first run's file is sorted by
    the key like later runs';
  - a stored file with other columns (the tidy shape against the default one)
    raises `wrapkit.incremental.SchemaChangeError`, a `ValueError`, instead of
    the earlier `ValueError` asking whether the file was written in the other
    shape, and the file is left as it was.
- Require wrapkit 0.11 (`wrapkit>=0.11,<0.12`). Nothing changes for users of this package: 0.11 adds a shared update engine (`wrapkit.incremental.update_frame`) that a later release may use.

## [0.4.0] - 2026-12-19

### Changed

- **Breaking:** renamed from `esios-api` to `pyesios-client`: the repository
  (now https://github.com/hmorao95/pyesios-client), the distribution and the
  console script (`pyesios-client`, was `pyesios`). The import name stays
  `pyesios`. The PyPI name `esios-api` belongs to an unrelated project; this
  is the first release on PyPI. The User-Agent is now
  `pyesios-client (+https://github.com/hmorao95/pyesios-client)`.
- The polars hint now says `pip install "pyesios-client[polars]"`.
- A published GitHub release now publishes to PyPI; the docs deploy to GitHub
  Pages from `main`; CI runs the tests on Python 3.12 and 3.13 and spell-checks
  `docs/` too.
- The README's "Data and terms" adds REE's fourth reuse condition (no logos or
  trademarks beyond those in the content), says commercial reuse needs REE's
  written authorisation and that the token is personal. The token instructions
  point to the request form at https://www.esios.ree.es/es/token.

### Added

- `EsiosClient.archive(archive_id, day)` and `save_archive(path, archive_id,
  day)` download one day's file from the `/archives` endpoint, such as archive
  34 (I90DIA: unit-level redispatch by restriction type). No token is needed;
  one is sent when the client has it. The download goes through the same
  throttle, retries and same-host redirect rule as every other request. A day
  without a file, which ESIOS answers with HTTP 200 and a JSON message, raises
  the new `EsiosNoFileError` (an `EsiosError`). `save_archive` into a folder
  keeps ESIOS's file name, reduced to its last path component. New CLI command
  `archive ID DAY`.

### Fixed

- Tests marked `live` now reach the network; the autouse offline fixture had
  blocked them, so `pytest -m live` failed even with `ESIOS_TOKEN` set.

### Security

- The polars hint no longer says `pip install "esios-api[polars]"`. The PyPI
  name `esios-api` belongs to an unrelated project, so that command installed
  someone else's package. The `ImportError`, the README and the docs now say
  `pip install polars`, or name the extra on the GitHub URL.
- Redirects are followed only within `base_url`'s scheme and host (at most
  five). requests forwarded the `x-api-key` header to any host a redirect
  named, https to http included; a redirect elsewhere is now an
  `EsiosHTTPError`.
- `raw()` (and `pyesios raw`) refuses a path that does not start with `/`:
  `@host/...` or `.host/...` sent the request, token included, to another
  host. It also refuses a `base_url` changed after construction to another
  host.
- `base_url` must be `https`; plain `http` is accepted only for localhost.

### Changed

- Every import carries a comment on what the module uses it for, and every
  docstring summary starts with "This module", "This class", "This method" or
  "This function".
- Require wrapkit 0.10 (`wrapkit>=0.10,<0.11`). Every answer the client
  receives is now recorded with its time and hashes, and the client can record
  and replay snapshots; files written through `wrapkit.io.write_frame` are now
  the same bytes on every run and OS (CSV with `\n` line endings).
- Require wrapkit 0.9 (`wrapkit>=0.9,<0.10`).
- Require wrapkit 0.8 (`wrapkit>=0.8,<0.9`).
- `EsiosClient` is built on wrapkit's `BaseClient`, which now provides the
  session handling, the User-Agent, the timeout, the throttle, the retry loop
  and the `x-api-key` header with its masking; the hand-written retry loop is
  gone. The backoff (`retry_backoff ** k` seconds, no jitter, a numeric
  `Retry-After` on a 429 or 503 waited out in full instead), the retry
  WARNING lines, the error for a `Retry-After` over 120 s and the one for a
  negative `max_retries` are kept through wrapkit 0.8's retry hooks. The
  constructor, `raw`, the data methods, the exceptions and their messages,
  the documented log lines, the rate limit and the CLI are unchanged. Small
  differences:
  - `repr(client)` reads
    `EsiosClient(base_url='https://api.esios.ree.es', api_key=set, timeout=90)`
    instead of the default object `repr`;
  - the client gains `close()`, `with` support, and `user_agent`, `retries`
    and `connect_timeout` attributes; `session` is a property, still
    assignable;
  - an `EsiosError` for a request that could not be sent no longer has the
    `requests` error chained as its cause; a network error whose text quotes
    the token now gets the message that names only the error type, as other
    request errors already did;
  - a caller's session that still has requests' default User-Agent
    (`python-requests/x.y`) now sends the package's instead; a caller's
    session with a User-Agent of its own keeps it;
  - with a negative `max_retries` the DEBUG request line is no longer logged
    before the `EsiosError`.
- The client uses what wrapkit 0.9 adds in place of its own code: the backoff
  is a plain `RetryPolicy` whose `growth` is `retry_backoff` (0.9 accepts one
  below 1), the retry rules are rebuilt for every request by
  `live_retry_policy`, the session the client creates gets the User-Agent
  through `session_user_agent`, the DEBUG answer line (`HTTP 200 in 0.12s`)
  is worded by `_describe_answer`, so it is no longer logged next to
  wrapkit's own, and the "not retrying" in the error for a `Retry-After`
  over 120 s comes from the give-up wrapkit reports, on the last attempt
  too (`give_up_on_last`). `raw` no longer unlinks a transport error from
  the `requests` error by hand: wrapkit 0.9 raises it with neither a cause
  nor a context. Waits, retries, log lines and errors are otherwise
  unchanged. One difference: a `retry_backoff` of 0 or less (or NaN) now
  raises `ValueError` when the client is created, or at the next request
  when it is set later; it used to be accepted, with odd waits after the
  first 1 s (a negative one failed the request).
- Require wrapkit 0.7 (`wrapkit>=0.7,<0.8`).
- Require wrapkit 0.6 (`wrapkit>=0.6,<0.7`), whose `write_frame`
  refuses Excel output to a `.xls` name instead of writing an `.xlsx`
  workbook under it.
- Moved further towards the standard wrapper layout: the console script now
  targets `pyesios.cli:cli`, which runs `main()` and writes UTF-8 when its
  output is piped; `exceptions.py` also re-exports `RateLimitError`; the
  single test file is split into one `test_<module>.py` per module. Public
  imports from `pyesios` and the CLI's commands and flags are unchanged.
- **Breaking:** Python 3.12 is now the minimum supported version (3.10
  reached end of life in October 2026); 3.10 and 3.11 users keep the last
  release that supports them. CI tests 3.12 and 3.13.
- Lock refreshed; soupsieve 4.x (security fixes).
- Requests now keep to one request per second, enforced by a shared
  `wrapkit.http.Throttle` built from the new `RATE_LIMIT` constant. ESIOS
  publishes no limit, so the rate is this client's choice; the README's new
  "Request limits" section says so. Every attempt, retries included, waits its
  turn (before, only successful requests were followed by a pause), and all
  clients for the same host in one process share the spacing. Cache hits do
  not wait.
- **Behaviour change:** `throttle` is now the minimum spacing between request
  starts, default `None` (one second; was a 0.4 s pause after each success).
  `0` no longer turns throttling off: it means the one-second default. A
  value below one second raises `RateLimitError` (re-exported from
  `pyesios`).
- A numeric `Retry-After` on a 429 or 503 now sets the wait before the retry
  and is honoured in full; one over 120 seconds is not retried and the
  `EsiosHTTPError` says so.
- wrapkit is now pinned at
  [v0.3.1](https://github.com/hmorao95/wrapkit/releases/tag/v0.3.1) (was
  v0.2.10), for `RateLimit`, the shared `Throttle` and `RetryPolicy`'s
  `Retry-After` parsing.
- README: the "License" section is now "Data and terms". The MIT License
  covers the code only; the data are under REE's legal notice (informational,
  non-commercial reproduction only, with REE named as the source, data
  unaltered and the date of the last update stated; read 2026-12-05).
- Contributor tooling only: `CLAUDE.md` now just points to `AGENTS.md`, which
  gains "Writing for human readers" and "Code review" sections; an
  `.editorconfig` and a pull-request template are added. The pre-commit hooks
  are pinned to commit SHAs and also validate `pyproject.toml`, check `uv.lock`
  and lint the workflows (zizmor, actionlint, check-github-workflows).

### Removed

- **Breaking:** the on-disk JSON cache is gone. `EsiosClient` no longer takes
  `cache_dir` and has no `cache_dir` attribute, `EsiosClient.raw` no longer
  takes `cache_key`, and the CLI's global `--cache_dir` flag is removed, with
  the settle-window logic behind them. Every call now goes to the API; a
  repeated call makes its request again, still paced at one request per
  second (wrapkit's `Throttle`). Provider terms restrict storing their
  content, so the wrapper keeps no copy of it on disk. Keep what you need
  with `to_parquet`, `update_csv` or the CLI's `--out`. A folder you used as
  `cache_dir` (for example `~/.cache/esios` from the old examples) is no
  longer read and can be deleted by hand.

### Security

- Requires wrapkit 0.5 from PyPI (was v0.3.1, installed from GitHub by tag),
  which carries wrapkit 0.4.1's security fixes. An unexpected CLI error
  printed its traceback in clear; it is now masked like the log and exits 1.
  A message logged by a child logger reached the console and `--log-file`
  without the token redaction. (Its third fix, Excel formulas stored as
  text, does not apply: `pyesios` writes no Excel.)
- The workflows pin every action to a commit SHA, check out without keeping
  the token, and run with read-only permissions unless a job needs more.
  Dependabot waits seven days before proposing a new release.

## [0.3.5] - 2026-12-01

### Changed

- wrapkit is now pinned at
  [v0.2.10](https://github.com/hmorao95/wrapkit/releases/tag/v0.2.10) (was
  v0.2.9). Its only fix is to wrapkit's `DiskCache`, which this package does
  not use (its JSON cache is its own and already treats an entry dated ahead
  of the clock as expired), so nothing changes here.

### Fixed

- With `time_trunc=None` (the indicator's own granularity), tidy dates of a
  daily or longer indicator were converted to UTC like sub-daily data, so a
  day starting at local midnight was dated 22:00 or 23:00 of the day before.
  When every timestamp is a local midnight the local calendar date is now
  kept, as with `time_trunc="day"`; sub-daily data still goes to UTC.

## [0.3.4] - 2026-11-18

### Security

- With `cache_dir` set, the JSON cache wrote each answer straight to its
  entry name (`<key>.json`) once the request came back, so a hard link or
  symlink someone else put there (while the request was in flight, or a
  symlink to a file that did not exist yet) was written through, to
  whatever file it pointed at. Reads followed a symlink at that name, and
  opened a FIFO or directory there. An answer is now written to a new temp
  file in the cache directory, created exclusively under a random name,
  which then replaces the entry: the write never goes through an existing
  file or link, two writes of one entry never share a file, and a failed or
  interrupted write leaves neither a partial entry nor a temp file. A cache
  entry that is not a regular file is ignored and replaced without being
  opened, and one whose modification time is in the future counts as
  expired and is fetched again. On POSIX, cache files are now created
  owner-only (`0600`); they used to follow the umask. File names and
  contents are unchanged.

## [0.3.3] - 2026-11-18

### Fixed

- A token with a trailing line break (for example from a `.env` file saved
  with Windows line endings) made every request fail with an error that
  quoted the header value, token included, and the CLI printed and logged
  it. The token is now stripped of surrounding whitespace; one with a
  control character inside is refused with a `ValueError` that does not show
  it. A request error whose text could quote the token (an `InvalidHeader`,
  or any whose text contains it) now becomes an `EsiosError` naming only the
  error type, with no link back to the original exception.
- `pyesios raw --params` with text that is not a JSON object (such as
  `time_trunc=day`) crashed with a `TypeError` traceback. It is now a
  one-line `Error: --params must be a JSON object ...`.

### Security

- wrapkit is now pinned at
  [v0.2.9](https://github.com/hmorao95/wrapkit/releases/tag/v0.2.9) (was
  v0.2.6), which brings these fixes:
  - The token filter now also sits on the `urllib3.connection`,
    `urllib3.poolmanager` and `httpcore` loggers. urllib3 logs the full
    request URL there when a response's headers fail to parse, and httpcore
    logs response headers. The token travels in a header, not in the URL, so
    this widens the safety net; nothing that was logged before changes.
  - The CLI's one-line `Error:` message is masked by wrapkit too. pyesios
    already keeps the token out of its error messages, so this is a second
    layer; the output is unchanged.
  - Also from v0.2.8:
    - With `--log-file`, the traceback of a failed command now has the token
      masked as the log lines do. pyesios already keeps the token out of its
      errors, so this too is a second layer.
    - `--out ./data.csv` now writes to the current directory, as a path with
      a folder should; it used to land in `outputs/data.csv`.

## [0.3.2] - 2026-11-04

### Changed

- wrapkit is now pinned at v0.2.6 (was v0.2.1). Its fixes since then are in
  parts this package does not use, so nothing changes here.

### Fixed

- With `cache_dir` set, the newest hours never arrived: the cache never
  expires, so a repeated request (such as a daily `update_csv` run) kept
  getting its first, incomplete answer. A request whose end date is less
  than a week ago, in the future or missing is now always fetched again and
  never cached. A cache entry that an earlier version saved while its range
  was still recent is fetched again once. Older ranges stay cached as
  before.
- `update_csv` no longer writes a blank file when the first fetch returns
  no values (every later run then failed with `EmptyDataError`); the file
  is created on the first run that has data. A blank or zero-byte stored
  CSV, such as one left by an earlier version, now counts as no prior
  extract in `update_csv` and `new_observations`.

## [0.3.1] - 2026-11-03

### Changed

- `.gitignore` now also ignores LaTeX build files (`*.aux`, `*.log`,
  `*.synctex.gz`, `*.fdb_latexmk` and the like) and Jupyter checkpoints
  (`.ipynb_checkpoints/`). No change to the package.

## [0.3.0] - 2026-11-03

### Changed

- wrapkit pin moved from v0.2.0 to [v0.2.1](https://github.com/hmorao95/wrapkit/releases/tag/v0.2.1):
  log lines mask registered secrets longest first, so a secret that
  contains another is never masked in pieces. No other change here.
- The shared plumbing now comes from
  [`wrapkit`](https://github.com/hmorao95/wrapkit) v0.2.0, a new runtime
  dependency installed from GitHub by tag: the package logger and the token
  redaction filter, CLI logging (`--log-level`, `--log-file`), the `main()`
  runner, the `outputs/` routing, polars conversion, the tidy column order and
  dtypes, and the CSV/Parquet/JSON writers. `fire` and `colorlog` now arrive
  through it, and the pandas floor rises from 1.5 to 2.2 (wrapkit's). The
  public API, outputs, cache files and messages are unchanged.
- A bare `--tidy` now works anywhere on the command line: it no longer takes
  the next word as its value, so `pyesios to-parquet --tidy r.parquet 884`
  works. Switch it off with `--tidy=False` or `--notidy`; `--tidy False` (with
  a space) no longer does.
- `pre-commit` is no longer a dev dependency: run the hooks with
  `uvx pre-commit` (for example `uvx pre-commit install`). This drops
  `virtualenv` and `filelock` from `uv.lock`; filelock has no patched release
  for Python 3.10.

## [0.2.0] - 2026-11-01

### Added

- Documentation site (Sphinx + PyData theme + MyST) under `docs/`: installation,
  usage guide, API reference from the docstrings, glossary and the changelog.
  `.github/workflows/docs.yml` builds it on pushes to `main`, pull requests and
  manual runs with warnings as errors and uploads the HTML as the `docs-html`
  artifact; it is not deployed. A `docs` dependency group provides Sphinx, the
  theme and MyST.
- Opt-in tidy output: `EsiosClient.indicator(..., tidy=True)` returns a long
  DataFrame with the columns `date`, `indicator_id`, `geo_id`, `geo_name`,
  `value` and `unit`. Sub-daily dates are UTC (tz-naive); daily and longer
  periods keep their local calendar start. The default frame is unchanged. CLI
  flag `--tidy`.
- Opt-in polars output: `as_polars=True` returns a `polars.DataFrame`; polars is
  an optional extra (`esios-api[polars]`).
- `EsiosClient.update_csv` and `EsiosClient.new_observations`: incremental CSV
  updates that upsert new and revised values (default or tidy shape); CLI
  command `update-csv`.
- `EsiosClient.to_parquet` and a `to-parquet` CLI command; `indicator --out`
  also writes `.parquet`. `pyarrow` is now a runtime dependency.
- Logging: the library now logs to the `pyesios` logger (silent by default via a
  `NullHandler`). Requests, HTTP status and timing, cache hits and throttle
  sleeps are logged at DEBUG, retries at WARNING, and a summary per fetch and
  per CLI file write at INFO.
- CLI flags `--log-level` (colored console output on stderr, via `colorlog`) and
  `--log-file` (appends a full DEBUG log with timestamps), accepted with any
  command. On a failed command the traceback goes to the log.
- The token is masked as `***` in log records from the `pyesios` and
  `urllib3.connectionpool` loggers (it travels in a header, so it is not in
  logged URLs to begin with).
- Command-line interface built with python-fire: the `pyesios` console script
  and `python -m pyesios`, with `indicators`, `search`, `indicator` (prints the
  series, or writes CSV/JSON with `--out`; a bare filename goes to `outputs/`)
  and `raw` subcommands, plus a `--cache_dir` flag. `fire` is now a runtime
  dependency; it is imported only when the CLI runs.
- `pyesios.main` re-exported as the CLI entry point.
- Full type annotations and a `py.typed` marker. `indicators()`, `search()` and
  `indicator()` have `@overload`s, so type checkers know `as_dataframe=False`
  returns the raw list or dict.
- `CHANGELOG.md`, `CITATION.cff`, `AGENTS.md`, `CLAUDE.md`, a pre-commit config
  and a `publish.yml` workflow (PyPI Trusted Publishing on a GitHub release).
- Tests for retries, error mapping, the on-disk cache, the CLI, `python -m` and
  a check that `pyproject.toml`, `CITATION.cff`, the README citation and
  `pyesios.__version__` agree. A live smoke test is marked `live` and
  deselected by default.

### Changed

- HTTP now goes through `requests` instead of the standard library's
  `urllib.request`, so all of the author's API wrappers share one HTTP stack.
  `EsiosClient` takes a new keyword-only `session=` (a `requests.Session`,
  used exactly as passed, for proxies or adapters); otherwise it creates one
  that sends the User-Agent `esios-api (+https://github.com/hmorao95/esios-api)`
  (previously urllib's default `Python-urllib/3.x` went out). The retry loop,
  backoff and WARNING lines, throttle, cache (key unchanged), timeouts, error
  messages and exceptions are as before; network errors are now the
  `requests` ones (`ConnectionError`, `Timeout`, `ChunkedEncodingError`), and
  any other `requests` failure is raised as `EsiosError` without a retry.
  `requests` is a new runtime dependency. The token-masking log filter now
  also sits on `urllib3.util.retry`, as urllib3 logs request URLs at DEBUG.
- Repository renamed from `pyesios` to `esios-api`, and the distribution from
  `pyesios` to `esios-api`. The old distribution name `pyesios` is already
  taken on PyPI by an unrelated project, which this rename avoids. The import
  name (`import pyesios`) and the CLI command (`pyesios`) are unchanged.
  GitHub redirects the old URLs.
- The package moved from `pyesios/` to `src/pyesios/`. The import name is
  unchanged (`import pyesios`, `pyesios.client`, `pyesios.exceptions`).
- Build backend switched from setuptools to hatchling.
- `EsiosClient` now raises `ValueError` if `base_url` is not an `http(s)` URL,
  since `urllib` would otherwise also open `file://` and other schemes.
- `pandas` is imported when `pyesios.client` is imported rather than on first
  use.
- Quality gate aligned with `eia-api`: the full ruff rule set (`preview`,
  Google docstrings), `mypy --strict`, `ty`, codespell, deptry, interrogate
  (docstring coverage >= 95%) and pytest with coverage, all run in CI.
- Docstrings converted from NumPy to Google style.
- CI fails when test coverage drops below 98%: `fail_under = 98` in
  `[tool.coverage.report]`, which `uv run pytest` enforces (coverage was
  100.00% when the threshold was set).

### Fixed

- On-disk cache collisions: the `indicator()` cache key used only the indicator
  id, the start/end *dates* and `time_trunc`, so requests differing only in
  `geo_ids`, extra query parameters (e.g. `locale`) or the time of day of
  `start`/`end` silently returned the first request's cached data. The key is
  now a hash of the path and all query parameters (sorted, list values in a
  stable order; the token is never part of it). Cache files are now named
  `v2_ind_<id>_<hash>.json`; files from the old scheme no longer match and are
  never served (they can be deleted).

- `pyesios indicator --start/--end` with a digits-only value: Fire turns
  `--start 2023` into the integer 2023, which reached the API unpadded as
  `start_date=2023`. A bare year now means the whole year (`--start 2023` is
  2023-01-01, `--end 2023` is 2023-12-31, inclusive); any other digits-only value
  (such as `20240101`) is rejected with a one-line `Error:` before any request.
- End bounds at month or quarter precision are now whole periods, in the
  library as well as the CLI: `end="2005-06"` means through
  2005-06-30T23:59:59 and `end="2005-Q2"` (or `2005Q2`) through 2005-06-30,
  instead of the bare `2005-06` being passed to ESIOS as-is. A bare year works
  the same way in the library (`end="2005"` is through 2005-12-31), and a
  year, quarter or month start means its first day. Full dates and datetimes
  are unchanged.

## [0.1.0] - 2026-09-25

### Added

- `EsiosClient` for the ESIOS API, with the token read from the constructor or
  the `ESIOS_TOKEN` environment variable.
- `indicators()` / `search()` for the indicator catalog and `indicator()` for a
  time series as a tidy DataFrame (parsed UTC `datetime`, `geo_ids` filter,
  `time_trunc`), plus `raw()` for any endpoint.
- Optional on-disk JSON cache, retries with exponential backoff on HTTP 429/5xx
  and network errors, and a throttle between requests.
- `EsiosError`, `EsiosAuthError` and `EsiosHTTPError` exceptions.

[Unreleased]: https://github.com/hmorao95/pyesios-client/compare/v0.6.0...HEAD
[0.6.0]: https://github.com/hmorao95/pyesios-client/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/hmorao95/pyesios-client/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/hmorao95/pyesios-client/compare/v0.3.5...v0.4.0
[0.3.5]: https://github.com/hmorao95/pyesios-client/compare/v0.3.4...v0.3.5
[0.3.4]: https://github.com/hmorao95/pyesios-client/compare/v0.3.3...v0.3.4
[0.3.3]: https://github.com/hmorao95/pyesios-client/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/hmorao95/pyesios-client/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/hmorao95/pyesios-client/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/hmorao95/pyesios-client/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/hmorao95/pyesios-client/releases/tag/v0.2.0
[0.1.0]: https://github.com/hmorao95/pyesios-client/releases/tag/v0.1.0
