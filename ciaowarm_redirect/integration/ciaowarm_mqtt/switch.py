"""Switch platform for ciaowarm binary controls."""
from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .base import XiaowoEntity
from .const import (
    DOMAIN,
    XiaowoExtBoiler,
)
from .i18n import localize

# object_id, translation key, icon, option_key
OPTIONS = {
    "ext_auto_ctrl": [
        "Ext_boiler_auto_ctrl",
        "entity.switch.ext_auto_ctrl",
        "mdi:thermostat-auto",
        157,
    ],
    "ch_enable": [
        "Ext_boiler_ch_enable",
        "entity.switch.ch_enable",
        "mdi:heat-wave",
        160,
    ],
    "dhw_enable": [
        "Ext_boiler_dhw_enable",
        "entity.switch.dhw_enable",
        "mdi:shower",
        161,
    ],
}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities):
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]
    device_list = data["devices"]
    entities: list[XiaowoSwitch] = []
    for device in device_list:
        if isinstance(device, XiaowoExtBoiler):
            device_id = "e" + str(device.gateway_id)
            entities.append(
                XiaowoSwitch(hass, coordinator, device, "ext_auto_ctrl", device_id)
            )
            entities.append(
                XiaowoSwitch(hass, coordinator, device, "ch_enable", device_id)
            )
            entities.append(
                XiaowoSwitch(hass, coordinator, device, "dhw_enable", device_id)
            )

    async_add_entities(entities)


class XiaowoSwitch(XiaowoEntity, SwitchEntity):
    """Binary control switch for third-party boiler flags."""

    def __init__(self, hass, coordinator, device, option, device_id):
        """Initialize the switch."""
        super().__init__(hass, coordinator, device, device_id)
        self._name = localize(hass, OPTIONS[option][1])
        self._icon = OPTIONS[option][2]
        self._type = option
        self._attr_unique_id = f"{super().unique_id}{OPTIONS[option][0]}"
        self.option_key = OPTIONS[option][3]

    @property
    def name(self):
        """Return the entity name."""
        return self._name

    @property
    def unique_id(self) -> str | None:
        """Return a unique ID."""
        return self._attr_unique_id

    @property
    def icon(self):
        """Return the entity icon."""
        return self._icon

    @property
    def is_on(self) -> bool | None:
        """Return the switch state."""
        return getattr(self._device, self._type) == 1

    async def async_turn_on(self, **kwargs):
        """Turn on."""
        await self._async_set_value(True)

    async def async_turn_off(self, **kwargs):
        """Turn off."""
        await self._async_set_value(False)

    async def _async_set_value(self, value: bool):
        """Send the command; state is refreshed by the optimistic update and echo."""
        await self._send_command(self.option_key, 1 if value else 0)
