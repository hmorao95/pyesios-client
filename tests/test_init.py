"""Tests for the package interface: exports and versions."""

from __future__ import annotations

import tomllib

import pyesios
from fakes import ROOT
from pyesios import cli as esios_cli


def test_version_matches_citation_and_readme() -> None:
    """pyproject, CITATION.cff, the README citation and __version__ agree."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))
    version = pyproject["project"]["version"]
    assert f'version: "{version}"' in (ROOT / "CITATION.cff").read_text("utf-8")
    assert f"(version {version})" in (ROOT / "README.md").read_text("utf-8")
    assert pyesios.__version__ == version


def test_public_names() -> None:
    """The package exports the same names as before the move to the standard layout."""
    assert sorted(pyesios.__all__) == [
        "EsiosAuthError",
        "EsiosClient",
        "EsiosError",
        "EsiosHTTPError",
        "RateLimitError",
        "main",
    ]
    assert pyesios.main is esios_cli.main
