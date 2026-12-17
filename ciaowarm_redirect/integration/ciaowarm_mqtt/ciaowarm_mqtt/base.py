import asyncio

import aiohttp

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN,
    LOGGER,
    REQUEST_URL_PREFIX,
    XiaowoExtBoiler,
    XiaowoThermostat,
)
from .i18n import localize

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)

# option_key -> device model field and type converter for optimistic updates
OPTIMISTIC_FIELDS = {
    XiaowoThermostat: {
        14: ("trg_temp_leave", int),
        15: ("trg_temp_home", int),
        16: ("trg_temp_sleep", int),
        17: ("work_mode", int),
    },
    XiaowoExtBoiler: {
        157: ("ext_auto_ctrl", int),
        160: ("ch_enable", int),
        161: ("dhw_enable", int),
        162: ("ch_setpoint", int),
        163: ("dhw_setpoint", int),
    },
}


class XiaowoEntity(CoordinatorEntity):
    """Base entity: state is pushed by the coordinator and survives brief poll failures."""

    _attr_should_poll = False

    def __init__(self, hass, coordinator, device, device_id) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._hass = hass
        self._device = device
        self._device_id = device_id
        self._attr_unique_id = f"xiaowo.{device_id}"

    @property
    def available(self) -> bool:
        """Return availability based on failure threshold and device online state."""
        return (
            self.coordinator.last_update_success or not self.coordinator.degraded
        ) and self._device.online

    @property
    def device_info(self) -> DeviceInfo:
        """Return a device description for the gateway device."""
        return DeviceInfo(
            identifiers={(DOMAIN, "g" + str(self._device.gateway_id))},
        )

    async def _send_command(self, option_key, option_value, device=None) -> None:
        """Send a command, optionally targeting another shared device."""
        device = device or self._device
        # Prefer local MQTT when the gateway is connected and the command is mapped.
        local_proxy = getattr(self.coordinator, "local_proxy", None)
        if local_proxy is not None:
            try:
                if await local_proxy.async_send_command(
                    device, option_key, option_value
                ):
                    self._apply_optimistic_update(
                        device, option_key, option_value
                    )
                    return
            except Exception as err:
                LOGGER.warning(
                    "Local command failed, trying cloud API: %s", err
                )

        if getattr(self.coordinator, "offline_mode", False):
            raise HomeAssistantError(
                localize(self._hass, "error.local_offline_no_fallback")
            )

        device_info_url = REQUEST_URL_PREFIX + "/ciaowarm/hass/v1/device/info"
        data = {
            "phone": device.phone,
            "gateway_id": device.gateway_id,
            "thermostat_id": device.thermostat_id,
            "boiler_id": device.boiler_id,
            "option_key": option_key,
            "option_value": option_value,
        }
        session = async_get_clientsession(self._hass)
        try:
            async with session.put(
                device_info_url,
                data=data,
                headers={"token": device.token},
                timeout=REQUEST_TIMEOUT,
            ) as response:
                json_data = await response.json()
        except (asyncio.TimeoutError, aiohttp.ClientError) as err:
            LOGGER.error("Failed to access API: %s", device_info_url)
            raise HomeAssistantError(
                localize(self._hass, "error.command_network")
            ) from err
        if json_data is None or json_data.get("message_code") != 0:
            message_info = json_data.get("message_info") if json_data else None
            LOGGER.error("Command failed: %s", message_info)
            raise HomeAssistantError(
                localize(
                    self._hass,
                    "error.command_failed",
                    message=message_info,
                )
            )
        self._apply_optimistic_update(device, option_key, option_value)

    def _apply_optimistic_update(self, device, option_key, option_value) -> None:
        """Apply an accepted command immediately to avoid waiting for gateway echo."""
        for device_cls, fields in OPTIMISTIC_FIELDS.items():
            if not isinstance(device, device_cls):
                continue
            item = fields.get(option_key)
            if item is None:
                return
            field, cast = item
            try:
                value = cast(option_value)
            except (TypeError, ValueError):
                value = option_value
            setattr(device, field, value)
            break
        else:
            return
        coordinator = self.coordinator
        if (
            hasattr(coordinator, "async_set_updated_data")
            and hasattr(coordinator, "device_list")
        ):
            coordinator.async_set_updated_data(coordinator.device_list)
        else:
            self.async_write_ha_state()
