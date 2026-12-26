"""This module tests the ESIOS archive downloads: the client methods and the ``archive`` command."""

from __future__ import annotations  # For postponed evaluation of annotations

import os  # For the separator of this system
import sys  # For patching argv
from datetime import UTC, date, datetime  # For the day forms an archive accepts
from pathlib import Path  # For the written file paths

import fire  # For running the command through Fire
import pytest  # For fixtures, parametrize and raises checks

from fakes import (
    File,  # For file answers
    Status,  # For a redirect answer
    http_error,  # For a retried HTTP error
    install,  # For serving canned answers
)
from pyesios import (
    EsiosClient,  # For the client under test
    EsiosError,  # For the base error
    EsiosNoFileError,  # For a day without a file
)
from pyesios import cli as esios_cli  # For the CLI command and entry point
from pyesios import client as esios_client  # For the attachment-name helper

# Synthetic: the zip magic number and some text, not a real ESIOS file.
ZIP_BYTES = b"PK\x03\x04 an I90DIA zip"
ZIP_NAME = "34-I90DIA-2026-09-01T23-59-59Z+00-00.zip"


def _zip(name: str | None = ZIP_NAME) -> File:
    """This function returns a zip answer as ESIOS serves it, with an optional attachment name."""
    headers = {"Content-Type": "zip"}
    if name is not None:
        headers["Content-Disposition"] = f"attachment; filename={name}"
    return File(ZIP_BYTES, headers)


def test_archive_downloads_without_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that an archive day downloads with no token and no x-api-key header."""
    monkeypatch.delenv("ESIOS_TOKEN", raising=False)
    fake = install(_zip())
    assert EsiosClient().archive(34, "2026-09-01") == ZIP_BYTES
    assert fake.urls[0] == (
        "https://api.esios.ree.es/archives/34/download?date=2026-09-01&locale=es"
    )
    assert "x-api-key" not in fake.requests[0].headers
    assert fake.requests[0].headers["Accept"] == "*/*"


@pytest.mark.parametrize(
    "day",
    [date(2026, 9, 1), datetime(2026, 9, 1, 12, tzinfo=UTC), "2026-09-01T00:00:00"],
)
def test_archive_day_forms_and_token(day: str | date) -> None:
    """This function checks that dates, datetimes and ISO text name the same day, and a set token is sent."""
    fake = install(_zip())
    EsiosClient(token="dummy-token").archive(34, day, locale="en")
    assert "date=2026-09-01&locale=en" in fake.urls[0]
    assert fake.requests[0].headers["x-api-key"] == "dummy-token"


@pytest.mark.parametrize("day", ["2026-13-01", "20260901", "soon"])
def test_archive_rejects_a_bad_day(day: str) -> None:
    """This function checks that a day that is not YYYY-MM-DD fails before any request."""
    fake = install(_zip())
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        EsiosClient().archive(34, day)
    assert fake.requests == []


def test_archive_id_is_quoted_into_the_path() -> None:
    """This function checks that an archive id cannot change the request path."""
    fake = install(_zip())
    EsiosClient().archive("../indicators", "2026-09-01")
    assert fake.urls[0].startswith(
        "https://api.esios.ree.es/archives/..%2Findicators/download?"
    )


def test_archive_without_a_file_raises() -> None:
    """This function checks that ESIOS's JSON answer for a missing day becomes EsiosNoFileError."""
    install({"message": "No values for specified archive"})
    with pytest.raises(EsiosNoFileError, match="on 2030-01-01: No values") as info:
        EsiosClient().archive(34, "2030-01-01")
    assert isinstance(info.value, EsiosError)


@pytest.mark.parametrize("body", [b"[1, 2]", b"not json", b"{}"])
def test_archive_without_a_file_and_no_message(body: bytes) -> None:
    """This function checks that a JSON answer with no usable message still raises, naming the day."""
    install(File(body, {"Content-Type": "application/json; charset=utf-8"}))
    with pytest.raises(EsiosNoFileError, match=r"on 2030-01-01$"):
        EsiosClient().archive(34, "2030-01-01")


def test_archive_retries_then_succeeds(no_sleep: list[float]) -> None:
    """This function checks that archive downloads share the client's retries."""
    install(http_error(503), _zip())
    assert EsiosClient().archive(34, "2026-09-01") == ZIP_BYTES
    assert no_sleep == [1.0]


def test_archive_redirect_to_another_host_is_refused() -> None:
    """This function checks that an archive redirect off the API host is not followed."""
    fake = install(Status(302, headers={"Location": "https://example.org/x.zip"}))
    with pytest.raises(EsiosError, match="not followed"):
        EsiosClient(token="dummy-token").archive(34, "2026-09-01")
    assert len(fake.requests) == 1


