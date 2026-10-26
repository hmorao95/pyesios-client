# CLAUDE.md

This project's agent instructions live in [AGENTS.md](AGENTS.md). Read and follow
them.

@AGENTS.md

Key reminders for this repo:

- Run the full quality gate before committing (see AGENTS.md): ruff,
  ruff-format, codespell, deptry, interrogate, mypy, ty, pytest (which also
  checks the version in pyproject, CITATION and the README).
- Branch, open a PR, squash-merge when CI is green.
- Commit as the repository owner; never add a Co-Authored-By or AI-authorship
  trailer to commits, tags or PRs.
- The ESIOS token is a secret: it comes only from `ESIOS_TOKEN` or `token=`.
  Never log it, write it to a file, or put it in a cache filename or error
  message.
- Tests never hit the network: stub `urllib.request.urlopen`.
- Releases bump the version in `pyproject.toml`, `CITATION.cff`, the README
  citation, `__version__` and `uv.lock` together.
