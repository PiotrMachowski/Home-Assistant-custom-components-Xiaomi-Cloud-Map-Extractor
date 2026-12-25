"""Exercise cloud discovery without a Xiaomi account or network access."""

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from custom_components.xiaomi_cloud_map_extractor.connector.xiaomi_cloud import connector as cloud


class CloudSessionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.connector = object.__new__(cloud.XiaomiCloudConnector)
        self.connector._locale = "en_GB"
        self.connector._timezone = "GMT+00:00"
        self.connector._signed_nonce = Mock(return_value="unused")
        self.response = SimpleNamespace(status=426, text=AsyncMock())
        self.response.text.return_value = '{"code":0,"message":"SERVICETOKEN_EXPIRED"}'
        self.connector._session_data = SimpleNamespace(
            post=AsyncMock(return_value=self.response),
            userId=None, cUserId=None, serviceToken=None, ssecurity=None,
        )
        fields = patch.object(cloud, "generate_enc_params", return_value={})
        fields.start()
        self.addCleanup(fields.stop)

    async def test_plain_expiration_reaches_configured_device_lookup(self):
        with self.assertRaises(cloud.FailedLoginException) as caught:
            await self.connector.get_device_details("42", "cn")
        self.assertIsInstance(caught.exception, cloud.ServiceTokenExpired)
        self.connector._session_data.post.assert_awaited_once()

    async def test_unrelated_426_does_not_request_login(self):
        for body in ("<html>Upgrade Required</html>", "[]", '{"message":"upgrade"}'):
            with self.subTest(body=body):
                self.response.text.return_value = body
                self.assertEqual(await self.connector.get_devices("cn"), [])

    async def test_other_auth_rejections_are_not_swallowed(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.response.status = status
                with self.assertRaises(cloud.FailedLoginException):
                    await self.connector.get_devices("cn")

    async def test_scan_preserves_results_from_other_regions(self):
        target = object()
        self.connector._get_devices_from_server = AsyncMock(
            side_effect=[cloud.ServiceTokenExpired(), [target]]
        )
        with patch.object(cloud, "AVAILABLE_SERVERS", ["cn", "de"]):
            self.assertEqual(await self.connector.get_devices(), [target])

    async def test_scan_reports_expiration_when_all_regions_reject_session(self):
        with patch.object(cloud, "AVAILABLE_SERVERS", ["cn", "de"]):
            with self.assertRaises(cloud.ServiceTokenExpired):
                await self.connector.get_devices()
