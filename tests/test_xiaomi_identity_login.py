from __future__ import annotations

import json
import sys
import types
import unittest
from pathlib import Path
from typing import Any, Callable

# Load connector modules without executing Home Assistant package __init__.
_ROOT = Path(__file__).resolve().parents[1]
_COMPONENT = _ROOT / "custom_components" / "xiaomi_cloud_map_extractor"


def _ensure_pkg(name: str, path: Path) -> None:
    module = types.ModuleType(name)
    module.__path__ = [str(path)]
    module.__package__ = name
    sys.modules[name] = module


if "vacuum_map_parser_base" not in sys.modules:
    vacuum_base = types.ModuleType("vacuum_map_parser_base")
    vacuum_map_data = types.ModuleType("vacuum_map_parser_base.map_data")
    vacuum_map_data.OutputObject = object
    sys.modules["vacuum_map_parser_base"] = vacuum_base
    sys.modules["vacuum_map_parser_base.map_data"] = vacuum_map_data

_ensure_pkg("custom_components", _ROOT / "custom_components")
_ensure_pkg("custom_components.xiaomi_cloud_map_extractor", _COMPONENT)
_ensure_pkg("custom_components.xiaomi_cloud_map_extractor.connector", _COMPONENT / "connector")
_ensure_pkg(
    "custom_components.xiaomi_cloud_map_extractor.connector.utils",
    _COMPONENT / "connector" / "utils",
)
_ensure_pkg(
    "custom_components.xiaomi_cloud_map_extractor.connector.xiaomi_cloud",
    _COMPONENT / "connector" / "xiaomi_cloud",
)

from custom_components.xiaomi_cloud_map_extractor.connector.utils.exceptions import (
    InvalidTwoFactorCodeException,
    TwoFactorAuthRequiredException,
    TwoFactorCompletionException,
)
from custom_components.xiaomi_cloud_map_extractor.connector.xiaomi_cloud.connector import (
    XiaomiCloudConnector,
)
from custom_components.xiaomi_cloud_map_extractor.connector.xiaomi_cloud.const import (
    IDENTITY_FLAG_EMAIL,
    IDENTITY_FLAG_PHONE,
)
from custom_components.xiaomi_cloud_map_extractor.connector.xiaomi_cloud.utils import to_json

VERIFY_EMAIL_PREFIX_BODY = (
    '&&&START&&&{"code":2,"flag":4,"options":[4],"version":"v2",'
    '"showFastUpdateEmailLink":false,"option":4}'
)
SUCCESS_LOCATION = "https://account.xiaomi.com/identity/result/check?nonce=abc"
AUTH2_END = "https://account.xiaomi.com/pass/serviceLoginAuth2/end?sid=xiaomiio"
STS_URL = "https://sts.api.io.mi.com/sts?follow=1"
SSECURITY = "AAAABBBBCCCCDDDD"


class FakeMorsel:
    def __init__(self, key: str, value: str, extra: dict[str, Any] | None = None):
        self.key = key
        self.value = value
        self._extra = extra or {}

    def get(self, name: str, default: Any = None) -> Any:
        return self._extra.get(name, default)


class FakeCookieMap:
    def __init__(self, cookies: dict[str, FakeMorsel]):
        self._cookies = cookies

    def get(self, name: str) -> FakeMorsel | None:
        return self._cookies.get(name)

    def __contains__(self, name: object) -> bool:
        return name in self._cookies


class FakeCookieJar:
    def __init__(self) -> None:
        self._cookies: dict[str, FakeMorsel] = {}

    def update_cookies(self, cookies: dict[str, str], response_url: Any = None) -> None:
        for key, value in cookies.items():
            self._cookies[key] = FakeMorsel(key, str(value))

    def filter_cookies(self, url: str) -> FakeCookieMap:
        return FakeCookieMap(self._cookies)

    def set(self, key: str, value: str, **extra: Any) -> None:
        self._cookies[key] = FakeMorsel(key, value, extra)

    def __iter__(self):
        return iter(self._cookies.values())


class FakeResponse:
    def __init__(
        self,
        status: int = 200,
        body: str = "",
        headers: dict[str, str] | None = None,
        url: str = "https://account.xiaomi.com/",
    ):
        self.status = status
        self._body = body
        self.headers = headers or {}
        self.cookies = FakeCookieMap({})
        self.url = url

    async def text(self) -> str:
        return self._body

    async def json(self) -> Any:
        return json.loads(self._body)

    async def read(self) -> bytes:
        return self._body.encode()


