from abc import ABC
from dataclasses import dataclass


class XiaomiCloudMapExtractorException(Exception, ABC):
    pass


@dataclass
class FailedConnectionException(XiaomiCloudMapExtractorException):
    base_exception: Exception


class DeviceNotFoundException(XiaomiCloudMapExtractorException):
    pass


class InvalidCredentialsException(XiaomiCloudMapExtractorException):
    pass


class FailedLoginException(XiaomiCloudMapExtractorException):
    pass


class InvalidDeviceTokenException(XiaomiCloudMapExtractorException):
    pass


class FailedMapDownloadException(XiaomiCloudMapExtractorException):
    pass


class FailedMapParseException(XiaomiCloudMapExtractorException):
    pass


@dataclass
class TwoFactorAuthRequiredException(XiaomiCloudMapExtractorException):
    url: str
    headers: dict[str, str]
    context: str
    flag: int = 8
    masked_destination: str | None = None
    locale: str = "en_US"
    identity_session: str | None = None
    ticket_sent: bool = False


class InvalidTwoFactorCodeException(XiaomiCloudMapExtractorException):
    pass


class TwoFactorCompletionException(XiaomiCloudMapExtractorException):
    pass


@dataclass
class CaptchaRequiredException(XiaomiCloudMapExtractorException):
    url: str
    image_data: bytes
