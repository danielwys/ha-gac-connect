"""GAC refuses SMS sign-in codes from app versions it considers old.

The library's fnc-fnc-os-version-type header is not signed, so the integration
can advertise the current GAC app version on every main-API and IoV request.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import gac_connect.client as gac_client_module
import gac_connect.const as gac_const_module

from custom_components.gac_connect import helpers
from custom_components.gac_connect.const import GAC_APP_VERSION

PUZZLE = {"code": "0000", "success": True, "data": {
    "captchaType": "blockPuzzle", "secretKey": "K" * 32 + "@DS@" + "I" * 16, "token": "tok",
    "originalImageBase64": "", "jigsawImageBase64": "", "wordList": None}}
CHECK = {"code": "0000", "success": True, "data": {"result": True}}
SENT = {"code": "0000", "success": True, "data": {"verifyCodeTicket": "sms-ticket"}}


class _Response:
    status, headers = 200, {}

    def __init__(self, body):
        self._body = body

    async def read(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _Http:
    """Minimal aiohttp.ClientSession stand-in recording every request header."""

    def __init__(self):
        self.calls = []

    def post(self, url, *, data, headers, **kwargs):
        self.calls.append((url, headers))
        if "captcha/v1/get/sec" in url:
            body = PUZZLE
        elif "captcha/v1/check/sec" in url:
            body = CHECK
        elif "send-verify-code" in url:
            body = SENT
        else:
            body = {"success": True, "data": {}}
        return _Response(json.dumps(body).encode())


def _hass():
    async def execute(fn, *args):
        return fn(*args)
    return SimpleNamespace(async_add_executor_job=AsyncMock(side_effect=execute),
                           config=SimpleNamespace(time_zone="Asia/Singapore"))


def test_singapore_sign_in_requests_advertise_the_current_app_version():
    async def run():
        http = _Http()
        with patch.object(helpers, "async_setup_limits", new=AsyncMock()):
            client = await helpers.async_build_client(_hass(), "SG", http)
        await client.start_captcha()
        await client.request_sms("91234567", 10)
        await client._iov_call("/vehicle/status", {})
        urls = [url for url, _ in http.calls]
        assert any("captcha/v1/check/sec" in url for url in urls)
        assert any("send-verify-code/sec" in url for url in urls)
        assert any("iov-sdk-access" in url for url in urls)
        assert {headers["fnc-fnc-os-version-type"] for _, headers in http.calls} == {GAC_APP_VERSION}
    asyncio.run(run())


def test_newer_library_default_is_kept(monkeypatch):
    monkeypatch.setattr(gac_client_module, "APP_VERSION", "9.9.9")
    monkeypatch.setattr(gac_const_module, "APP_VERSION", "9.9.9")
    assert helpers.advertised_app_version() == "9.9.9"
    assert helpers._apply_app_version() == {}
    assert gac_client_module.APP_VERSION == "9.9.9"


def test_unparseable_library_version_is_replaced(monkeypatch):
    monkeypatch.setattr(gac_client_module, "APP_VERSION", "unknown")
    assert helpers.advertised_app_version() == GAC_APP_VERSION


def test_library_app_version_argument_is_preferred_when_available(monkeypatch):
    class FutureClient:
        def __init__(self, region, http, store=None, *, material=None, timezone=None, app_version=None):
            self.app_version = app_version

    async def run():
        monkeypatch.setattr(helpers, "GacClient", FutureClient)
        has_slot_handler = _hass()
        has_slot_handler.async_add_executor_job = AsyncMock(return_value=Mock())
        with patch.object(helpers, "async_setup_limits", new=AsyncMock()):
            client = await helpers.async_build_client(has_slot_handler, "SG", Mock())
        assert client.app_version == GAC_APP_VERSION
    asyncio.run(run())
