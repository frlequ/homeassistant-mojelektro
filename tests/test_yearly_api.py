"""Yearly HTTP client tests. No live Informatika call."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date
from pathlib import Path

import aiohttp

from custom_components.mojelektro.moj_elektro_api import MojElektroApi
from custom_components.mojelektro.yearly import build_meter_readings_url


class _Response:
    def __init__(self, status, payload, headers=None, json_error=False):
        self.status = status
        self.headers = headers or {}
        self.payload = payload
        self.json_error = json_error
        self.json_called = False
        self.read_called = False

    async def json(self, content_type=None):
        self.json_called = True
        if self.json_error:
            raise ValueError("bad json")
        return self.payload

    async def read(self):
        self.read_called = True
        return b""

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _Session:
    def __init__(self, response=None, exc=None):
        self._response = response
        self._exc = exc
        self.calls = []

    def get(self, url, headers=None, timeout=None, **kwargs):
        self.calls.append(
            {"url": url, "headers": headers, "timeout": timeout, "kwargs": kwargs}
        )
        if self._exc is not None:
            raise self._exc
        return self._response


def _api(session, token="secret-token"):
    api = MojElektroApi(token, "12-345", 3, session)
    api.cache = {"keep": True}
    api.cache_date = "sentinel"
    api.cacheOK = True
    api.last_data = {"keep": 1}
    api.first_load = False
    return api


def _run(coro):
    return asyncio.run(coro)


def test_success_returns_both_blocks_without_touching_cache() -> None:
    blocks = [{"readingType": "import"}, {"readingType": "export"}]
    response = _Response(200, {"intervalBlocks": blocks, "messageCreated": "ignored"})
    session = _Session(response)
    api = _api(session)
    defined = {"called": False}

    def _define(r_type=None):
        defined["called"] = True
        raise AssertionError("define_request")

    api.define_request = _define
    fetched = _run(api.get_register_blocks(date(2026, 1, 1), date(2026, 1, 1)))
    assert fetched.status == 200
    assert fetched.blocks == blocks
    assert fetched.error_code is None
    assert fetched.retry_after is None
    assert defined["called"] is False
    assert not hasattr(api, "date_from")
    assert not hasattr(api, "date_to")
    assert api.cache == {"keep": True}
    assert api.cache_date == "sentinel"
    assert api.cacheOK is True
    assert api.last_data == {"keep": 1}
    assert api.first_load is False
    call = session.calls[0]
    assert call["kwargs"] == {}
    assert "params" not in call["kwargs"]
    assert call["timeout"].total == 60
    assert call["headers"]["accept"] == "application/json"
    assert call["headers"]["X-API-TOKEN"] == "secret-token"
    assert "secret-token" not in call["url"]
    assert call["url"] == build_meter_readings_url(
        "12-345",
        date(2026, 1, 1),
        date(2026, 1, 1),
    )
    assert response.json_called is True


def test_rate_limit_returns_retry_after_header(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    response = _Response(429, {"errors": []}, headers={"Retry-After": "30"})
    session = _Session(response)
    fetched = _run(
        _api(session).get_register_blocks(_day(2026, 6, 1), _day(2026, 6, 15))
    )
    assert fetched.status == 429
    assert fetched.blocks is None
    assert fetched.retry_after == "30"
    assert response.json_called is True
    assert "secret-token" not in caplog.text
    assert "api.informatika.si" not in caplog.text


def test_bad_request_exposes_error_code_without_logging_the_url(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    response = _Response(400, {"errors": [{"koda": "E_4_000", "opis": "range"}]})
    session = _Session(response)
    fetched = _run(
        _api(session).get_register_blocks(_day(2026, 1, 1), _day(2026, 6, 15))
    )
    assert fetched.status == 400
    assert fetched.blocks is None
    assert fetched.error_code == "E_4_000"
    assert fetched.retry_after is None
    assert "E_4_000" in caplog.text
    assert "secret-token" not in caplog.text
    assert "api.informatika.si" not in caplog.text
    assert "12-345" not in caplog.text


def test_validate_token_accepts_only_http_200() -> None:
    today = date(2026, 6, 15)
    ok_session = _Session(_Response(200, {"intervalBlocks": []}))
    assert _run(_api(ok_session).validate_token(today)) is None
    url = ok_session.calls[0]["url"]
    assert "startTime=2026-06-15" in url
    assert "endTime=2026-06-15" in url
    denied = _Session(_Response(401, {"errors": [{"koda": "E_1"}]}))
    assert _run(_api(denied).validate_token(today)) == "invalid_auth"
    forbidden = _Session(_Response(403, {"errors": []}))
    assert _run(_api(forbidden).validate_token(today)) == "forbidden"
    down = _Session(_Response(500, {"errors": []}))
    assert _run(_api(down).validate_token(today)) == "cannot_connect"
    offline = _Session(exc=aiohttp.ClientError("down"))
    assert _run(_api(offline).validate_token(today)) == "cannot_connect"


def test_connection_errors_do_not_mention_credentials() -> None:
    path = (
        Path(__file__).parents[1]
        / "custom_components"
        / "mojelektro"
        / "translations"
        / "en.json"
    )
    errors = json.loads(path.read_text())["config"]["error"]
    assert "credential" not in errors["cannot_connect"].lower()
    assert "credential" not in errors["forbidden"].lower()
    assert errors["forbidden"] != errors["invalid_auth"]


def test_quarter_hour_unauthorized_returns_none() -> None:
    response = _Response(401, {"errors": [{"koda": "E_1"}]})
    api = _api(_Session(response))
    assert _run(api.getMeterReadings()) is None
    assert api.last_data == {"keep": 1}


def test_other_status_still_reads_koda() -> None:
    response = _Response(500, {"errors": [{"koda": "E_9", "opis": "down"}]})
    fetched = _run(
        _api(_Session(response)).get_register_blocks(_day(2026, 1, 1), _day(2026, 1, 1))
    )
    assert fetched.status == 500
    assert fetched.blocks is None
    assert fetched.error_code == "E_9"


def test_ok_without_block_list_is_not_blocks() -> None:
    missing = _Response(200, {"usagePoint": "12-345"})
    fetched = _run(
        _api(_Session(missing)).get_register_blocks(_day(2026, 1, 1), _day(2026, 1, 1))
    )
    assert fetched.status == 200
    assert fetched.blocks is None
    empty = _Response(200, {"intervalBlocks": []})
    fetched_empty = _run(
        _api(_Session(empty)).get_register_blocks(_day(2026, 1, 1), _day(2026, 1, 1))
    )
    assert fetched_empty.blocks == []
    broken = _Response(200, None, json_error=True)
    fetched_broken = _run(
        _api(_Session(broken)).get_register_blocks(_day(2026, 1, 1), _day(2026, 1, 1))
    )
    assert fetched_broken.status == 200
    assert fetched_broken.blocks is None
    assert broken.read_called is True


def test_client_error_and_timeout_do_not_raise() -> None:
    client = _run(
        _api(_Session(exc=aiohttp.ClientError("down"))).get_register_blocks(
            _day(2026, 1, 1), _day(2026, 1, 1)
        )
    )
    assert client.status is None
    assert client.blocks is None
    timed = _run(
        _api(_Session(exc=TimeoutError())).get_register_blocks(
            _day(2026, 1, 1), _day(2026, 1, 1)
        )
    )
    assert timed.status is None
    assert timed.blocks is None


def test_get_data_does_not_call_register_blocks() -> None:
    api = MojElektroApi("secret-token", "12-345", 2, _Session())
    calls = {"register": 0}

    async def _blocked(*args, **kwargs):
        calls["register"] += 1
        raise AssertionError("yearly HTTP from getData")

    async def _readings(r_type=None):
        return None

    async def _blok():
        return {}

    api.get_register_blocks = _blocked
    api.getMeterReadings = _readings
    api.get_casovni_blok = _blok
    api.last_data = None
    result = _run(api.getData())
    assert calls["register"] == 0
    assert result == {}
    assert api.last_data == {}


def _day(year: int, month: int, day: int) -> date:
    return date(year, month, day)
