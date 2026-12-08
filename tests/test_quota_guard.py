"""Own factory sessions are offered without inspecting connector internals."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from weakref import WeakSet

from aiohttp import ClientSession
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.xiaomi_cloud_map_extractor import async_setup_entry
from custom_components.xiaomi_cloud_map_extractor.types import (
    XiaomiCloudMapExtractorRuntimeData,
)


async def test_runtime_tracks_closed_and_replaced_sessions():
    owned = WeakSet()
    runtime = XiaomiCloudMapExtractorRuntimeData(None, owned)
    other = XiaomiCloudMapExtractorRuntimeData(None)
    assert runtime.quota_guard_sessions == ()
    async with ClientSession() as first, ClientSession() as replacement:
        owned.add(first)
        assert runtime.quota_guard_sessions == (first,)
        assert other.quota_guard_sessions == ()
        await first.close()
        assert runtime.quota_guard_sessions == ()
        owned.add(replacement)
        assert runtime.quota_guard_sessions == (replacement,)


async def test_setup_factory_offers_future_sessions_from_the_same_entry(hass):
    entry = MockConfigEntry(domain="xiaomi_cloud_map_extractor", data={})
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(async_config_entry_first_refresh=AsyncMock())
    with (
        patch(
            "custom_components.xiaomi_cloud_map_extractor.to_configuration",
            return_value=SimpleNamespace(mac="example"),
        ),
        patch(
            "custom_components.xiaomi_cloud_map_extractor.restore_connector_config",
            new=AsyncMock(return_value={}),
        ),
        patch(
            "custom_components.xiaomi_cloud_map_extractor.XiaomiCloudMapExtractorConnector"
        ) as connector,
        patch(
            "custom_components.xiaomi_cloud_map_extractor.XiaomiCloudMapExtractorDataUpdateCoordinator",
            return_value=coordinator,
        ),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", new=AsyncMock()
        ),
    ):
        assert await async_setup_entry(hass, entry)
        factory = connector.call_args.args[0]
        assert entry.runtime_data.quota_guard_sessions == ()
        first = factory()
        assert entry.runtime_data.quota_guard_sessions == (first,)
        replacement = factory()
        assert first is not replacement
        assert set(entry.runtime_data.quota_guard_sessions) == {first, replacement}
        # HA owns cleanup of sessions made by async_create_clientsession. The
        # hass fixture closes them; the separate runtime test covers filtering
        # closed/replaced sessions without closing HA-managed sessions manually.
