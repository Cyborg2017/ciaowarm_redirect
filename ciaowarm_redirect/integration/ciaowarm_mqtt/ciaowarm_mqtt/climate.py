"""Climate platform for ciaowarm thermostats."""
from __future__ import annotations

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry

from .base import XiaowoEntity
from .const import (
    DOMAIN,
    WORK_MODE_KEYS,
    XiaowoExtBoiler,
    XiaowoThermostat,
)
from .i18n import localize

# work_mode target temperature field and option_key
WORK_MODE_FIELDS = {
    0: ("trg_temp_leave", 14),
    1: ("trg_temp_home", 15),
    2: ("trg_temp_sleep", 16),
}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities):
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]
    device_list = data["devices"]
    entities: list[XiaowoClimate] = []
    for device in device_list:
        if isinstance(device, XiaowoThermostat):
            device_id = "t" + str(device.thermostat_id)
            ext_boiler = next(
                (
                    item
                    for item in device_list
                    if isinstance(item, XiaowoExtBoiler)
                    and item.gateway_id == device.gateway_id
                ),
                None,
            )
            entities.append(
                XiaowoClimate(hass, coordinator, device, device_id, ext_boiler)
            )

    async_add_entities(entities)


class XiaowoClimate(XiaowoEntity, ClimateEntity):
    """Thermostat climate entity with mode-based target temps and presets."""

    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.HEAT]
    _attr_min_temp = 5
    _attr_max_temp = 35
    _attr_target_temperature_step = 1
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.PRESET_MODE
    )

    def __init__(
        self,
        hass,
        coordinator,
        device: XiaowoThermostat,
        device_id,
        ext_boiler: XiaowoExtBoiler | None = None,
    ):
        """Initialize the climate entity."""
        super().__init__(hass, coordinator, device, device_id)
        self._ext_boiler = ext_boiler
        if ext_boiler is not None:
            self._attr_hvac_modes = [HVACMode.HEAT, HVACMode.OFF]
            self._attr_supported_features |= (
                ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
            )
        self._mode_to_preset = {
            mode: localize(hass, f"preset.{key}")
            for mode, key in WORK_MODE_KEYS.items()
        }
        self._preset_to_mode = {
            label: mode for mode, label in self._mode_to_preset.items()
        }
        self._attr_preset_modes = [
            self._mode_to_preset[mode] for mode in sorted(WORK_MODE_KEYS)
        ]
        self._attr_unique_id = f"{super().unique_id}Thermostat_climate"
        self._name = localize(hass, "entity.climate.name")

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
        return "mdi:thermostat"

    @property
    def hvac_mode(self):
        """Return OFF only when both automatic control and heating are disabled.

        ch_enable drops to 0 whenever the room reaches the target temperature;
        that is a temporary pause in heating, not the user turning heating off.
        """
        if (
            self._ext_boiler is not None
            and not self._ext_boiler.ch_enable
            and not self._ext_boiler.ext_auto_ctrl
        ):
            return HVACMode.OFF
        return HVACMode.HEAT

    @property
    def hvac_action(self) -> HVACAction:
        """Return the current heating action."""
        if self.hvac_mode == HVACMode.OFF:
            return HVACAction.OFF
        current_temp = self.native_current_temperature
        target_temp = self.native_target_temperature
        if current_temp is not None and target_temp is not None:
            if current_temp < target_temp:
                return HVACAction.HEATING
            return HVACAction.IDLE
        return HVACAction.HEATING

    @property
    def native_current_temperature(self) -> float | None:
        """Return the current room temperature."""
        if self._device.room_temp is None:
            return None
        return self._device.room_temp / 10

    @property
    def native_target_temperature(self) -> float | None:
        """Return the target temperature for the current work mode."""
        field = WORK_MODE_FIELDS.get(self._device.work_mode, (None, None))[0]
        if field is None:
            return None
        return getattr(self._device, field, None)

    @property
    def preset_mode(self) -> str | None:
        """Return the current preset mode."""
        return self._mode_to_preset.get(self._device.work_mode)

    async def async_set_temperature(self, **kwargs):
        """Write the target temperature for the current work mode."""
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return
        work_mode = self._device.work_mode
        field_and_key = WORK_MODE_FIELDS.get(work_mode)
        if field_and_key is None:
            return
        field, option_key = field_and_key
        await self._send_command(option_key, int(temperature))

    async def async_set_preset_mode(self, preset_mode: str):
        """Switch between away, home and sleep presets."""
        work_mode = self._preset_to_mode.get(preset_mode)
        if work_mode is None:
            return
        await self._send_command(17, work_mode)

    async def async_set_hvac_mode(self, hvac_mode):
        """Set heating and automatic control in the required order."""
        if self._ext_boiler is None:
            return
        if hvac_mode == HVACMode.OFF:
            commands = [(157, 0), (160, 0)]
        elif hvac_mode == HVACMode.HEAT:
            commands = [(160, 1), (157, 1)]
        else:
            return
        for option_key, option_value in commands:
            await self._send_command(option_key, option_value, self._ext_boiler)
