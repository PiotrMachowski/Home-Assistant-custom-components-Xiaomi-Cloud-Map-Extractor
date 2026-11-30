from __future__ import annotations
import asyncio
import base64
import datetime
import hashlib
import json
import locale
import logging
import time
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Optional, Self, Unpack, Any
from urllib.parse import parse_qs, urlparse

import tzlocal
from aiohttp import ClientSession, ClientResponse
from aiohttp.client import _RequestOptions, ClientTimeout
from aiohttp.typedefs import StrOrURL
from yarl import URL

from .const import AVAILABLE_SERVERS, IDENTITY_FLAG_EMAIL, IDENTITY_FLAG_PHONE, SERVER_CN
from .utils import (
    create_xiaomi_cookie_jar,
    decrypt_rc4,
    generate_agent,
    generate_device_id,
    generate_enc_params,
    generate_nonce,
    identity_channel_name,
    to_json,
)
from ..utils.exceptions import (
    CaptchaRequiredException,
    FailedConnectionException,
    FailedLoginException,
    InvalidCredentialsException,
    InvalidTwoFactorCodeException,
    TwoFactorAuthRequiredException,
    TwoFactorCompletionException,
)
from ..utils.dict_operations import path_extractor

_LOGGER = logging.getLogger(__name__)
_INVALID_TICKET_CODES = {70014, 70016}


@dataclass
class XiaomiCloudConnectorConfig:
    username: str | None
    password: str | None
    server: str
    user_id: str
    c_user_id: str
    service_token: str
    expiration: datetime.datetime
    ssecurity: str
    device_id: str

    @classmethod
    def from_dict(
        cls, data: dict[str, str] | XiaomiCloudConnectorConfig
    ) -> XiaomiCloudConnectorConfig:
        _LOGGER.debug("Restoring connector config...")
        if isinstance(data, XiaomiCloudConnectorConfig):
            return data
        expiration = data["expiration"]
        if expiration is not None:
            expiration = datetime.datetime.fromisoformat(expiration)
        return cls(**{**data, "expiration": expiration})


@dataclass
class XiaomiCloudHome:
    home_id: int
    owner: int


@dataclass
class XiaomiCloudDeviceInfo:
    device_id: str
    name: str
    model: str
    token: str
    spec_type: str
    local_ip: str | None
    mac: str | None
    server: str
    home_id: int
    user_id: int

    def is_vacuum(self) -> bool:
        spec = str(self.spec_type or "").lower()
        model = str(self.model or "").lower()
        return "vacuum" in spec or "vacuum" in model


def sample_spec_types(devices: list[XiaomiCloudDeviceInfo], limit: int = 8) -> list[str]:
    samples: list[str] = []
    seen: set[str] = set()
    for device in devices:
        spec = str(device.spec_type or "")
        if spec in seen:
            continue
        seen.add(spec)
        samples.append(spec[:80])
        if len(samples) >= limit:
            break
    return samples


def _device_spec_type(raw_device: dict[str, Any]) -> str:
    spec = raw_device.get("spec_type")
    extra = raw_device.get("extra")
    if not spec and isinstance(extra, dict):
        spec = extra.get("spec_type")
    if isinstance(spec, list):
        return " ".join(str(item) for item in spec if item)
    return str(spec or "")


@dataclass
class XiaomiCloudSessionData:
    session: ClientSession
    headers: dict[str, str]
    ssecurity: str | None = None
    userId: str | None = None
    cUserId: str | None = None
    serviceToken: str | None = None
    expiration: datetime.datetime | None = None

    def is_authenticated(self) -> bool:
        _LOGGER.debug("Authentication check: " + self.__repr__())
        return self.serviceToken is not None and self.expiration > datetime.datetime.now() + datetime.timedelta(days=1)

    async def get(self: Self, url: StrOrURL, **kwargs: Unpack[_RequestOptions]):
        passed_headers = kwargs.pop("headers", {})
        return await self.session.get(url, headers={**passed_headers, **self.headers}, **kwargs)

    async def post(self: Self, url: StrOrURL, **kwargs: Unpack[_RequestOptions]) -> ClientResponse:
        passed_headers = kwargs.pop("headers", {})
        return await self.session.post(url, headers={**passed_headers, **self.headers}, **kwargs)

    def apply_from_parameters(self):
        cookie_jar = self.session.cookie_jar
        domains = [
            "https://account.xiaomi.com",
            "https://api.io.mi.com",
            "https://sts.api.io.mi.com",
        ]
        cookies = {
            k: str(v)
            for k, v in {
                "serviceToken": self.serviceToken,
                "yetAnotherServiceToken": self.serviceToken,
                "userId": self.userId,
                "cUserId": self.cUserId,
            }.items()
            if v is not None
        }
        for domain in domains:
            cookie_jar.update_cookies(cookies, URL(domain))