def test_save_archive_into_a_folder_keeps_the_served_name(tmp_path: Path) -> None:
    """This function checks that a folder target gets the file under ESIOS's attachment name."""
    install(_zip())
    written = EsiosClient().save_archive(tmp_path, 34, "2026-09-01")
    assert written == tmp_path / ZIP_NAME
    assert written.read_bytes() == ZIP_BYTES


@pytest.mark.parametrize("slash", ["/", os.sep])
def test_save_archive_creates_a_folder_that_ends_in_a_slash(
    tmp_path: Path, slash: str
) -> None:
    """This function checks that days saved to a folder that is not there yet do not overwrite each other."""
    folder = f"{tmp_path / 'data' / 'raw'}{slash}"
    client = EsiosClient()
    install({"message": "No values for specified archive"})
    with pytest.raises(EsiosNoFileError):
        client.save_archive(folder, 34, "2026-08-31")
    # A day without a file leaves no empty folder.
    assert not (tmp_path / "data").exists()
    for day in ("2026-09-01", "2026-09-02"):
        install(_zip(f"34-I90DIA-{day}.zip"))
        client.save_archive(folder, 34, day)
    assert sorted(path.name for path in Path(folder).iterdir()) == [
        "34-I90DIA-2026-09-01.zip",
        "34-I90DIA-2026-09-02.zip",
    ]


def test_save_archive_to_a_file_creates_parents(tmp_path: Path) -> None:
    """This function checks that a file target is written as named, its missing folders created."""
    install(_zip())
    target = tmp_path / "raw" / "i90" / "day.zip"
    assert EsiosClient().save_archive(str(target), 34, "2026-09-01") == target
    assert target.read_bytes() == ZIP_BYTES


@pytest.mark.parametrize("name", [None, "..", "../../"])
def test_save_archive_without_a_usable_name_falls_back(
    tmp_path: Path, name: str | None
) -> None:
    """This function checks that with no usable attachment name the file is named by archive and day."""
    install(_zip(name))
    written = EsiosClient().save_archive(tmp_path, 34, date(2026, 9, 1))
    assert written == tmp_path / "archive-34-2026-09-01"


@pytest.mark.parametrize(
    ("header", "name"),
    [
        ('attachment; filename="a b.zip"', "a b.zip"),
        ("attachment; filename*=UTF-8''a%20b.zip", "a b.zip"),
        ("attachment; filename=../../etc/evil.zip", "evil.zip"),
        ("attachment; filename=C:\\x\\evil.zip", "evil.zip"),
        ("inline", None),
        (None, None),
    ],
)
def test_attachment_name(header: str | None, name: str | None) -> None:
    """This function checks that only the last path component of the served name is kept."""
    assert esios_client._attachment_name(header) == name


def test_cli_archive(cli: esios_cli._Cli, tmp_path: Path) -> None:
    """This function checks that the archive command writes into outputs/ by default, or to --out."""
    install(_zip())
    assert fire.Fire(cli, command=["archive", "34", "2026-09-01"]) == (
        f"Wrote {Path('outputs') / ZIP_NAME}"
    )
    assert (tmp_path / "outputs" / ZIP_NAME).read_bytes() == ZIP_BYTES
    assert (
        fire.Fire(cli, command=["archive", "34", "2026-09-01", "--out", "day.zip"])
        == f"Wrote {Path('outputs') / 'day.zip'}"
    )


def test_cli_archive_into_a_folder(cli: esios_cli._Cli, tmp_path: Path) -> None:
    """This function checks that --out takes a folder: one that exists by its name, any other with a slash."""
    install(_zip())
    (tmp_path / "raw").mkdir()
    for out in ("raw", "new/"):
        status = fire.Fire(cli, command=["archive", "34", "2026-09-01", "--out", out])
        assert status == f"Wrote {Path(out) / ZIP_NAME}"
        assert (tmp_path / out / ZIP_NAME).read_bytes() == ZIP_BYTES


def test_main_reports_a_missing_archive_day(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """This function checks that a day with no file ends the CLI with a one-line error and exit code 1."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ESIOS_TOKEN", raising=False)
    install({"message": "No values for specified archive"})
    monkeypatch.setattr(sys, "argv", ["pyesios", "archive", "34", "2030-01-01"])
    with pytest.raises(SystemExit) as info:
        esios_cli.main()
    assert info.value.code == 1
    assert "No values for specified archive" in capsys.readouterr().err
