"""This module tests :mod:`pyesios.cli`; the network is faked throughout."""

from __future__ import annotations  # For postponed evaluation of annotations

import json  # For reading the JSON output
import logging  # For the log levels and the package logger
import sys  # For patching argv and the standard streams
import urllib.parse  # For reading the sent query strings
from pathlib import Path  # For the output paths
from typing import Any  # For the stub's argument hints

import colorlog  # For spotting the colored console formatter
import fire  # For running commands through Fire
import pandas as pd  # For reading the written files back
import pytest  # For fixtures, parametrize and raises checks

from fakes import (
    CATALOG_PAYLOAD,  # For the canned catalog
    INDICATOR_PAYLOAD,  # For the canned indicator
    hourly_payload,  # For hourly indicator answers
    install,  # For serving canned answers
)
from pyesios import EsiosAuthError  # For an expected error raised by the stub
from pyesios import cli as esios_cli  # For the CLI under test


def test_cli_catalog(cli: esios_cli._Cli, monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that catalog commands render id and name."""
    install(CATALOG_PAYLOAD)
    for command in (["indicators"], ["search", "restricciones"]):
        text = fire.Fire(cli, command=command)
        assert "884" in text
        assert "short_name" not in text
    install({"indicators": [{"other": 1}]})
    assert "other" in fire.Fire(cli, command=["indicators"])


def test_cli_indicator_and_raw(
    cli: esios_cli._Cli, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """This function checks that the indicator command prints or writes CSV/JSON; raw prints JSON."""
    install(INDICATOR_PAYLOAD)
    assert "1.5" in fire.Fire(cli, command=["indicator", "44", "--start", "2024-01-01"])
    assert (
        fire.Fire(cli, command=["indicator", "44", "--out", "a.csv"])
        == f"Wrote 2 rows -> {Path('outputs') / 'a.csv'}"
    )
    assert len(pd.read_csv(tmp_path / "outputs" / "a.csv")) == 2
    target = tmp_path / "sub" / "a.json"
    target.parent.mkdir()
    fire.Fire(cli, command=["indicator", "44", "--out", str(target)])
    assert json.loads(target.read_text("utf-8"))[1]["value"] == pytest.approx(2.5)
    assert (
        json.loads(fire.Fire(cli, command=["raw", "/indicators/44"]))["indicator"][
            "name"
        ]
        == "Combined cycle PVP"
    )


@pytest.mark.parametrize("params", ["time_trunc=day", "[1,2]"])
def test_cli_raw_rejects_params_that_are_not_an_object(
    cli: esios_cli._Cli, params: str
) -> None:
    """This function checks that ``raw --params`` that fire cannot read as a dict is a clear ValueError."""
    fake = install(INDICATOR_PAYLOAD)
    with pytest.raises(ValueError, match="--params must be a JSON object"):
        fire.Fire(cli, command=["raw", "/indicators/44", "--params", params])
    assert fake.requests == []


def test_cli_indicator_bare_year(
    cli: esios_cli._Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This function checks that Fire turns ``--start 2023`` into an int; it is read as the whole year."""
    fake = install(INDICATOR_PAYLOAD)
    fire.Fire(cli, command=["indicator", "44", "--start", "2023", "--end", "2023"])
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.urls[-1]).query)
    assert query["start_date"] == ["2023-01-01T00:00:00"]
    assert query["end_date"] == ["2023-12-31T23:59:59"]


@pytest.mark.parametrize(
    ("start", "end", "first", "last"),
    [
        ("2023-06", "2023-06", "2023-06-01T00:00:00", "2023-06-30T23:59:59"),
        ("2023-Q1", "2023-Q2", "2023-01-01T00:00:00", "2023-06-30T23:59:59"),
    ],
)
def test_cli_indicator_month_and_quarter(
    cli: esios_cli._Cli, start: str, end: str, first: str, last: str
) -> None:
    """This function checks that ``--end 2023-06`` runs through June 30; a quarter end through its last day."""
    fake = install(INDICATOR_PAYLOAD)
    fire.Fire(cli, command=["indicator", "44", "--start", start, "--end", end])
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.urls[-1]).query)
    assert query["start_date"] == [first]
    assert query["end_date"] == [last]


