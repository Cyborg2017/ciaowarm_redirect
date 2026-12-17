"""Water heater platform for third-party boiler water controls."""
from __future__ import annotations

from homeassistant.components.water_heater import (
    WaterHeaterEntity,
    WaterHeaterEntityFeature,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import HomeAssistantError

from .base import XiaowoEntity
from .const import (
    DOMAIN,
    XiaowoExtBoiler,
)
from .i18n import localize

# operation values are localized at entity initialization
EXT_OPERATION_OFF = "off"
EXT_OPERATION_ON = "on"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities):
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]
    device_list = data["devices"]
    entities: list[
        XiaowoExtWaterHeater | XiaowoExtHeatingWaterHeater
    ] = []
    for device in device_list:
        if isinstance(device, XiaowoExtBoiler):
            device_id = "e" + str(device.gateway_id)
            entities.append(
                XiaowoExtWaterHeater(hass, coordinator, device, device_id)
            )
            entities.append(
                XiaowoExtHeatingWaterHeater(hass, coordinator, device, device_id)
            )

    async_add_entities(entities)


class XiaowoExtWaterHeater(XiaowoEntity, WaterHeaterEntity):
    """Domestic hot water entity for third-party boiler."""

    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = 30
    _attr_max_temp = 60
    _attr_supported_features = (
        WaterHeaterEntityFeature.TARGET_TEMPERATURE
        | WaterHeaterEntityFeature.OPERATION_MODE
    )

    def __init__(self, hass, coordinator, device: XiaowoExtBoiler, device_id):
        """Initialize the water heater entity."""
        super().__init__(hass, coordinator, device, device_id)
        self._op_off = localize(hass, "state.off")
        self._op_on = localize(hass, "state.on")
        self._attr_operation_list = [self._op_off, self._op_on]
        self._attr_unique_id = f"{super().unique_id}Ext_boiler_water_heater"
        self._name = localize(hass, "entity.water_heater.life")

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
        return "mdi:water-boiler"

    @property
    def current_operation(self) -> str | None:
        """Return the domestic hot water enable state."""
        return self._op_on if self._device.dhw_enable == 1 else self._op_off

    @property
    def native_current_temperature(self) -> float | None:
        """Return the domestic hot water temperature."""
        return self._device.dhw_water_temp

    @property
    def native_target_temperature(self) -> float | None:
        """Return the domestic hot water target temperature."""
        return self._device.dhw_setpoint

    async def async_set_temperature(self, **kwargs):
        """Set the domestic hot water target temperature (option_key 163)."""
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return
        await self._send_command(163, int(temperature))

    async def async_set_operation_mode(self, operation_mode: str):
        """Toggle domestic hot water enable (option_key 161)."""
        if operation_mode == self._op_off:
            await self._send_command(161, 0)
        elif operation_mode == self._op_on:
            await self._send_command(161, 1)


class XiaowoExtHeatingWaterHeater(XiaowoEntity, WaterHeaterEntity):
    """Heating water entity for third-party boiler."""

    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = 30
    _attr_max_temp = 80
    _attr_supported_features = (
        WaterHeaterEntityFeature.TARGET_TEMPERATURE
        | WaterHeaterEntityFeature.OPERATION_MODE
    )

    def __init__(self, hass, coordinator, device: XiaowoExtBoiler, device_id):
        """Initialize the heating water entity."""
        super().__init__(hass, coordinator, device, device_id)
        self._op_off = localize(hass, "state.off")
        self._op_on = localize(hass, "state.on")
        self._attr_operation_list = [self._op_off, self._op_on]
        self._attr_unique_id = f"{super().unique_id}Ext_boiler_ch_water_heater"
        self._name = localize(hass, "entity.water_heater.heating")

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
        return "mdi:radiator"

    @property
    def current_operation(self) -> str | None:
        """Return the heating enable state."""
        return self._op_on if self._device.ch_enable == 1 else self._op_off

    @property
    def native_current_temperature(self) -> float | None:
        """Return the heating water temperature."""
        return self._device.ch_water_temp

    @property
    def native_target_temperature(self) -> float | None:
        """Return the heating water target temperature."""
        return self._device.ch_setpoint

    async def async_set_temperature(self, **kwargs):
        """Set the heating water target temperature (option_key 162)."""
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return
        auto_enabled = bool(self._device.ext_auto_ctrl)
        try:
            await self._send_command(162, int(temperature))
            return
        except HomeAssistantError:
            # Local link writes directly; cloud fallback may reject while auto
            # control is enabled, so temporarily disable it and restore it.
            if not auto_enabled:
                raise
        await self._send_command(157, 0)
        await self._send_command(162, int(temperature))
        await self._send_command(157, 1)

    async def async_set_operation_mode(self, operation_mode: str):
        """Toggle heating enable (option_key 160) without changing auto control."""
        if operation_mode == self._op_off:
            await self._send_command(160, 0)
        elif operation_mode == self._op_on:
            await self._send_command(160, 1)
