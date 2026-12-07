"""Integration tests for async_setup_entry / async_unload_entry.

Tests the full entry lifecycle through the real HA runtime:
  - Gizwits setup: LAN connect → cloud login → cloud seed → platforms loaded
  - Gizwits setup: LAN connect fails → ConfigEntryNotReady
  - Gizwits setup: cloud login fails → entry still loads (control disabled)
  - Gizwits unload: platforms removed, client disconnected, cloud closed
  - ICV6 setup: hub device registered before child devices
  - Entry state transitions verified via config_entry.state
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = pytest.mark.integration

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.maxspect.api import MaxspectConnectionError
from custom_components.maxspect.cloud import GizwitsCloudError
from custom_components.maxspect.const import CONF_DEVICE_PROTOCOL, DEVICE_PROTOCOL_ICV6, DOMAIN, MODE_ON

from .conftest import GYRE_CONFIG_DATA, setup_integration


# ---------------------------------------------------------------------------
# Gizwits setup happy path
# ---------------------------------------------------------------------------

class TestGizwitsSetup:

    async def test_setup_entry_success(
        self,
        hass: HomeAssistant,
        mock_maxspect_client: MagicMock,
        mock_gizwits_cloud: AsyncMock,
        gyre_config_entry: MockConfigEntry,
    ) -> None:
        """Healthy LAN setup loads platforms without contacting the cloud."""
        await setup_integration(hass, gyre_config_entry)

        assert gyre_config_entry.state is ConfigEntryState.LOADED

        # Verify client was connected
        mock_maxspect_client.async_connect.assert_awaited_once()

        mock_maxspect_client.async_request_status.assert_awaited_once()
        mock_gizwits_cloud.async_login.assert_not_awaited()
        mock_gizwits_cloud.async_get_device_status.assert_not_awaited()

        # Verify coordinator is stored as runtime_data
        coordinator = gyre_config_entry.runtime_data
        assert coordinator is not None
        assert coordinator.data is not None
        assert coordinator.data.is_on is True

    async def test_setup_lan_failure_uses_cloud_fallback(
        self,
        hass: HomeAssistant,
        mock_maxspect_client: MagicMock,
        mock_gizwits_cloud: AsyncMock,
        gyre_config_entry: MockConfigEntry,
    ) -> None:
        """LAN connection failure loads the entry when cloud status is available."""
        mock_maxspect_client.async_connect.side_effect = MaxspectConnectionError(
            "Connection refused"
        )

        gyre_config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(gyre_config_entry.entry_id)
        await hass.async_block_till_done()

        assert gyre_config_entry.state is ConfigEntryState.LOADED
        mock_gizwits_cloud.async_get_device_status.assert_awaited_once()

    async def test_setup_both_channels_failed_retries(
        self, hass, mock_maxspect_client, mock_gizwits_cloud, gyre_config_entry,
    ) -> None:
        mock_maxspect_client.async_connect.side_effect = MaxspectConnectionError("LAN offline")
        mock_gizwits_cloud.async_get_device_status.side_effect = GizwitsCloudError("Cloud offline")
        gyre_config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(gyre_config_entry.entry_id)
        await hass.async_block_till_done()
        assert gyre_config_entry.state is ConfigEntryState.SETUP_RETRY

    async def test_setup_cloud_login_failure_still_loads(
        self,
        hass: HomeAssistant,
        mock_maxspect_client: MagicMock,
        mock_gizwits_cloud: AsyncMock,
        gyre_config_entry: MockConfigEntry,
    ) -> None:
        """Cloud login failure logs warning but entry still loads (control disabled)."""
        mock_gizwits_cloud.async_login.side_effect = GizwitsCloudError(
            "Network error"
        )

        await setup_integration(hass, gyre_config_entry)

        # Entry still loaded — LAN monitoring works, just no cloud control
        assert gyre_config_entry.state is ConfigEntryState.LOADED

    async def test_setup_cloud_seed_failure_still_loads(
        self,
        hass: HomeAssistant,
        mock_maxspect_client: MagicMock,
        mock_gizwits_cloud: AsyncMock,
        gyre_config_entry: MockConfigEntry,
    ) -> None:
        """Cloud seed failure is non-fatal; entry loads and LAN data will arrive."""
        mock_gizwits_cloud.async_get_device_status.side_effect = GizwitsCloudError(
            "Timeout"
        )

        await setup_integration(hass, gyre_config_entry)

        assert gyre_config_entry.state is ConfigEntryState.LOADED


# ---------------------------------------------------------------------------
# Unload
# ---------------------------------------------------------------------------

class TestUnload:

    async def test_unload_entry(
        self,
        hass: HomeAssistant,
        mock_maxspect_client: MagicMock,
        mock_gizwits_cloud: AsyncMock,
        gyre_config_entry: MockConfigEntry,
    ) -> None:
        """Unloading disconnects LAN and closes cloud session."""
        await setup_integration(hass, gyre_config_entry)
        assert gyre_config_entry.state is ConfigEntryState.LOADED

        await hass.config_entries.async_unload(gyre_config_entry.entry_id)
        await hass.async_block_till_done()

        assert gyre_config_entry.state is ConfigEntryState.NOT_LOADED
        # Verify cleanup was performed
        mock_maxspect_client.async_disconnect.assert_awaited()
        mock_gizwits_cloud.async_close.assert_awaited()

    async def test_unload_then_reload(
        self,
        hass: HomeAssistant,
        mock_maxspect_client: MagicMock,
        mock_gizwits_cloud: AsyncMock,
        gyre_config_entry: MockConfigEntry,
    ) -> None:
        """Unload then reload should work cleanly."""
        await setup_integration(hass, gyre_config_entry)

        await hass.config_entries.async_unload(gyre_config_entry.entry_id)
        await hass.async_block_till_done()
        assert gyre_config_entry.state is ConfigEntryState.NOT_LOADED

        await hass.config_entries.async_setup(gyre_config_entry.entry_id)
        await hass.async_block_till_done()
        assert gyre_config_entry.state is ConfigEntryState.LOADED

    async def test_configure_host_reloads_once_and_preserves_entities(
        self, hass: HomeAssistant, mock_maxspect_client: MagicMock,
        mock_gizwits_cloud: AsyncMock, gyre_config_entry: MockConfigEntry,
    ) -> None:
        await setup_integration(hass, gyre_config_entry)
        registry = er.async_get(hass)
        before = {
            entry.entity_id: (entry.id, entry.unique_id, entry.device_id)
            for entry in er.async_entries_for_config_entry(registry, gyre_config_entry.entry_id)
        }
        flow = await hass.config_entries.options.async_init(gyre_config_entry.entry_id)
        with patch(
            "custom_components.maxspect.coordinator.MaxspectClient",
            return_value=mock_maxspect_client,
        ) as client_cls, patch.object(
            hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload,
        ) as reload_entry:
            result = await hass.config_entries.options.async_configure(
                flow["flow_id"], {"host": "192.168.1.182", "model_a": 1},
            )
            await hass.async_block_till_done()

        assert result["type"] == "create_entry"
        reload_entry.assert_awaited_once_with(gyre_config_entry.entry_id)
        client_cls.assert_called_once_with(host="192.168.1.182", port=12416, polling=True)
        assert gyre_config_entry.state is ConfigEntryState.LOADED
        assert before == {
            entry.entity_id: (entry.id, entry.unique_id, entry.device_id)
            for entry in er.async_entries_for_config_entry(registry, gyre_config_entry.entry_id)
        }


# ---------------------------------------------------------------------------
# Entity registration verification
# ---------------------------------------------------------------------------

class TestEntityRegistration:

    async def test_gyre_entities_registered(
        self,
        hass: HomeAssistant,
        mock_maxspect_client: MagicMock,
        mock_gizwits_cloud: AsyncMock,
        gyre_config_entry: MockConfigEntry,
    ) -> None:
        """Gyre setup creates the expected switch and sensor entities."""
        await setup_integration(hass, gyre_config_entry)

        entity_registry = er.async_get(hass)
        # Look up entities by unique_id prefix
        entries = [
            e for e in entity_registry.entities.values()
            if e.config_entry_id == gyre_config_entry.entry_id
        ]
        unique_ids = {e.unique_id for e in entries}

        # Switch
        assert "192.168.1.100:12416_power" in unique_ids

        # Gyre sensors
        assert "192.168.1.100:12416_mode" in unique_ids
        assert "192.168.1.100:12416_ch1_rpm" in unique_ids
        assert "192.168.1.100:12416_ch2_rpm" in unique_ids
        assert "192.168.1.100:12416_ch1_voltage" in unique_ids
        assert "192.168.1.100:12416_ch2_voltage" in unique_ids
        assert "192.168.1.100:12416_ch1_power" in unique_ids
        assert "192.168.1.100:12416_ch2_power" in unique_ids
        assert "192.168.1.100:12416_timestamp" in unique_ids
        assert "192.168.1.100:12416_feed_duration" in unique_ids
        assert "192.168.1.100:12416_model_a" in unique_ids
        assert "192.168.1.100:12416_model_b" in unique_ids
        assert "192.168.1.100:12416_wash_reminder" in unique_ids


# ---------------------------------------------------------------------------
# ICV6 setup
# ---------------------------------------------------------------------------

class TestICV6Setup:

    async def test_icv6_hub_device_registered(
        self,
        hass: HomeAssistant,
    ) -> None:
        """ICV6 setup registers the hub device before child devices are created."""
        icv6_config_entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                "host": "192.168.50.247",
                "port": 4196,
                CONF_DEVICE_PROTOCOL: DEVICE_PROTOCOL_ICV6,
            },
            unique_id="icv6_192.168.50.247",
            title="ICV6 192.168.50.247",
            version=1,
        )

        # Mock the ICV6Client
        with patch(
            "custom_components.maxspect.icv6_coordinator.ICV6Client",
        ) as mock_icv6_cls:
            mock_client = AsyncMock()
            mock_client.async_validate_connection = AsyncMock()
            mock_client.async_discover_devices = AsyncMock(return_value=[])
            mock_icv6_cls.return_value = mock_client

            await setup_integration(hass, icv6_config_entry)

            assert icv6_config_entry.state is ConfigEntryState.LOADED

            # Verify the hub device was registered
            device_registry = dr.async_get(hass)
            hub_device = next(
                (device for device in dr.async_entries_for_config_entry(
                    device_registry, icv6_config_entry.entry_id
                )
                 if (DOMAIN, "icv6_192.168.50.247") in device.identifiers),
                None,
            )

            assert hub_device is not None
            assert hub_device.name == "ICV6 Hub (192.168.50.247)"
            assert hub_device.manufacturer == "Maxspect"
            assert hub_device.model == "ICV6 Controller"
            if hasattr(hub_device, "config_entry_id"):
                assert hub_device.config_entry_id == icv6_config_entry.entry_id
            else:
                assert hub_device.config_entries == {icv6_config_entry.entry_id}
