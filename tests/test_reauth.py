"""A DHCP lease must never select the entry to update."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_TOKEN

from custom_components.xiaomi_cloud_map_extractor import config_flow as flow


@pytest.mark.parametrize("same_device", [True, False])
@pytest.mark.asyncio
async def test_reauth_after_dhcp_change(same_device):
    handler = flow.XiaomiCloudMapExtractorFlowHandler()
    handler.hass = Mock()
    handler.context = {"source": SOURCE_REAUTH}
    entry = SimpleNamespace(data={CONF_HOST: "192.168.0.9", CONF_MAC: "AA-BB-CC-DD-EE-FF"})
    handler._cloud_vacuum = SimpleNamespace(
        mac="aa:bb:cc:dd:ee:ff" if same_device else "aa:bb:cc:dd:ee:11",
        name="Vacuum", model="roidmi.vacuum.v60", device_id="42", server="cn",
    )
    handler._connector = Mock()
    handler._get_reauth_entry = Mock(return_value=entry)
    handler.async_set_unique_id = AsyncMock()
    handler.async_update_reload_and_abort = Mock()
    handler.async_abort = Mock()
    with patch.object(flow, "save_connector_config", new_callable=AsyncMock) as save:
        await handler.async_step_confirm_data({
            CONF_HOST: "192.168.0.12", CONF_TOKEN: "a" * 32,
            flow.CONF_USED_MAP_API: flow.VacuumApi.ROIDMI.value,
        })
        if same_device:
            save.assert_awaited_once()
            call = handler.async_update_reload_and_abort.call_args
            assert call.args[0] is entry
            assert call.kwargs["data"][CONF_HOST] == "192.168.0.12"
            assert call.kwargs["data"][CONF_MAC] == "aa:bb:cc:dd:ee:ff"
        else:
            save.assert_not_awaited()
            handler.async_update_reload_and_abort.assert_not_called()
            handler.async_abort.assert_called_once_with(reason="wrong_device")
