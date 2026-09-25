import io
import json

import pytest

from pyesios import EsiosAuthError, EsiosClient


class _FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_urlopen(payload):
    def _open(req, timeout=None):  # noqa: ARG001
        return _FakeResp(json.dumps(payload).encode("utf-8"))

    return _open


def test_missing_token_raises(monkeypatch):
    monkeypatch.delenv("ESIOS_TOKEN", raising=False)
    with pytest.raises(EsiosAuthError):
        EsiosClient().indicators()


def test_token_from_env(monkeypatch):
    monkeypatch.setenv("ESIOS_TOKEN", "from-env")
    assert EsiosClient()._token == "from-env"


def test_indicator_parses_dataframe(monkeypatch):
    payload = {
        "indicator": {
            "name": "Combined cycle PVP",
            "values": [
                {"datetime": "2024-01-01T00:00:00.000+01:00", "value": 1.5, "geo_id": 8741},
                {"datetime": "2024-01-01T01:00:00.000+01:00", "value": 2.5, "geo_id": 8741},
            ],
        }
    }
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen(payload))
    client = EsiosClient(token="dummy", throttle=0)
    df = client.indicator(44, start="2024-01-01", end="2024-01-01", time_trunc="hour")
    assert list(df["value"]) == [1.5, 2.5]
    assert str(df["datetime"].dtype).startswith("datetime64")
    assert df.attrs["indicator_id"] == 44


def test_search_returns_catalog(monkeypatch):
    payload = {"indicators": [{"id": 884, "name": "Restricciones técnicas PBF"}]}
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen(payload))
    df = EsiosClient(token="dummy", throttle=0).search("restricciones")
    assert int(df.iloc[0]["id"]) == 884
