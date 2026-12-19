"""This module tests the package interface: exports and versions."""

from __future__ import annotations  # For postponed evaluation of annotations

import tomllib  # For reading the version in pyproject.toml

import pyesios  # For the exports and version under test
from fakes import ROOT  # For the repository root
from pyesios import cli as esios_cli  # For the CLI's main


def test_version_matches_citation_and_readme() -> None:
    """This function checks that pyproject, CITATION.cff, the README citation and __version__ agree."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))
    version = pyproject["project"]["version"]
    assert f'version: "{version}"' in (ROOT / "CITATION.cff").read_text("utf-8")
    assert f"(version {version})" in (ROOT / "README.md").read_text("utf-8")
    assert pyesios.__version__ == version


def test_public_names() -> None:
    """This function checks that the package exports the same names as before the move to the standard layout, plus EsiosNoFileError."""
    assert sorted(pyesios.__all__) == [
        "EsiosAuthError",
        "EsiosClient",
        "EsiosError",
        "EsiosHTTPError",
        "EsiosNoFileError",
        "RateLimitError",
        "main",
    ]
    assert pyesios.main is esios_cli.main
