"""Tests for ``python -m pyesios``."""

from __future__ import annotations

import os
import runpy
import subprocess  # ruff: ignore[suspicious-subprocess-import] - runs python -m pyesios --help
import sys
from typing import TYPE_CHECKING

import fire

from fakes import ROOT
from pyesios import __main__ as entry
from pyesios import cli

if TYPE_CHECKING:
    import pytest


def test_main_module_runs_cli() -> None:
    """``python -m pyesios`` runs the console-script entry point."""
    assert vars(entry)["cli"] is cli.cli


def test_python_dash_m_runs_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """``python -m pyesios`` delegates to the Fire CLI."""
    calls: list[str] = []
    # Imported above; runpy warns when it re-runs a module already loaded.
    monkeypatch.delitem(sys.modules, "pyesios.__main__")
    monkeypatch.setattr(cli, "_utf8_pipes", lambda: None)
    monkeypatch.setattr(fire, "Fire", lambda *_a, **k: calls.append(k["name"]))
    runpy.run_module("pyesios", run_name="__main__")
    assert calls == ["pyesios"]


def test_python_dash_m_help() -> None:
    """``python -m pyesios --help`` shows the help and exits 0."""
    result = subprocess.run(
        [sys.executable, "-m", "pyesios", "--help"],
        capture_output=True,
        text=True,
        check=False,
        env={
            "PAGER": "cat",
            "PYTHONPATH": str(ROOT / "src"),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        },
        timeout=120,
    )
    assert result.returncode == 0
    assert "--log_level" in result.stdout + result.stderr