class RouterSession:
    def __init__(self) -> None:
        self.cookie_jar = FakeCookieJar()
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self._handlers: list[tuple[str, str, Callable[..., FakeResponse] | FakeResponse]] = []

    def add(
        self,
        method: str,
        contains: str,
        response: Callable[..., FakeResponse] | FakeResponse,
    ) -> None:
        self._handlers.append((method.upper(), contains, response))

    def detach(self) -> None:
        return None

    async def get(self, url: Any, **kwargs: Any) -> FakeResponse:
        return await self._dispatch("GET", url, kwargs)

    async def post(self, url: Any, **kwargs: Any) -> FakeResponse:
        return await self._dispatch("POST", url, kwargs)

    async def _dispatch(self, method: str, url: Any, kwargs: dict[str, Any]) -> FakeResponse:
        url_s = str(url)
        self.calls.append((method, url_s, kwargs))
        for handler_method, contains, response in self._handlers:
            if handler_method == method and contains in url_s:
                if callable(response):
                    return response(self, method, url_s, kwargs)
                return response
        raise AssertionError(f"Unhandled {method} {url_s}")

    def urls(self, method: str | None = None) -> list[str]:
        return [url for call_method, url, _ in self.calls if method is None or call_method == method]


def _json_body(payload: dict[str, Any]) -> str:
    return "&&&START&&&" + json.dumps(payload)


def _two_factor_exception(flag: int = IDENTITY_FLAG_EMAIL) -> TwoFactorAuthRequiredException:
    return TwoFactorAuthRequiredException(
        url="https://account.xiaomi.com/fe/service/identity/authStart?sid=xiaomiio&context=ctx1",
        headers={"User-Agent": "test-agent", "Content-Type": "application/x-www-form-urlencoded"},
        context="ctx1",
        flag=flag,
        masked_destination="a***@example.com",
    )


class ToJsonTests(unittest.TestCase):
    def test_strips_xiaomi_prefix(self) -> None:
        parsed = to_json(VERIFY_EMAIL_PREFIX_BODY)
        self.assertEqual(parsed["code"], 2)
        self.assertEqual(parsed["flag"], 4)
        self.assertNotIn("location", parsed)


class IdentityFlagTests(unittest.TestCase):
    def test_prefers_xiaomi_flag_when_supported(self) -> None:
        self.assertEqual(
            XiaomiCloudConnector._select_identity_flag({"flag": 4, "options": [4, 8]}),
            IDENTITY_FLAG_PHONE,
        )

    def test_falls_back_to_email(self) -> None:
        self.assertEqual(XiaomiCloudConnector._select_identity_flag({}), IDENTITY_FLAG_EMAIL)
        self.assertEqual(
            XiaomiCloudConnector._select_identity_flag({"options": [8]}),
            IDENTITY_FLAG_EMAIL,
        )


class TwoFactorLoginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.session = RouterSession()
        self.connector = XiaomiCloudConnector(lambda: self.session)
        await self.connector.create_session()

    async def test_prefixed_code2_does_not_hit_result_check(self) -> None:
        self.session.add(
            "POST",
            "identity/auth/verifyEmail",
            FakeResponse(body=VERIFY_EMAIL_PREFIX_BODY),
        )

        with self.assertRaises(TwoFactorCompletionException):
            await self.connector.continue_login_with_two_factor("123456", _two_factor_exception())

        self.assertTrue(any("verifyEmail" in url for url in self.session.urls("POST")))
        self.assertFalse(any("result/check" in url for url in self.session.urls()))

    async def test_wrong_ticket_raises_invalid_code(self) -> None:
        self.session.add(
            "POST",
            "identity/auth/verifyEmail",
            FakeResponse(body=_json_body({"code": 70016, "description": "invalid ticket"})),
        )

        with self.assertRaises(InvalidTwoFactorCodeException):
            await self.connector.continue_login_with_two_factor("000000", _two_factor_exception())

    async def test_verify_email_location_completes_session(self) -> None:
        def sts(_session: RouterSession, _method: str, _url: str, _kwargs: dict[str, Any]) -> FakeResponse:
            _session.cookie_jar.set("serviceToken", "service-token-value")
            _session.cookie_jar.set("userId", "12345", **{"max-age": "2592000"})
            _session.cookie_jar.set("cUserId", "c-user")
            return FakeResponse(status=200, body="ok", url=STS_URL)

        self.session.add(
            "POST",
            "identity/auth/verifyEmail",
            FakeResponse(body=_json_body({"code": 0, "location": SUCCESS_LOCATION})),
        )
        self.session.add(
            "GET",
            "identity/result/check",
            FakeResponse(status=302, headers={"Location": AUTH2_END}),
        )
        self.session.add(
            "GET",
            "serviceLoginAuth2/end",
            FakeResponse(
                status=302,
                headers={
                    "Location": STS_URL,
                    "extension-pragma": json.dumps({"ssecurity": SSECURITY, "psecurity": "p"}),
                },
            ),
        )
        self.session.add("GET", "sts.api.io.mi.com", sts)

        result = await self.connector.continue_login_with_two_factor(
            "654321", _two_factor_exception()
        )

        self.assertTrue(result)
        self.assertEqual(self.connector._session_data.ssecurity, SSECURITY)
        self.assertEqual(self.connector._session_data.serviceToken, "service-token-value")
        self.assertEqual(self.connector._session_data.userId, "12345")
        self.assertTrue(self.connector.is_authenticated())

    async def test_service_login_fallback_when_auth2_chain_has_no_ssecurity(self) -> None:
        def service_login(
            _session: RouterSession, _method: str, _url: str, _kwargs: dict[str, Any]
        ) -> FakeResponse:
            _session.cookie_jar.set("serviceToken", "from-service-login")
            return FakeResponse(
                body=_json_body(
                    {
                        "code": 0,
                        "ssecurity": SSECURITY,
                        "userId": "99",
                        "cUserId": "c99",
                        "location": STS_URL,
                    }
                )
            )

        def sts(_session: RouterSession, _method: str, _url: str, _kwargs: dict[str, Any]) -> FakeResponse:
            token = FakeMorsel("serviceToken", "from-service-login")
            _session.cookie_jar.set("serviceToken", "from-service-login")
            response = FakeResponse(status=200, body="ok", url=STS_URL)
            response.cookies = FakeCookieMap({"serviceToken": token})
            return response

        self.session.add(
            "POST",
            "identity/auth/verifyEmail",
            FakeResponse(body=_json_body({"code": 0, "location": SUCCESS_LOCATION})),
        )
        self.session.add(
            "GET",
            "identity/result/check",
            FakeResponse(status=302, headers={"Location": AUTH2_END}),
        )
        self.session.add(
            "GET",
            "serviceLoginAuth2/end",
            FakeResponse(status=200, body="<html>no pragma</html>"),
        )
        self.session.add("GET", "pass/serviceLogin?", service_login)
        self.session.add("GET", "sts.api.io.mi.com", sts)

        result = await self.connector.continue_login_with_two_factor(
            "654321", _two_factor_exception()
        )
        self.assertTrue(result)
        self.assertEqual(self.connector._session_data.ssecurity, SSECURITY)
        self.assertEqual(self.connector._session_data.serviceToken, "from-service-login")

    async def test_raise_two_factor_uses_identity_list_flag_and_probe(self) -> None:
        self.session.add(
            "GET",
            "authStart",
            FakeResponse(url="https://account.xiaomi.com/fe/service/identity/authStart?sid=xiaomiio&context=ctx1"),
        )
        self.session.add(
            "GET",
            "identity/list",
            FakeResponse(body=_json_body({"code": 0, "flag": 8, "options": [8]})),
        )
        self.session.add(
            "GET",
            "identity/auth/verifyEmail",
            FakeResponse(body=_json_body({"code": 0, "maskedEmail": "a***@example.com"})),
        )
        self.session.add(
            "POST",
            "sendEmailTicket",
            FakeResponse(body=_json_body({"code": 0})),
        )

        with self.assertRaises(TwoFactorAuthRequiredException) as raised:
            await self.connector._raise_two_factor_exception(
                "https://account.xiaomi.com/fe/service/identity/authStart?sid=xiaomiio&context=ctx1"
            )

        self.assertEqual(raised.exception.flag, IDENTITY_FLAG_EMAIL)
        self.assertEqual(raised.exception.masked_destination, "a***@example.com")
        get_urls = self.session.urls("GET")
        self.assertTrue(any("verifyEmail" in url for url in get_urls))
        self.assertTrue(any("sendEmailTicket" in url for url in self.session.urls("POST")))

    async def test_phone_flag_uses_verify_phone(self) -> None:
        self.session.add(
            "POST",
            "identity/auth/verifyPhone",
            FakeResponse(body=_json_body({"code": 0, "location": SUCCESS_LOCATION})),
        )
        self.session.add(
            "GET",
            "identity/result/check",
            FakeResponse(status=302, headers={"Location": AUTH2_END}),
        )
        self.session.add(
            "GET",
            "serviceLoginAuth2/end",
            FakeResponse(
                status=302,
                headers={
                    "Location": STS_URL,
                    "extension-pragma": json.dumps({"ssecurity": SSECURITY}),
                },
            ),
        )

        def sts(_session: RouterSession, _method: str, _url: str, _kwargs: dict[str, Any]) -> FakeResponse:
            _session.cookie_jar.set("serviceToken", "sms-token")
            return FakeResponse(status=200, body="ok", url=STS_URL)

        self.session.add("GET", "sts.api.io.mi.com", sts)

        result = await self.connector.continue_login_with_two_factor(
            "111111", _two_factor_exception(flag=IDENTITY_FLAG_PHONE)
        )
        self.assertTrue(result)
        self.assertTrue(any("verifyPhone" in url for url in self.session.urls("POST")))
        self.assertFalse(any("verifyEmail" in url for url in self.session.urls("POST")))
