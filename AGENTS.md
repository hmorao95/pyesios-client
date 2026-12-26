# Agent guide

Instructions for AI coding agents working in this repository. Human contributors
may find it useful too.

## What this is

`pyesios-client` (import name `pyesios`, console script `pyesios-client`) is a small, typed Python client for the
ESIOS API of Red Eléctrica de España (the Spanish transmission system
operator). It authenticates with a personal token, searches the indicator
catalog, pulls indicator time series (prices, redispatch costs, generation
programmes) into tidy pandas DataFrames and downloads the token-free daily
archive files (`/archives`, e.g. I90DIA), with retries, throttling and a
python-fire CLI. It mirrors the conventions of [`eia-api`](https://github.com/hmorao95/eia-api).

Layout:

- `src/pyesios/`: the package. `client.py` holds `EsiosClient`,
  `exceptions.py` the error types, `cli.py` the Fire CLI (`_Cli`, `main`, and
  `cli()`, the console-script target),
  `_frames.py` private helpers for the tidy/polars outputs, Parquet and the
  incremental CSV updates;
  `__init__.py` re-exports and defines `__version__`; `__main__.py` enables
  `python -m pyesios`.
- `tests/`: network-mocked pytest suite: one `test_<module>.py` per module,
  the fake API in `fakes.py`, shared fixtures in `conftest.py`, and one test
  marked `live` in `test_live.py`.
- `examples/`: a runnable quickstart script (linted by ruff).
- `outputs/`: default destination for CLI extracts (contents gitignored).

Shared plumbing comes from [wrapkit](https://github.com/hmorao95/wrapkit),
required from PyPI as `wrapkit>=0.11,<0.12` in `pyproject.toml`: the client
base class (`BaseClient`: session, User-Agent, timeout, throttle, retries and
token masking), the package logger and token redaction filter, CLI logging,
`main()` (via `wrapkit.cli.run`, which also pins a bare `--tidy`), `outputs/`
routing, polars conversion, the tidy column order and dtypes (`tidy_frame`)
and the file writers. Fix shared bugs there, release a new version, then raise
the pin here. These stay in the wrapper because their behaviour differs: the
retry rules and log lines (declared through BaseClient's hooks, see "HTTP"
below), the inclusive start/end handling (`_fmt`,
`_date_arg`), the widening to whole periods (`_whole_periods`), `period_start`
(UTC for sub-daily data, local calendar start
otherwise), the float-to-integer code fix in `finish_tidy`, the incremental
helpers (tz-aware keys compared in UTC, typed keys, a shape-mismatch error,
`check_periods`, which refuses a file with rows that whole periods would not replace,
and `check_indicator` with the `<file>.indicator.json` note, for the default shape)
and the `--log-level` check (Fire may pass the level as an int).

## Setup

Managed with [uv](https://docs.astral.sh/uv/). One command:

```bash
uv sync
```

Run anything through `uv run` (the console script lives in `.venv`):

```bash
uv run pyesios-client --help
uv run python -m pyesios search restricciones
```

Live use needs a free personal token in the `ESIOS_TOKEN` environment variable
(request one at https://www.esios.ree.es/es/token). The test suite does not
need one, and archive downloads work without one.

## Quality gate (must pass before every commit)

CI runs exactly these; run them locally first:

```bash
uv run ruff check .
uv run ruff format --check .
uv run codespell src tests README.md CHANGELOG.md
uv run deptry src
uv run interrogate -c pyproject.toml src tests         # docstring coverage >= 95%
uv run mypy                                             # strict
uv run ty check
uv run pytest                                           # also checks pyproject == CITATION
uv sync --group docs && uv run sphinx-build -W --keep-going -b html docs docs/_build/html  # docs build
```

`uv run pytest` also enforces test coverage >= 98% (`fail_under` in
`[tool.coverage.report]`).
The docs build (warnings are errors) runs in `.github/workflows/docs.yml`; the
site deploys to GitHub Pages (https://hmorao95.github.io/pyesios-client/) from
`main`.

`uv run pytest -m live` runs two smoke tests against the real API (the
indicator one needs `ESIOS_TOKEN`, the archive one none); CI does not.

Do not weaken the gate to make it pass. Fix the code, or if a rule is genuinely
wrong for a case, add a narrowly-scoped ignore with a comment explaining why.

`uvx pre-commit run --all-files` runs the hooks in `.pre-commit-config.yaml`
(install them once with `uvx pre-commit install`). Besides ruff, codespell and
mypy they validate `pyproject.toml` (validate-pyproject), check that `uv.lock`
matches it (uv-lock) and lint the workflows (zizmor, actionlint,
check-github-workflows). mypy runs through `uv run`, at the locked version and
with the project's dependencies; every other hook is pinned to a commit SHA.
Update them with `uvx pre-commit autoupdate --freeze`, then set ruff and
codespell back to the versions in `uv.lock` if it moved them past those.

## Conventions

- **Docstrings**: Google style: a summary line, an explanatory paragraph where
  useful, then typed `Args:` / `Returns:` / `Raises:`. `interrogate` and the
  ruff `D`/`DOC` rules enforce this. Comment non-obvious lines.
- **Typing**: `mypy --strict` and `ty` must pass; annotate everything. `from
  __future__ import annotations` is on. Methods whose return type depends on
  `as_dataframe` use `@overload`.
- **Exceptions**: assign the message to a `msg` variable, then `raise` (ruff
  `EM`). Raise the pyesios types (`EsiosError`, `EsiosAuthError`,
  `EsiosHTTPError`) for API failures.
- **HTTP**: `EsiosClient` subclasses `wrapkit.client.BaseClient`, which
  provides the session (one the client creates, or a caller's `session=`,
  whose own User-Agent is kept), the package User-Agent, the timeout, the
  throttle, the retries and the `x-api-key` token header (`key_header`) with
  its masking. Every request goes through `EsiosClient.raw`, which builds the
  URL and the `Accept` and `Content-Type` headers and calls `_send`. The
  API's own behaviour is declared through BaseClient's documented hooks,
  never by overriding its private methods: `_retry_policy` (a plain
  `RetryPolicy` whose `growth` is `retry_backoff`: `retry_backoff ** k`
  seconds, no jitter, no cap, a numeric `Retry-After` on a 429 or 503 waited
  out in full instead; a `retry_backoff` that is not positive raises
  `ValueError`), `_on_retry` (the WARNING line
  `<reason>; retrying in <s>s (attempt <n> of <total>)`), `_on_give_up`
  (silent: it notes the give-up, on any attempt, for `_check`'s message),
  `_no_attempts` (a negative `max_retries` sends nothing), `_check` (401 and
  the other HTTP errors), `_transport_error` (an `EsiosError` that never
  quotes the token), `_announce` and `_describe_answer` (the DEBUG request
  and answer lines), `_user_agent`, `_throttle_key` and `_repr_fields`; and
  its settings: `live_retry_policy` (the rules are rebuilt for every request,
  so a changed `max_retries` or `retry_backoff` applies),
  `session_user_agent` (a session the client creates carries the
  User-Agent in its headers) and `give_up_on_last` (`_on_give_up` is called
  on the last attempt too, which wrapkit does not do by default). wrapkit
  raises a transport error with neither a cause nor a context, so the
  `requests` error, whose text may quote the token, is not reachable from
  it; the tests check that. Do not mount a urllib3 `Retry` on the adapter.
  Catch `requests` exceptions, not `urllib` ones.
  `base_url` must be `https` (plain `http` only for localhost test
  servers); keep that check. Redirects are followed only within
  `base_url`'s scheme and host (`_follow`, one `_send` with
  `allow_redirects=False` per hop), so the `x-api-key` header never reaches
  another host; keep it that way. `raw()` requires a path starting with `/`
  and checks that the URL keeps the origin.
- **Dates**: start and end are inclusive periods, handled by `client._fmt` for
  every path (library and CLI). ESIOS combines only the values between them, so
  `update_csv` and `new_observations` widen the range to whole hours, days,
  months or years (`client._whole_periods`), and fetch the last stored day, month
  or year again when the range begins after it (`EsiosClient._update_rows`). Without
  a start days, months and years go on from that one (`client._range_from`), and
  are refused when the file has none; `indicator` sends the range
  as given and logs a warning. Days, months and years are Spanish ones: test a
  change with the two days on which the clock changes (23 and 25 hours).
- **Unit**: ESIOS's answers have none. `magnitud` is the quantity in Spanish
  ("Precio", "Potencia"), so the tidy `unit` is missing and the quantity goes to
  `attrs`; do not guess a unit from it.
- **No cache**: the client keeps no disk cache of API answers (owner
  decision, 2026-12-05: provider terms restrict storing their content), so
  every call asks the API. Do not add one back; exports the user asks for
  (`to_parquet`, `update_csv`, `--out`) are fine.
- **Secrets**: the token comes only from the `ESIOS_TOKEN` environment
  variable or the `token=` argument, and travels only in the `x-api-key`
  header. It is never logged, written to a file or put in an error message;
  BaseClient registers it with its `wrapkit.log.RedactFilter` (on the
  `pyesios` logger and the HTTP loggers, since urllib3 logs URLs at DEBUG),
  which also masks it in log records as a safety net. Keep it that way.
- **Line length**: formatter targets 88; `E501` allows up to 150.
- **Imports**: absolute imports only; fire, colorlog and polars are imported
  lazily (inside wrapkit's CLI, logging and polars helpers) on purpose.

## Tests

- Never hit the network in the default run. An autouse fixture routes every
  `requests` call to the [`responses`](https://github.com/getsentry/responses)
  mock, so an unexpected request fails; serve canned answers with the
  `FakeApi` in `tests/fakes.py` (via `install`: dicts are JSON bodies,
  `Status` an HTTP error, exceptions such as `requests.ConnectionError` are
  raised). `conftest.py` turns on `wrapkit.testing`'s fresh throttles and
  recorded sleeps for every test: the `no_sleep` fixture is the list of
  wrapkit's retry and throttle sleeps, and `throttle_waits` the spacing of
  each throttle turn (taken instead of waited).
- CLI tests drive fire directly: `fire.Fire(esios_cli._Cli, command=[...])`,
  or use the `cli` fixture.
- Add tests for every new behaviour; keep coverage healthy.

## Dependencies

- Add runtime deps with `uv add <pkg>`; dev/typing deps go in the `dev`/`typing`
  groups in `pyproject.toml`.
- A dependency used only at runtime by pandas (e.g. `openpyxl`, `pyarrow`) must
  be added to `[tool.deptry.per_rule_ignores] DEP002`, since it is not imported
  directly.

## Writing for human readers

- Code comments, docstrings, docs, changelog entries, commit messages and PR
  descriptions are read later by someone who was not in the session that
  produced them. Write them for that reader.
- Describe the final code and facts you checked. Lead with the behaviour a
  user sees, or the problem being fixed, before the implementation, and spell
  functions, files and parameters exactly as the code does.
- Leave out abandoned approaches, intermediate edits, the tools and local
  commands used, branch or draft status and the session's history, unless the
  reader needs them.
- A PR description says what changed and why. It does not repeat the checks CI
  runs; it does mention what CI cannot show, such as a run against the live
  API or a decision about the source's data terms.
- Keep useful existing comments; change them only when the change makes them
  wrong.
- Before finishing, reread every text you changed as a reader with none of the
  session's context.

## Code review

- Review thoroughly: report bugs, regressions, missing or weak tests, unclear
  code, needless complexity and departures from this guide.
- Number the findings, order them from most to least severe, give the file and
  line of each and say whether it blocks the merge.
- Review the change itself: leave pre-existing problems in untouched code out
  of it, and do not hold human authors to rules meant only for agents (such as
  committing as the repo owner).

## Git and releases

- Work on a branch (`feature/…`, `fix/…`, `chore/…`), open a PR, and squash-merge
  once CI is green. Reference issues with `Closes #N`.
- **Commit as the repo owner.** Do not skip hooks or bypass signing.
- **Releasing** (SemVer): after merging to `main`,
  1. move the `[Unreleased]` changelog items under a new `## [X.Y.Z] - <date>`
     section and update the compare links at the bottom;
  2. bump the version in **`pyproject.toml`**, **`CITATION.cff`**, the README
     citation line, **`src/pyesios/__init__.py`** (`__version__`) and
     **`uv.lock`** (`uv lock`);
  3. commit, push, wait for CI;
  4. `git tag -a vX.Y.Z` and `gh release create vX.Y.Z`.
- A published GitHub release publishes to PyPI as `pyesios-client`:
  `.github/workflows/publish.yml` (uv build + `uv publish` via PyPI Trusted
  Publishing, no token) runs on `release: published`, from the release tag, and
  first checks that the tag, `pyproject`, `CITATION` and `__version__` versions
  agree. It needs the `pypi` environment and the PyPI trusted publisher. The old
  name `esios-api` on PyPI is another project's.