@pytest.mark.parametrize("value", ["20240101", "202401"])
def test_cli_indicator_rejects_other_digit_dates(
    cli: esios_cli._Cli, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """This function checks that digits-only dates other than a year fail before any request is sent."""
    fake = install(INDICATOR_PAYLOAD)
    with pytest.raises(ValueError, match="start must be YYYY-MM-DD"):
        fire.Fire(cli, command=["indicator", "44", "--start", value])
    assert fake.requests == []


def test_main_reports_bad_date_briefly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """This function checks that ``main`` turns a digits-only non-year date into a one-line error."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ESIOS_TOKEN", "dummy")
    fake = install(INDICATOR_PAYLOAD)
    monkeypatch.setattr(
        sys, "argv", ["pyesios", "indicator", "44", "--end", "20240131"]
    )
    with pytest.raises(SystemExit) as info:
        esios_cli.main()
    assert info.value.code == 1
    err = capsys.readouterr().err
    assert err.startswith("Error: end must be YYYY-MM-DD")
    assert "Traceback" not in err
    assert fake.requests == []


def test_main_turns_errors_into_exit_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """This function checks that expected errors print one line and exit with code 1."""

    def boom(*_a: Any, **_k: Any) -> None:
        msg = "no token"
        raise EsiosAuthError(msg)

    monkeypatch.setattr(fire, "Fire", boom)
    with pytest.raises(SystemExit) as exc:
        esios_cli.main()
    assert exc.value.code == 1
    assert "Error: no token" in capsys.readouterr().err


def test_cli_write_is_logged(
    cli: esios_cli._Cli,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """This function checks that writing an extract is reported at INFO."""
    install(INDICATOR_PAYLOAD)
    with caplog.at_level(logging.INFO, logger="pyesios"):
        fire.Fire(cli, command=["indicator", "44", "--out", "a.csv"])
    assert f"Wrote 2 rows to {Path('outputs') / 'a.csv'}" in caplog.text


def test_configure_logging_rejects_unknown_level() -> None:
    """This function checks that a misspelled level is a clear error, not a silent default."""
    with pytest.raises(ValueError, match="log_level must be one of"):
        esios_cli._configure_logging("loud")


def test_configure_logging_does_not_stack_handlers() -> None:
    """This function checks that reconfiguring replaces the CLI handlers instead of adding more."""
    esios_cli._configure_logging("INFO")
    esios_cli._configure_logging("DEBUG")
    log = logging.getLogger("pyesios")
    ours = [h for h in log.handlers if getattr(h, esios_cli._CLI_HANDLER_FLAG, False)]
    assert len(ours) == 1
    assert log.level == logging.DEBUG


def test_configure_logging_console_goes_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """This function checks that console log lines go to stderr so stdout stays pipeable."""
    esios_cli._configure_logging("INFO")
    logging.getLogger("pyesios").info("hello from the log")
    captured = capsys.readouterr()
    assert "hello from the log" in captured.err
    assert "hello from the log" not in captured.out


def test_configure_logging_file_gets_debug(tmp_path: Path) -> None:
    """This function checks that the log file records DEBUG lines even when the console is quieter."""
    log_file = tmp_path / "run.log"
    esios_cli._configure_logging("WARNING", str(log_file))
    logging.getLogger("pyesios").debug("detail for the file")
    text = log_file.read_text(encoding="utf-8")
    assert "pyesios - DEBUG - detail for the file" in text


@pytest.mark.parametrize(
    "command",
    [
        ["--log-level", "info", "indicators"],
        ["indicators", "--log-level", "info"],
    ],
)
def test_cli_log_level_flag(
    command: list[str],
    monkeypatch: pytest.MonkeyPatch,
    no_sleep: list[float],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """This function checks that --log-level works before or after the subcommand."""
    monkeypatch.setenv("ESIOS_TOKEN", "dummy")
    install(CATALOG_PAYLOAD)
    out = fire.Fire(esios_cli._Cli, command=command)
    assert "884" in out
    assert logging.getLogger("pyesios").level == logging.INFO
    captured = capsys.readouterr()
    assert "Fetched 1 indicators" in captured.err
    assert "Fetched 1 indicators" not in captured.out


def test_cli_bare_log_file_goes_to_outputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """This function checks that a bare --log-file name is written into ``outputs/``."""
    monkeypatch.chdir(tmp_path)
    esios_cli._Cli(log_file="run.log")
    logging.getLogger("pyesios").debug("into the file")
    assert "into the file" in (tmp_path / "outputs" / "run.log").read_text("utf-8")


def _raise_kaboom() -> None:
    """This function raises an error, so a test can log a real traceback."""
    msg = "kaboom"
    raise RuntimeError(msg)


def test_log_file_traceback_has_no_color(tmp_path: Path) -> None:
    """This function checks that a traceback colored on the console is written plain to the log file."""
    log_file = tmp_path / "run.log"
    esios_cli._configure_logging("DEBUG", str(log_file))
    log = logging.getLogger("pyesios")
    for handler in log.handlers:
        if isinstance(handler.formatter, colorlog.ColoredFormatter):
            handler.formatter.force_color = True
    try:
        _raise_kaboom()
    except RuntimeError as exc:
        log.debug("Command failed", exc_info=exc)
    text = log_file.read_text(encoding="utf-8")
    assert "RuntimeError: kaboom" in text
    assert "\x1b[" not in text


def test_main_writes_traceback_to_log_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """This function checks that on an expected error the log file keeps the full traceback."""
    log_file = tmp_path / "esios.log"
    monkeypatch.setattr(
        sys, "argv", ["pyesios", "--log-file", str(log_file), "indicators"]
    )
    monkeypatch.delenv("ESIOS_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        esios_cli.main()
    text = log_file.read_text(encoding="utf-8")
    assert "Command failed" in text
    assert "Traceback" in text


def test_cli_tidy_parquet_and_update(
    cli: esios_cli._Cli, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """This function checks that --tidy, .parquet output, to-parquet and update-csv work through fire."""
    install(hourly_payload(1.0, 2.0))
    assert "geo_name" in fire.Fire(cli, command=["indicator", "44", "--tidy"])
    fire.Fire(cli, command=["indicator", "44", "--out", "a.parquet"])
    assert len(pd.read_parquet(tmp_path / "outputs" / "a.parquet")) == 4
    status = fire.Fire(
        cli, command=["to-parquet", "b.parquet", "44", "--tidy", "--start", "2024"]
    )
    assert status == f"Wrote {Path('outputs') / 'b.parquet'}"
    assert "unit" in pd.read_parquet(tmp_path / "outputs" / "b.parquet").columns
    command = ["update-csv", "u.csv", "44", "--tidy", "--time-trunc", "hour"]
    assert fire.Fire(cli, command=command).startswith("Wrote 4 new/revised rows")
    assert fire.Fire(cli, command=command).startswith("Wrote 0 new/revised rows")


@pytest.mark.parametrize(
    "text", ["precio, demanda", "Demanda, previsión", "1e3", "[a, b]", "2024"]
)
@pytest.mark.parametrize("command", [["search"], ["indicators", "--text"]])
def test_main_sends_the_search_text_as_typed(
    monkeypatch: pytest.MonkeyPatch, command: list[str], text: str
) -> None:
    """This function checks that Fire does not read a list or a number into the text of a search."""
    monkeypatch.setenv("ESIOS_TOKEN", "dummy")
    fake = install(CATALOG_PAYLOAD)
    monkeypatch.setattr(sys, "argv", ["pyesios", *command, text])
    esios_cli.main()
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.urls[0]).query)
    assert query["text"] == [text]


@pytest.mark.parametrize(
    "command",
    [
        ["indicator", "884"],
        ["to-parquet", "p.parquet", "884"],
        ["update-csv", "u.csv", "884"],
    ],
)
def test_cli_time_agg(cli: esios_cli._Cli, command: list[str]) -> None:
    """This function checks that every time-series command sends ``--time_agg``, and only when given."""
    fake = install(hourly_payload(1.0, 2.0))
    fire.Fire(cli, command=command)
    assert "time_agg" not in fake.urls[-1]
    fire.Fire(cli, command=[*command, "--time_agg", "average"])
    assert "time_agg=average" in fake.urls[-1]


def test_utf8_pipes(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that piped standard streams are switched to UTF-8."""

    class Stream:
        def __init__(self) -> None:
            """This method starts in the Windows ANSI code page."""
            self.encoding = "cp1252"

        @staticmethod
        def isatty() -> bool:
            """This method pretends to be a pipe."""
            return False

        def reconfigure(self, encoding: str) -> None:
            """This method takes the new encoding."""
            self.encoding = encoding

    piped = Stream()
    monkeypatch.setattr("pyesios.cli.io.TextIOWrapper", Stream)
    monkeypatch.setattr(sys, "__stdout__", piped)
    monkeypatch.setattr(sys, "__stderr__", None)
    esios_cli._utf8_pipes()
    assert piped.encoding == "utf-8"


def test_cli_runs_main_and_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that the console-script target sets up the pipes, runs main and returns None."""
    calls: list[str] = []
    monkeypatch.setattr(esios_cli, "_utf8_pipes", lambda: calls.append("pipes"))
    monkeypatch.setattr(esios_cli, "main", lambda: calls.append("main"))
    esios_cli.cli()
    assert calls == ["pipes", "main"]
