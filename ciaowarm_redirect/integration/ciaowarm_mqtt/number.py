"""Number platform for thermostat target temperatures."""
from __future__ import annotations

from homeassistant.components.number import NumberEntity
from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry

from .base import XiaowoEntity
from .const import (
    DOMAIN,
    XiaowoThermostat,
)
from .i18n import localize

# object_id, translation key, icon, unit, min, max, option_key
OPTIONS = {
    "trg_temp_leave": [
        "Thermostat_trg_temp_leave",
        "entity.number.trg_temp_leave",
        "mdi:thermometer-low",
        "°C",
        5,
        35,
        14,
    ],
    "trg_temp_home": [
        "Thermostat_trg_temp_home",
        "entity.number.trg_temp_home",
        "mdi:home-thermometer-outline",
        "°C",
        5,
        35,
        15,
    ],
    "trg_temp_sleep": [
        "Thermostat_trg_temp_sleep",
        "entity.number.trg_temp_sleep",
        "mdi:weather-night",
        "°C",
        5,
        35,
        16,
    ],
}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities):
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]
    device_list = data["devices"]
    entities: list[XiaowoNumber] = []
    for device in device_list:
        if isinstance(device, XiaowoThermostat):
            device_id = "t" + str(device.thermostat_id)
            entities.append(
                XiaowoNumber(hass, coordinator, device, "trg_temp_leave", device_id)
            )
            entities.append(
                XiaowoNumber(hass, coordinator, device, "trg_temp_home", device_id)
            )
            entities.append(
                XiaowoNumber(hass, coordinator, device, "trg_temp_sleep", device_id)
            )

    async_add_entities(entities)


class XiaowoNumber(XiaowoEntity, NumberEntity):
    """Target temperature number entity."""

    def __init__(self, hass, coordinator, device, option, device_id):
        """Initialize the number entity."""
        super().__init__(hass, coordinator, device, device_id)
        self._object_id = OPTIONS[option][0]
        self._name = localize(hass, OPTIONS[option][1])
        self._icon = OPTIONS[option][2]
        self._attr_native_unit_of_measurement = OPTIONS[option][3]
        self._attr_native_min_value = OPTIONS[option][4]
        self._attr_native_max_value = OPTIONS[option][5]
        self._type = option
        self._attr_unique_id = f"{super().unique_id}{OPTIONS[option][0]}"
        self.option_key = OPTIONS[option][6]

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
    def native_value(self) -> float | None:
        """Return the value reported by the number."""
        if self._type == "trg_temp_leave":
            return self._device.trg_temp_leave
        if self._type == "trg_temp_home":
            return self._device.trg_temp_home
        if self._type == "trg_temp_sleep":
            return self._device.trg_temp_sleep
        return None

    async def async_set_native_value(self, value: float):
        """Set the value."""
        await self._send_command(self.option_key, int(value))