# noinspection PyBroadException
class XiaomiCloudConnector:
    _username: str | None
    _password: str | None
    _long_polling_url: str | None
    _session_data: XiaomiCloudSessionData | None
    _locale: str
    _timezone: str
    _sign: str | None
    server: str | None

    def __init__(self: Self, session_creator: Callable[[], ClientSession], server: str | None = None):
        self._username = None
        self._password = None
        self._session_creator = session_creator
        self._locale = locale.getdefaultlocale()[0] or "en_GB"
        timezone = datetime.datetime.now(tzlocal.get_localzone()).strftime('%z')
        self._timezone = f"GMT{timezone[:-2]}:{timezone[-2:]}"
        self.server = server
        self._session_data = None
        self._long_polling_url = None
        self.device_id = generate_device_id()
        self._identity_ticket_sent = False

    async def create_session(self: Self) -> None:
        if self._session_data is not None and self._session_data.session is not None:
            self._session_data.session.detach()
        agent = generate_agent()
        session = self._session_creator()
        self._ensure_identity_cookie_jar(session)
        cookies = {
            "sdkVerdion": "accountsdk-18.8.15",
            "deviceId": self.device_id
        }
        session.cookie_jar.update_cookies(cookies, response_url=URL("mi.com"))
        session.cookie_jar.update_cookies(cookies, response_url=URL("xiaomi.com"))
        headers = {"User-Agent": agent, "Content-Type": "application/x-www-form-urlencoded"}

        self._session_data = XiaomiCloudSessionData(session, headers)
        self._identity_ticket_sent = False

    async def login_with_credentials(self: Self, username: str, password: str) -> str | None:
        self._username = username
        self._password = password
        _LOGGER.debug("Logging in...")
        await self.create_session()
        sign = await self._login_with_credentials_step_1()
        if not sign.startswith('http'):
            location = await self._login_with_credentials_step_2(sign)
        else:
            location = sign
        await self._login_with_credentials_step_3(location)
        _LOGGER.debug("Logged in.")
        return self._session_data.serviceToken

    async def _login_with_credentials_step_1(self: Self) -> str:
        _LOGGER.debug("Xiaomi cloud login - step 1")
        url = "https://account.xiaomi.com/pass/serviceLogin?sid=xiaomiio&_json=true"
        cookies = {
            "userId": self._username
        }

        try:
            response = await self._session_data.get(url, cookies=cookies)
            _LOGGER.debug("Xiaomi cloud login - step 1 status: %s", response.status)
            response_text = await response.text()
            _LOGGER.debug("Xiaomi cloud login - step 1 content: %s", response_text)
            response_json = to_json(response_text)
        except Exception:
            raise FailedLoginException()

        successful = response.status == 200 and "_sign" in response_json
        if successful:
            sign = response_json["_sign"]
            _LOGGER.debug("Xiaomi cloud login - step 1 sign: %s", sign)
            return sign

        _LOGGER.debug("Xiaomi cloud login - step 1 sign missing")
        return ""

    async def _login_with_credentials_step_2(
        self: Self,
        sign: str,
        captcha_code: str | None = None,
        start_identity: bool = True,
    ) -> str:
        _LOGGER.debug("Xiaomi cloud login - step 2")
        url = "https://account.xiaomi.com/pass/serviceLoginAuth2"
        params = {
            "sid": "xiaomiio",
            "hash": hashlib.md5(str.encode(self._password)).hexdigest().upper(),
            "callback": "https://sts.api.io.mi.com/sts",
            "qs": "%3Fsid%3Dxiaomiio%26_json%3Dtrue",
            "user": self._username,
            "_sign": sign,
            "_json": "true"
        }
        if captcha_code:
            params["captCode"] = captcha_code
        try:
            response = await self._session_data.post(url, params=params)
            _LOGGER.debug("Xiaomi cloud login - step 2 status: %s", response.status)
            response_text = await response.text()
            _LOGGER.debug("Xiaomi cloud login - step 2 content: %s", response_text)
            response_json = to_json(response_text)
        except Exception:
            raise InvalidCredentialsException()
        if response.status == 200:
            if "ssecurity" in response_json:
                location = response_json["location"]
                self._session_data.ssecurity = response_json["ssecurity"]
                self._session_data.userId = response_json["userId"]
                self._session_data.cUserId = response_json["cUserId"]
                max_age = int(response.cookies.get("userId").get("max-age"))
                self._session_data.expiration = datetime.datetime.now() + datetime.timedelta(seconds=max_age)
                self.two_factor_auth_url = None
                return location
            else:
                if (two_factor_url := response_json.get("notificationUrl", None)) is not None:
                    two_factor_url = self._absolutize_account_url(two_factor_url)
                    _LOGGER.warning(
                        "Additional authentication required. " +
                        "Open following URL using device that has the same public IP, " +
                        "as your Home Assistant instance: %s ",
                        two_factor_url)
                    if start_identity:
                        await self._raise_two_factor_exception(two_factor_url)
                    context = parse_qs(urlparse(two_factor_url).query).get("context", [""])[0]
                    raise TwoFactorAuthRequiredException(
                        url=two_factor_url,
                        headers=dict(self._session_data.headers),
                        context=context,
                        locale=self._identity_locale(two_factor_url),
                    )
                elif (captcha_url := response_json.get("captchaUrl", None)) is not None:
                    self._sign = sign
                    if captcha_url.startswith("/"):
                        captcha_url = "https://account.xiaomi.com" + response_json["captchaUrl"]
                    captcha_response = await self._session_data.get(captcha_url)
                    captcha_data = await captcha_response.read()
                    raise CaptchaRequiredException(captcha_url, captcha_data)
        raise InvalidCredentialsException()

    async def _login_with_credentials_step_3(self: Self, location: str) -> None:
        _LOGGER.debug("Xiaomi cloud login - step 3 (location: %s)", location)
        try:
            response = await self._session_data.get(location)
            _LOGGER.debug("Xiaomi cloud login - step 3 status: %s", response.status)
            response_text = await response.text()
            _LOGGER.debug("Xiaomi cloud login - step 3 content: %s", response_text)
        except Exception:
            raise InvalidCredentialsException()
        if response.status == 200 and "serviceToken" in response.cookies:
            self._session_data.serviceToken = response.cookies.get("serviceToken").value
        else:
            raise InvalidCredentialsException()

    async def login_with_qr_get_code(self: Self) -> tuple[bytes, str]:
        await self.create_session()

        resp = await self._session_data.get("https://account.xiaomi.com/pass/serviceLogin?sid=xiaomiio&_json=true")
        if resp.status != 200:
            _LOGGER.debug("Step 1 of QR login failed (code %s): %s", resp.status, await resp.text())
            raise FailedLoginException("Step 1 of QR login failed")

        # step 2
        json_resp = to_json(await resp.text())
        location = json_resp["location"]
        location_parsed = dict(URL(location).query)

        data = {
            "_qrsize": "480",
            "qs": json_resp["qs"],
            "bizDeviceType": "",
            "callback": json_resp["callback"],
            "_json": "true",
            "theme": "",
            "sid": "xiaomiio",
            "needTheme": "false",
            "showActiveX": "false",
            "serviceParam": location_parsed["serviceParam"],
            "_local": "zh_CN",
            "_sign": json_resp["_sign"],
            "_dc": str(int(time.time() * 1000)),
        }
        url = URL("https://account.xiaomi.com/longPolling/loginUrl").with_query(data)
        resp = await self._session_data.get(url)

        if resp.status != 200:
            _LOGGER.debug("Xiaomi cloud qr login - Failed to obtain the QR code URL (code %s): %s", resp.status, await resp.text())
            raise FailedLoginException('Failed to obtain the QR code URL')

        json_resp = to_json(await resp.text())
        if json_resp["code"] != 0:
            _LOGGER.debug("Xiaomi cloud qr login - QR code unavailable (code %s): %s", json_resp['code'], json_resp['desc'])
            raise FailedLoginException("QR code unavailable")

        _LOGGER.debug("Xiaomi cloud qr login - JSON response: %s", json_resp)
        qr_response = await self._session_data.get(json_resp["qr"])
        qr_data = await qr_response.read()
        self._long_polling_url = json_resp["lp"]

        return qr_data, json_resp["loginUrl"]

    async def login_with_qr_wait_for_completion(self: Self) -> None:
        try:
            resp = await self._session_data.get(self._long_polling_url,
                                                timeout=ClientTimeout(total=60),
                                                headers={'Connection': 'keep-alive'})
        except asyncio.TimeoutError:
            _LOGGER.debug("Xiaomi cloud qr login - Timeout, please try again")
            raise FailedLoginException("Timeout, please try again")
        if resp.status != 200:
            _LOGGER.debug("Xiaomi cloud qr login - Long polling failed (code %s): %s", resp.status, await resp.text())
            raise FailedLoginException("Long polling failed, please try again")

        json_resp = to_json(await resp.text())
        max_age = int(resp.cookies.get("userId").get("max-age"))

        if json_resp['code'] != 0:
            _LOGGER.debug("Xiaomi cloud qr login - Long polling succeeded, but returned error %s: %s", json_resp['code'], json_resp['desc'])
            raise FailedLoginException("Long polling succeeded, but returned error")

        resp = await self._session_data.get(json_resp["location"])
        if resp.status != 200:
            _LOGGER.debug("Xiaomi cloud qr login - Failed to obtain last jump position %s: %s", resp.status, await resp.text())
            raise FailedLoginException("Failed to obtain last jump position")

        _LOGGER.debug("Xiaomi cloud qr login - JSON response polling: %s", json_resp)

        self._session_data.userId = json_resp["userId"]
        self._session_data.ssecurity = json_resp["ssecurity"]

        self._session_data.serviceToken = resp.cookies.get("serviceToken").value
        self._session_data.expiration = datetime.datetime.now() + datetime.timedelta(seconds=max_age)
        _LOGGER.debug("Xiaomi cloud qr login - session data: %s", self._session_data)

    async def continue_login_with_captcha(self: Self, captcha_code: str) -> str | None:
        _LOGGER.debug("Continuing login with captcha entered.")

        location = await self._login_with_credentials_step_2(self._sign, captcha_code)
        await self._login_with_credentials_step_3(location)

        _LOGGER.debug("Logged in.")
        return self._session_data.serviceToken

    async def _read_account_json(self, response: ClientResponse) -> dict[str, Any]:
        try:
            text = await response.text()
        except Exception:
            return {}
        if not text:
            return {}
        try:
            parsed = to_json(text)
        except Exception:
            _LOGGER.debug(
                "Account response was not JSON (http=%s, length=%s)",
                getattr(response, "status", None),
                len(text),
            )
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _cookie_from_response(self, response: ClientResponse, name: str) -> str:
        try:
            cookies = getattr(response, "cookies", None)
            if cookies is None:
                return ""
            cookie = cookies.get(name)
            if cookie is None:
                return ""
            value = getattr(cookie, "value", cookie)
            return str(value) if value else ""
        except Exception:
            return ""

    def _cookie_names(self) -> list[str]:
        try:
            names = {getattr(cookie, "key", "") for cookie in self._session_data.session.cookie_jar}
            return sorted(name for name in names if name)
        except Exception:
            return []

    @staticmethod
    def _response_cookie_names(response: ClientResponse) -> list[str]:
        try:
            cookies = getattr(response, "cookies", None)
            if cookies is None:
                return []
            if hasattr(cookies, "keys"):
                return sorted(str(name) for name in cookies.keys())
            stored = getattr(cookies, "_cookies", None)
            if isinstance(stored, dict):
                return sorted(str(name) for name in stored)
            return []
        except Exception:
            return []

    def _identity_request_cookies(
        self,
        identity_session: str | None = None,
        *,
        include_ick: bool = True,
    ) -> dict[str, str]:
        cookies: dict[str, str] = {}
        session_value = identity_session or self._cookie_value("identity_session")
        if session_value:
            cookies["identity_session"] = session_value
        if include_ick:
            ick = self._cookie_value("ick")
            if ick:
                cookies["ick"] = ick
            u_locale = self._cookie_value("uLocale")
            if u_locale:
                cookies["uLocale"] = u_locale
        return cookies

    def _remember_identity_session(self, identity_session: str) -> None:
        try:
            self._session_data.session.cookie_jar.update_cookies(
                {"identity_session": identity_session},
                URL("https://account.xiaomi.com/identity/"),
            )
        except Exception as err:
            _LOGGER.debug(
                "Unable to store identity_session cookie on jar: %s",
                type(err).__name__,
            )

    def _url_path(self, url: str | None) -> str:
        return urlparse(str(url or "")).path or str(url or "")

    async def _identity_request(
        self,
        method: str,
        url: str,
        *,
        identity_session: str | None = None,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        allow_redirects: bool = True,
        include_ick: bool = True,
    ) -> tuple[ClientResponse, dict[str, Any]]:
        cookies = self._identity_request_cookies(identity_session, include_ick=include_ick)
        path = self._url_path(url)
        _LOGGER.debug(
            "Xiaomi identity request %s %s param_keys=%s data_keys=%s extra_cookie_names=%s",
            method,
            path,
            sorted((params or {}).keys()),
            sorted((data or {}).keys()),
            sorted(cookies.keys()),
        )
        kwargs: dict[str, Any] = {
            "headers": headers or {},
            "cookies": cookies,
            "allow_redirects": allow_redirects,
        }
        if params:
            kwargs["params"] = params
        if method.upper() == "POST":
            kwargs["data"] = data or {}
            response = await self._session_data.post(url, **kwargs)
        else:
            response = await self._session_data.get(url, **kwargs)
        parsed = await self._read_account_json(response)
        location_header = response.headers.get("Location") if response.headers else None
        _LOGGER.debug(
            "Xiaomi identity response %s %s: http=%s json_code=%s flag=%s options=%s location=%s set_cookie_names=%s jar_cookie_names=%s",
            method,
            self._url_path(str(getattr(response, "url", url) or url)),
            getattr(response, "status", None),
            parsed.get("code") if parsed else None,
            parsed.get("flag") if parsed else None,
            parsed.get("options") if parsed else None,
            bool((parsed or {}).get("location") or location_header),
            self._response_cookie_names(response),
            self._cookie_names(),
        )
        return response, parsed

    def _cookie_value(self, name: str, url: str = "https://account.xiaomi.com/identity/") -> str:
        try:
            cookie = self._session_data.session.cookie_jar.filter_cookies(url).get(name)
            if cookie:
                return cookie.value
        except Exception:
            pass
        try:
            for cookie in self._session_data.session.cookie_jar:
                if getattr(cookie, "key", None) == name:
                    return cookie.value
        except Exception:
            return ""
        return ""

    def _identity_locale(self, notification_url: str | None = None) -> str:
        if notification_url:
            locale = parse_qs(urlparse(notification_url).query).get("_locale", [None])[0]
            if locale:
                return locale
        return self._locale or "en_US"

    @staticmethod
    def _ensure_identity_cookie_jar(session: ClientSession) -> None:
        jar = getattr(session, "cookie_jar", None)
        if jar is None:
            return
        unsafe = getattr(jar, "_unsafe", None)
        quote_cookie = getattr(jar, "_quote_cookie", None)
        if unsafe is True and quote_cookie is False:
            return
        if not hasattr(session, "_cookie_jar"):
            return
        replacement = create_xiaomi_cookie_jar()
        try:
            for cookie in jar:
                replacement.update_cookies({cookie.key: cookie.value})
        except Exception:
            pass
        session._cookie_jar = replacement  # noqa: SLF001

    @staticmethod
    def _absolutize_account_url(url: str | None) -> str | None:
        if not url:
            return url
        if url.startswith("/"):
            return "https://account.xiaomi.com" + url
        return url

    @staticmethod
    def _select_identity_flag(list_json: dict[str, Any]) -> int:
        options = list_json.get("options") or []
        if not isinstance(options, list):
            options = []
        supported = [option for option in options if option in (IDENTITY_FLAG_PHONE, IDENTITY_FLAG_EMAIL)]
        preferred = list_json.get("flag")
        if preferred in supported:
            return preferred
        if IDENTITY_FLAG_EMAIL in supported:
            return IDENTITY_FLAG_EMAIL
        if supported:
            return supported[0]
        if preferred in (IDENTITY_FLAG_PHONE, IDENTITY_FLAG_EMAIL):
            return preferred
        return IDENTITY_FLAG_EMAIL

    async def _raise_two_factor_exception(self, notification_url: str) -> None:
        """Start Xiaomi identity 2FA and raise with data needed to continue.

        Sequence matches Xiaomi Miot Auto's current xiaomi_cloud login:
        GET authStart → GET /identity/list (captures identity_session) →
        GET /identity/auth/verify{Channel}?_flag=&_json=true (binds channel,
        does not send the code) → POST /identity/auth/send{Channel}Ticket
        (this is what emails/SMS the ticket). identity_session is attached
        explicitly on every identity call after list.
        """
        headers = dict(self._session_data.headers)
        locale = self._identity_locale(notification_url)
        parsed_url = urlparse(notification_url)
        query = {key: values[0] for key, values in parse_qs(parsed_url.query).items() if values}
        context = query.get("context", "")
        identity_session = self._cookie_value("identity_session")

        await self._identity_request("GET", notification_url, headers=headers)

        list_url = parsed_url._replace(path="/identity/list").geturl()
        list_response, list_json = await self._identity_request(
            "GET",
            list_url,
            headers=headers,
        )
        identity_session = (
            self._cookie_from_response(list_response, "identity_session")
            or self._cookie_value("identity_session")
            or identity_session
        )
        if identity_session:
            self._remember_identity_session(identity_session)

        flag = self._select_identity_flag(list_json)
        channel = identity_channel_name(flag)
        _LOGGER.debug(
            "Xiaomi identity selected channel=%s flag=%s identity_session=%s",
            channel,
            flag,
            "present" if identity_session else "missing",
        )
        masked = list_json.get("maskedEmail") or list_json.get("maskedPhone") or list_json.get("maskedUserId")

        if channel:
            _probe_response, probe_json = await self._identity_request(
                "GET",
                f"https://account.xiaomi.com/identity/auth/verify{channel}",
                identity_session=identity_session,
                params={"_flag": str(flag), "_json": "true"},
                headers=headers,
                include_ick=False,
            )
            if isinstance(probe_json, dict) and probe_json.get("code") == 0:
                masked = (
                    probe_json.get("maskedEmail")
                    or probe_json.get("maskedPhone")
                    or masked
                )
                send_json = await self._send_identity_ticket(
                    channel, flag, headers, identity_session=identity_session
                )
                if send_json:
                    masked = (
                        send_json.get("maskedEmail")
                        or send_json.get("maskedPhone")
                        or masked
                    )
            else:
                _LOGGER.warning(
                    "Xiaomi identity verify%s probe did not succeed (code=%s); not sending a ticket",
                    channel,
                    probe_json.get("code") if isinstance(probe_json, dict) else None,
                )

        raise TwoFactorAuthRequiredException(
            url=notification_url,
            headers=headers,
            context=context,
            flag=flag,
            masked_destination=str(masked) if masked else None,
            locale=locale,
            identity_session=identity_session or None,
            ticket_sent=self._identity_ticket_sent,
        )

    async def _send_identity_ticket(
        self,
        channel: str,
        flag: int,
        headers: dict[str, str],
        *,
        identity_session: str | None = None,
        captcha_code: str = "",
    ) -> dict[str, Any] | None:
        if self._identity_ticket_sent and not captcha_code:
            _LOGGER.debug("Skipping send%sTicket; ticket already sent this session", channel)
            return None
        _response, parsed = await self._identity_request(
            "POST",
            f"https://account.xiaomi.com/identity/auth/send{channel}Ticket",
            identity_session=identity_session,
            params={"_dc": str(int(time.time() * 1000))},
            data={
                "_flag": str(flag),
                "retry": "0",
                "_json": "true",
                "icode": captcha_code,
            },
            headers=headers,
            include_ick=True,
        )
        if parsed.get("code") == 0:
            self._identity_ticket_sent = True
            _LOGGER.info("Xiaomi identity ticket requested via send%sTicket", channel)
            return parsed
        _LOGGER.warning(
            "send%sTicket did not succeed (code=%s). User can still open the identity URL.",
            channel,
            parsed.get("code"),
        )
        return parsed or None

    def has_cloud_tokens(self) -> bool:
        if self._session_data is None:
            return False
        if self._session_data.serviceToken:
            return True
        return bool(self._cookie_value("passToken", "https://account.xiaomi.com/"))

    async def continue_login_with_two_factor(self, code: str, exception: TwoFactorAuthRequiredException) -> bool:
        """Complete identity 2FA with the email/SMS ticket from Xiaomi."""
        headers = dict(exception.headers or self._session_data.headers)
        context = exception.context
        flag = exception.flag or IDENTITY_FLAG_EMAIL
        channel = identity_channel_name(flag)
        locale = exception.locale or self._identity_locale(exception.url)
        if self.has_cloud_tokens():
            _LOGGER.debug(
                "Skipping verify%s; cloud session already present (serviceToken/passToken).",
                channel,
            )
            return True
        ticket_sent = exception.ticket_sent or self._identity_ticket_sent
        if not ticket_sent:
            _LOGGER.error("Refusing verify%s; no identity ticket was sent in this session", channel)
            raise TwoFactorCompletionException()
        identity_session = exception.identity_session or self._cookie_value("identity_session")
        if identity_session:
            self._remember_identity_session(identity_session)

        headers.setdefault("Referer", f"https://account.xiaomi.com/identity/auth/verify{channel}")
        headers.setdefault("Origin", "https://account.xiaomi.com")

        r, parsed = await self._identity_request(
            "POST",
            f"https://account.xiaomi.com/identity/auth/verify{channel}",
            identity_session=identity_session,
            params={"_dc": str(int(time.time() * 1000))},
            data={
                "_flag": str(flag),
                "ticket": code,
                "trust": "false",
                "_json": "true",
            },
            headers=headers,
            allow_redirects=False,
            include_ick=False,
        )
        if r.status not in (200, 301, 302, 303):
            _LOGGER.error("verify%s failed: status=%s", channel, r.status)
            raise TwoFactorCompletionException()

        finish_loc = await self._extract_finish_location(r, parsed, context, headers, locale)
        if not finish_loc:
            _LOGGER.error(
                "Unable to determine finish location after verify%s: code=%s",
                channel,
                parsed.get("code") if parsed else None,
            )
            if parsed.get("code") == 2:
                # Xiaomi is asking for a different identity option, not a mistyped ticket.
                raise TwoFactorCompletionException()
            if parsed.get("code") in _INVALID_TICKET_CODES or parsed.get("code") not in (0, None):
                if self.has_cloud_tokens():
                    _LOGGER.debug(
                        "verify%s code=%s but cloud session already present; treating as success",
                        channel,
                        parsed.get("code"),
                    )
                    return True
                # Browser verification consumes the HA-side ticket (70014). Try finishing
                # without verifyEmail before treating the code as mistyped.
                if await self._complete_if_already_verified(exception):
                    return True
                raise InvalidTwoFactorCodeException()
            raise TwoFactorCompletionException()

        if not await self._complete_two_factor_session(finish_loc, headers):
            raise TwoFactorCompletionException()
        return True

    async def continue_login_after_external_two_factor(
        self, exception: TwoFactorAuthRequiredException
    ) -> bool:
        """Finish login after the user completed verification in a browser.

        Browser cookies are not shared with Home Assistant. Skip verifyEmail (the HA
        ticket is often already consumed) and finish via result/check, passToken, or a
        password login from the same public IP.
        """
        if await self._complete_if_already_verified(exception):
            return True
        raise TwoFactorCompletionException()

    async def _complete_if_already_verified(
        self, exception: TwoFactorAuthRequiredException
    ) -> bool:
        headers = dict(exception.headers or self._session_data.headers)
        headers.setdefault("Origin", "https://account.xiaomi.com")
        locale = exception.locale or self._identity_locale(exception.url)
        finish_loc = await self._extract_finish_location(
            None, {"code": 0}, exception.context, headers, locale
        )
        if finish_loc and await self._complete_two_factor_session(finish_loc, headers):
            return True
        if await self._refresh_session_from_pass_token():
            return True
        if await self._try_password_login_without_new_identity():
            return True
        return False

    async def _try_password_login_without_new_identity(self) -> bool:
        """Retry username/password login after same-IP browser verification."""
        if not self._username or not self._password:
            return False
        try:
            sign = await self._login_with_credentials_step_1()
            location = (
                sign
                if sign.startswith("http")
                else await self._login_with_credentials_step_2(sign, start_identity=False)
            )
            await self._login_with_credentials_step_3(location)
        except (
            TwoFactorAuthRequiredException,
            CaptchaRequiredException,
            InvalidCredentialsException,
            FailedLoginException,
        ):
            _LOGGER.debug("Password re-login after identity still requires extra verification.")
            return False
        except Exception:
            _LOGGER.debug("Password re-login after identity failed.", exc_info=True)
            return False
        return bool(self._session_data.serviceToken)

    async def _extract_finish_location(
        self,
        response: ClientResponse | None,
        parsed: dict[str, Any],
        context: str,
        headers: dict[str, str],
        locale: str | None = None,
    ) -> str | None:
        finish_loc = self._absolutize_account_url(parsed.get("location") if parsed else None)
        if not finish_loc and response is not None:
            finish_loc = self._absolutize_account_url(response.headers.get("Location"))
            if not finish_loc and not parsed:
                try:
                    text = await response.text()
                except Exception:
                    text = ""
                if text:
                    match = re.search(
                        r'https://account\.xiaomi\.com/identity/result/check\?[^"\']+',
                        text,
                    )
                    if match:
                        finish_loc = match.group(0)

        # result/check only helps once identity verification actually succeeded.
        if not finish_loc and parsed.get("code") in (0, None):
            r0, _ = await self._identity_request(
                "GET",
                "https://account.xiaomi.com/identity/result/check",
                params={
                    "sid": "xiaomiio",
                    "context": context,
                    "_locale": locale or self._locale or "en_US",
                },
                headers=headers,
                allow_redirects=False,
                include_ick=False,
            )
            if r0.status in (301, 302, 303) and r0.headers.get("Location"):
                location = r0.headers["Location"]
                finish_loc = str(r0.url) if "serviceLoginAuth2/end" in str(r0.url) else location
        return self._absolutize_account_url(finish_loc)

    async def _complete_two_factor_session(self, finish_loc: str, headers: dict[str, str]) -> bool:
        if await self._follow_identity_finish_location(finish_loc, headers):
            return True
        if await self._refresh_session_from_pass_token():
            return True
        return False

    async def _follow_identity_finish_location(self, finish_loc: str, headers: dict[str, str]) -> bool:
        if "identity/result/check" in finish_loc:
            r, _ = await self._identity_request(
                "GET",
                finish_loc,
                headers=headers,
                allow_redirects=False,
                include_ick=False,
            )
            end_url = self._absolutize_account_url(r.headers.get("Location"))
        else:
            end_url = finish_loc

        if not end_url:
            _LOGGER.error("Could not find Auth2/end URL in finish chain.")
            return False

        r = await self._session_data.get(end_url, headers=headers, allow_redirects=False)
        _LOGGER.debug("Auth2/end status=%s", r.status)
        text = await r.text()
        _LOGGER.debug("Auth2/end body length=%s", len(text))
        if r.status == 200 and "Xiaomi Account - Tips" in text:
            r = await self._session_data.get(end_url, headers=headers, allow_redirects=False)
            _LOGGER.debug("Auth2/end(second) status=%s", r.status)
            text = await r.text()

        ext_prag = r.headers.get("extension-pragma")
        if ext_prag:
            try:
                ep_json = json.loads(ext_prag)
                ssec = ep_json.get("ssecurity")
                psec = ep_json.get("psecurity")
                _LOGGER.debug(
                    "extension-pragma present. ssecurity=%s psecurity=%s",
                    bool(ssec),
                    bool(psec),
                )
                if ssec:
                    self._session_data.ssecurity = ssec
            except Exception as e:
                _LOGGER.debug("Failed to parse extension-pragma: %s", e)

        sts_url = r.headers.get("Location")
        if not sts_url and text:
            idx = text.find("https://sts.api.io.mi.com/sts")
            if idx != -1:
                end = text.find('"', idx)
                if end == -1:
                    end = idx + 300
                sts_url = text[idx:end]

        if sts_url:
            r = await self._session_data.get(sts_url, headers=headers, allow_redirects=True)
            _LOGGER.debug("STS status=%s", r.status)
            if r.status == 200:
                try:
                    sts_cookies = self._session_data.session.cookie_jar.filter_cookies(str(r.url))
                    service_token = sts_cookies.get("serviceToken")
                    if service_token:
                        self._session_data.serviceToken = service_token.value
                except BaseException:
                    pass
                await r.text()

        self._apply_identity_cookies_to_session()
        if self._session_data.ssecurity and self._session_data.serviceToken:
            self._ensure_session_expiration()
            return True
        _LOGGER.debug(
            "Identity finish chain incomplete (ssecurity=%s serviceToken=%s); will try serviceLogin.",
            bool(self._session_data.ssecurity),
            bool(self._session_data.serviceToken),
        )
        return False

    async def _refresh_session_from_pass_token(self) -> bool:
        """After identity cookies are set, serviceLogin yields ssecurity without re-submitting the password."""
        url = "https://account.xiaomi.com/pass/serviceLogin?sid=xiaomiio&_json=true"
        response = await self._session_data.get(url)
        data = await self._read_account_json(response)
        _LOGGER.debug("serviceLogin after identity: %s", {k: data.get(k) for k in ("code", "location", "userId")})
        if data.get("ssecurity"):
            self._session_data.ssecurity = data["ssecurity"]
        if data.get("userId"):
            self._session_data.userId = data["userId"]
        if data.get("cUserId"):
            self._session_data.cUserId = data["cUserId"]
        location = data.get("location")
        if location:
            try:
                await self._login_with_credentials_step_3(location)
            except InvalidCredentialsException:
                _LOGGER.debug("STS after identity serviceLogin failed.")
                return False
        self._apply_identity_cookies_to_session()
        if self._session_data.ssecurity and self._session_data.serviceToken:
            self._ensure_session_expiration()
            return True
        return False

    def _apply_identity_cookies_to_session(self) -> None:
        user_id_cookie = self._session_data.session.cookie_jar.filter_cookies(
            "https://account.xiaomi.com"
        ).get("userId") or self._session_data.session.cookie_jar.filter_cookies(
            "https://sts.api.io.mi.com"
        ).get("userId")
        if user_id_cookie:
            self._session_data.userId = user_id_cookie.value

        cuser_id_cookie = self._session_data.session.cookie_jar.filter_cookies(
            "https://account.xiaomi.com"
        ).get("cUserId") or self._session_data.session.cookie_jar.filter_cookies(
            "https://sts.api.io.mi.com"
        ).get("cUserId")
        if cuser_id_cookie:
            self._session_data.cUserId = cuser_id_cookie.value

        if not self._session_data.serviceToken:
            for url in ("https://sts.api.io.mi.com", "https://account.xiaomi.com"):
                token_cookie = self._session_data.session.cookie_jar.filter_cookies(url).get("serviceToken")
                if token_cookie:
                    self._session_data.serviceToken = token_cookie.value
                    break

    def _ensure_session_expiration(self) -> None:
        max_age = next(
            (
                int(cookie.get("max-age", 0))
                for cookie in self._session_data.session.cookie_jar
                if cookie.key == "userId" and cookie.get("max-age") is not None
            ),
            0,
        )
        if max_age == 0:
            max_age = next(
                (
                    int(cookie.get("expires", 0))
                    for cookie in self._session_data.session.cookie_jar
                    if cookie.key == "userId" and cookie.get("expires") is not None
                ),
                0,
            ) - int(datetime.datetime.now().timestamp())
        if max_age <= 0:
            max_age = 20 * 24 * 60 * 60
        self._session_data.expiration = datetime.datetime.now() + datetime.timedelta(seconds=max_age)

    def is_authenticated(self: Self) -> bool:
        return self._session_data is not None and self._session_data.is_authenticated()

    async def get_raw_map_data(self: Self, map_url: str | None) -> bytes | None:
        if map_url is not None:
            try:
                _LOGGER.debug("Downloading raw map from \"%s\"...", map_url)
                response = await self._session_data.session.get(map_url)
            except Exception:
                _LOGGER.debug("Downloading the map failed.")
                return None
            if response.status == 200:
                _LOGGER.debug("Downloaded raw map, status: (%d).", response.status)
                data = await response.content.read()
                _LOGGER.debug("Downloaded raw map (%d).", len(data))
                return data
            else:
                _LOGGER.debug("Downloading the map failed. Status: (%d).", response.status)
                _LOGGER.debug("Downloading the map failed. Text: (%s).", await response.text())

        return None

    async def _get_homes(self: Self, server: str) -> list[XiaomiCloudHome]:
        url = self.get_api_url(server) + "/v2/homeroom/gethome"
        params = {
            "data": '{"fg": true, "fetch_share": true, "fetch_share_dev": true, "limit": 300, "app_ver": 7}'
        }

        homes = []
        try:
            homes_response = await self.execute_api_call_encrypted(url, params)
        except Exception as e:
            _LOGGER.debug("Error when retrieving homes from server %s: %s", server, e)
            homes_response = None
        if homes_response is None:
            return homes
        if homes_list := path_extractor(homes_response, "result.homelist"):
            homes.extend([XiaomiCloudHome(int(home["id"]), home["uid"]) for home in homes_list])
        if homes_list := path_extractor(homes_response, "result.share_home_list"):
            homes.extend([XiaomiCloudHome(int(home["id"]), home["uid"]) for home in homes_list])
        return homes

    async def _get_devices_from_home(
        self: Self, server: str, home_id: int, owner_id: int
    ) -> list[XiaomiCloudDeviceInfo]:
        url = self.get_api_url(server) + "/v2/home/home_device_list"
        params = {
            "data": json.dumps(
                {
                    "home_id": home_id,
                    "home_owner": owner_id,
                    "limit": 200,
                    "get_split_device": True,
                    "support_smart_home": True,
                }
            )
        }
        try:
            if (response := await self.execute_api_call_encrypted(url, params)) is None:
                return []
        except FailedConnectionException | TimeoutError as e:
            _LOGGER.error("Failed to get devices from home: %s", e)
            return []

        if (raw_devices := response["result"]["device_info"]) is None:
            return []
        return [
            XiaomiCloudDeviceInfo(
                device_id=device["did"],
                name=device["name"],
                model=device["model"],
                token=device.get("token", ""),
                spec_type=_device_spec_type(device),
                local_ip=device.get("localip", None),
                mac=device.get("mac", None),
                server=server,
                user_id=owner_id,
                home_id=home_id,
            )
            for device in raw_devices
        ]

    async def get_devices(self: Self, server: Optional[str] = None) -> list[XiaomiCloudDeviceInfo]:
        countries_to_check = AVAILABLE_SERVERS if server is None else [server]
        device_coro_list = [self._get_devices_from_server(server) for server in countries_to_check]
        device_lists = await asyncio.gather(*device_coro_list)
        devices = [device for device_list in device_lists for device in device_list]
        _LOGGER.debug(
            "Xiaomi cloud discovery total_devices=%s spec_with_vacuum=%s model_with_vacuum=%s matched_vacuums=%s sample_spec_types=%s",
            len(devices),
            sum(1 for device in devices if "vacuum" in str(device.spec_type or "").lower()),
            sum(1 for device in devices if "vacuum" in str(device.model or "").lower()),
            sum(1 for device in devices if device.is_vacuum()),
            sample_spec_types(devices),
        )
        return devices

    async def _get_devices_from_server(self: Self, server: str) -> list[XiaomiCloudDeviceInfo]:
        homes = await self._get_homes(server)
        device_coro_list = [self._get_devices_from_home(server, home.home_id, home.owner) for home in homes]
        device_lists = await asyncio.gather(*device_coro_list)
        devices = [device for device_list in device_lists for device in device_list]
        _LOGGER.debug(
            "Xiaomi cloud discovery server=%s homes=%s devices=%s spec_with_vacuum=%s sample_spec_types=%s",
            server,
            len(homes),
            len(devices),
            sum(1 for device in devices if "vacuum" in str(device.spec_type or "").lower()),
            sample_spec_types(devices),
        )
        return devices

    async def get_device_details(self: Self, device_id: str, server: Optional[str] = None) -> XiaomiCloudDeviceInfo | None:
        devices = await self.get_devices(server)
        matching_device = filter(lambda device: device.device_id == device_id, devices)
        return next(matching_device, None)

    async def get_other_info(self: Self, device_id: str, method: str, parameters: dict) -> Any:
        url = self.get_api_url() + "/v2/home/rpc/" + device_id
        params = {
            "data": json.dumps({"method": method, "params": parameters}, separators=(",", ":"))
        }
        return await self.execute_api_call_encrypted(url, params)

    async def execute_api_call_encrypted(self: Self, url: str, params: dict[str, str]) -> Any:
        headers = {
            "Accept-Encoding": "identity",
            "x-xiaomi-protocal-flag-cli": "PROTOCAL-HTTP2",
            "MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4",
        }
        cookies = {
            k: str(v)
            for k, v in {
                "userId": self._session_data.userId,
                "cUserId": self._session_data.cUserId,
                "yetAnotherServiceToken": self._session_data.serviceToken,
                "serviceToken": self._session_data.serviceToken,
                "locale": self._locale,
                "timezone": self._timezone,
                "is_daylight": time.daylight,
                "dst_offset": time.localtime().tm_isdst * 60 * 60 * 1000,
                "channel": "MI_APP_STORE",
            }.items()
            if v is not None
        }
        millis = round(time.time() * 1000)
        nonce = generate_nonce(millis)
        signed_nonce = self._signed_nonce(nonce)
        fields = generate_enc_params(url, "POST", signed_nonce, nonce, params, self._session_data.ssecurity)

        try:
            _LOGGER.debug("Request URL: %s", url)
            response = await self._session_data.post(url, headers=headers, cookies=cookies, params=fields)
            response_text = await response.text()
            _LOGGER.debug("API response: %s", response_text)
        except Exception as e:
            raise FailedConnectionException(e)
        if response.status == 200:
            decoded = decrypt_rc4(self._signed_nonce(fields["_nonce"]), response_text)
            return json.loads(decoded)
        if response.status in [401, 403]:
            raise FailedLoginException()
        else:
            return None

    def get_api_url(self: Self, server: str | None = None) -> str:
        if server is None:
            server = self.server
        return "https://" + ("" if server == SERVER_CN else (server + ".")) + "api.io.mi.com/app"

    def _signed_nonce(self: Self, nonce: str) -> str:
        hash_object = hashlib.sha256(base64.b64decode(self._session_data.ssecurity) + base64.b64decode(nonce))
        return base64.b64encode(hash_object.digest()).decode()

    def to_config(self: Self) -> XiaomiCloudConnectorConfig:
        return XiaomiCloudConnectorConfig(
            self._username,
            self._password,
            self.server,
            self._session_data.userId,
            self._session_data.cUserId,
            self._session_data.serviceToken,
            self._session_data.expiration,
            self._session_data.ssecurity,
            self.device_id
        )

    @staticmethod
    async def from_config(config: XiaomiCloudConnectorConfig, session_creator: Callable[[], ClientSession]):
        connector = XiaomiCloudConnector(session_creator,
                                         server=config.server)
        connector._username = config.username
        connector._password = config.password
        connector.device_id = config.device_id

        await connector.create_session()

        connector._session_data.userId = config.user_id
        connector._session_data.cUserId = config.c_user_id
        connector._session_data.serviceToken = config.service_token
        connector._session_data.ssecurity = config.ssecurity
        connector._session_data.expiration = config.expiration

        connector._session_data.apply_from_parameters()

        return connector
