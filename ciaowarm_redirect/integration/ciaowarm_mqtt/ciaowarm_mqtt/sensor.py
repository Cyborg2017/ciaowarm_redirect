"""Sensor platform for Ciaowarm MQTT."""
from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .base import XiaowoEntity
from .const import (
    DOMAIN,
    MODE_CLOUD_ONLY,
    XiaowoExtBoiler,
    XiaowoThermostat,
    resolve_local_mode,
)
from .i18n import localize

# object_id, translation key, icon, unit
OPTIONS = {
    "thermostat_gateway_id": [
        "Thermostat_gateway_id",
        "entity.sensor.thermostat_gateway_id",
        "mdi:identifier",
        None,
    ],
    "thermostat_id": [
        "Thermostat_thermostat_id",
        "entity.sensor.thermostat_id",
        "mdi:identifier",
        None,
    ],
    "room_temp": [
        "Thermostat_room_temp",
        "entity.sensor.room_temp",
        "mdi:home-thermometer-outline",
        "°C",
    ],
    "room_temp_correct": [
        "Thermostat_room_temp_correct",
        "entity.sensor.room_temp_correct",
        "mdi:home-thermometer-outline",
        "°C",
    ],
    "thermostat_online": [
        "Thermostat_online",
        "entity.sensor.thermostat_online",
        "mdi:signal-variant",
        None,
    ],
    "thermostat_name": [
        "Thermostat_thermostat_name",
        "entity.sensor.thermostat_name",
        "mdi:subtitles-outline",
        None,
    ],
    "ext_boiler_online": [
        "Ext_boiler_online",
        "entity.sensor.ext_boiler_online",
        "mdi:signal-variant",
        None,
    ],
    "ext_ch_water_temp": [
        "Ext_boiler_ch_water_temp",
        "entity.sensor.ext_ch_water_temp",
        "mdi:sun-thermometer-outline",
        "°C",
    ],
    "ext_dhw_water_temp": [
        "Ext_boiler_dhw_water_temp",
        "entity.sensor.ext_dhw_water_temp",
        "mdi:water-thermometer-outline",
        "°C",
    ],
    "ext_flame": [
        "Ext_boiler_flame",
        "entity.sensor.ext_flame",
        "mdi:fire",
        None,
    ],
    "ext_error_code": [
        "Ext_boiler_error_code",
        "entity.sensor.ext_error_code",
        "mdi:alert-outline",
        None,
    ],
}


def _div10(value):
    """Convert a cloud value scaled by 10 to the displayed value."""
    return value / 10 if value is not None else None


# Raw value extraction for each measurement key
SENSOR_RAW = {
    "thermostat_gateway_id": lambda d: d.gateway_id,
    "thermostat_id": lambda d: d.thermostat_id,
    "room_temp": lambda d: _div10(d.room_temp),
    "room_temp_correct": lambda d: _div10(d.room_temp_correct),
    "thermostat_online": lambda d: d.thermostat_online,
    "thermostat_name": lambda d: d.thermostat_name,
    "ext_boiler_online": lambda d: d.ext_boiler_online,
    "ext_ch_water_temp": lambda d: d.ch_water_temp,
    "ext_dhw_water_temp": lambda d: d.dhw_water_temp,
    "ext_flame": lambda d: d.flame,
    "ext_error_code": lambda d: d.error_code,
}

# Enum measurements return translation keys for display values
SENSOR_DISPLAY = {
    "thermostat_online": lambda raw: "state.online" if raw else "state.offline",
    "ext_boiler_online": lambda raw: "state.online" if raw else "state.offline",
    "ext_flame": lambda raw: "state.flame_on" if raw == 1 else "state.flame_off",
}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities):
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]
    device_list = data["devices"]
    entities: list[SensorEntity] = []
    for device in device_list:
        if isinstance(device, XiaowoThermostat):
            device_id = "t" + str(device.thermostat_id)
            entities.append(
                XiaowoSensor(
                    hass, coordinator, device, "thermostat_gateway_id", device_id
                )
            )
            entities.append(
                XiaowoSensor(hass, coordinator, device, "thermostat_id", device_id)
            )
            entities.append(
                XiaowoSensor(hass, coordinator, device, "room_temp", device_id)
            )
            entities.append(
                XiaowoSensor(
                    hass, coordinator, device, "room_temp_correct", device_id
                )
            )
            entities.append(
                XiaowoSensor(
                    hass, coordinator, device, "thermostat_online", device_id
                )
            )
            entities.append(
                XiaowoSensor(
                    hass, coordinator, device, "thermostat_name", device_id
                )
            )
        if isinstance(device, XiaowoExtBoiler):
            device_id = "e" + str(device.gateway_id)
            entities.append(
                XiaowoSensor(
                    hass, coordinator, device, "ext_boiler_online", device_id
                )
            )
            entities.append(
                XiaowoSensor(
                    hass, coordinator, device, "ext_ch_water_temp", device_id
                )
            )
            entities.append(
                XiaowoSensor(
                    hass, coordinator, device, "ext_dhw_water_temp", device_id
                )
            )
            entities.append(
                XiaowoSensor(hass, coordinator, device, "ext_flame", device_id)
            )
            entities.append(
                XiaowoSensor(
                    hass, coordinator, device, "ext_error_code", device_id
                )
            )

    gateway_ids = {
        int(device.gateway_id)
        for device in device_list
        if getattr(device, "gateway_id", None) is not None
    }
    local_proxy = data.get("local_proxy")
    if local_proxy is not None:
        gateway_ids.update(int(gid) for gid in local_proxy.known_gateway_ids)
    cloud_only = resolve_local_mode(entry.options or {}) == MODE_CLOUD_ONLY
    if cloud_only:
        _async_remove_diagnostic_entities(hass, entry.entry_id)
    for gateway_id in sorted(gateway_ids):
        for key in GATEWAY_DIAGNOSTICS:
            if cloud_only and key in LOCAL_ONLY_DIAGNOSTICS:
                continue
            entities.append(
                XiaowoGatewayDiagnosticSensor(hass, coordinator, gateway_id, key)
            )

    async_add_entities(entities)


def _async_remove_diagnostic_entities(hass: HomeAssistant, entry_id: str) -> None:
    """Remove local proxy diagnostic entities when running in cloud-only mode."""
    entity_registry = er.async_get(hass)
    suffixes = tuple(f"Gateway_{key}" for key in LOCAL_ONLY_DIAGNOSTICS)
    for registry_entry in list(entity_registry.entities.values()):
        if registry_entry.platform != DOMAIN:
            continue
        if registry_entry.config_entry_id != entry_id:
            continue
        if registry_entry.unique_id.endswith(suffixes):
            entity_registry.async_remove(registry_entry.entity_id)


class XiaowoSensor(XiaowoEntity, SensorEntity):
    """Generic sensor backed by the shared device model."""

    def __init__(self, hass, coordinator, device, option, device_id):
        """Initialize the sensor."""
        super().__init__(hass, coordinator, device, device_id)
        self._object_id = OPTIONS[option][0]
        self._name = localize(hass, OPTIONS[option][1])
        self._icon = OPTIONS[option][2]
        self._type = option
        self._attr_unique_id = f"{super().unique_id}{OPTIONS[option][0]}"
        unit = OPTIONS[option][3]
        if unit == UnitOfTemperature.CELSIUS:
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_native_unit_of_measurement = unit
            self._attr_suggested_display_precision = 1
        if self._type in ("thermostat_online", "ext_boiler_online"):
            self._attr_device_class = "enum"
            self._attr_options = [
                localize(hass, "state.online"),
                localize(hass, "state.offline"),
            ]
        elif self._type == "ext_flame":
            self._attr_device_class = "enum"
            self._attr_options = [
                localize(hass, "state.flame_on"),
                localize(hass, "state.flame_off"),
            ]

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
    def extra_state_attributes(self):
        """Return entity specific state attributes."""
        return {"states": SENSOR_RAW[self._type](self._device)}

    @property
    def native_value(self):
        """Return the current state."""
        raw = SENSOR_RAW[self._type](self._device)
        display = SENSOR_DISPLAY.get(self._type)
        if display is not None:
            return localize(self._hass, display(raw))
        return raw


GATEWAY_DIAGNOSTICS = {
    "connection_mode": ("entity.sensor.connection_mode", "mdi:connection"),
    "local_connected": ("entity.sensor.local_connected", "mdi:lan-connect"),
    "cloud_sync": ("entity.sensor.cloud_sync", "mdi:cloud-sync-outline"),
    "wifi_signal": ("entity.sensor.wifi_signal", "mdi:wifi"),
}

# Local proxy diagnostics do not apply when the integration runs in cloud-only mode.
LOCAL_ONLY_DIAGNOSTICS = ("local_connected", "cloud_sync", "wifi_signal")


class XiaowoGatewayDiagnosticSensor(CoordinatorEntity, SensorEntity):
    """Gateway connection mode and local proxy diagnostics."""

    _attr_should_poll = False

    def __init__(self, hass, coordinator, gateway_id: int, key: str):
        """Initialize the diagnostic sensor."""
        super().__init__(coordinator)
        self._hass = hass
        self._gateway_id = gateway_id
        self._key = key
        name_key, self._icon = GATEWAY_DIAGNOSTICS[key]
        self._name = localize(hass, name_key)
        self._attr_unique_id = f"xiaowo.g{gateway_id}Gateway_{key}"
        if key == "connection_mode":
            self._attr_device_class = "enum"
            self._attr_options = [
                localize(hass, "mode.local_only"),
                localize(hass, "mode.local_first"),
                localize(hass, "mode.cloud_only"),
            ]
        elif key == "local_connected":
            self._attr_device_class = "enum"
            self._attr_options = [
                localize(hass, "state.online"),
                localize(hass, "state.waiting"),
                localize(hass, "state.offline"),
            ]
        elif key == "cloud_sync":
            self._attr_device_class = "enum"
            self._attr_options = [
                localize(hass, "state.connected"),
                localize(hass, "state.disconnected"),
                localize(hass, "state.disabled"),
            ]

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
    def available(self) -> bool:
        """Diagnostic entities are always available."""
        return True

    @property
    def device_info(self) -> DeviceInfo:
        """Attach the entity to the gateway device."""
        return DeviceInfo(identifiers={(DOMAIN, f"g{self._gateway_id}")})

    @property
    def native_value(self):
        """Read live diagnostics from the local proxy."""
        proxy = getattr(self.coordinator, "local_proxy", None)
        if proxy is None:
            return None
        if self._key == "connection_mode":
            mode = getattr(proxy, "mode", None) or MODE_CLOUD_ONLY
            return localize(self._hass, f"mode.{mode}")
        if self._key == "local_connected":
            if proxy.is_gateway_connected(self._gateway_id):
                key = "state.online"
            elif getattr(proxy, "local_broker_running", False):
                key = "state.waiting"
            else:
                key = "state.offline"
            return localize(self._hass, key)
        if self._key == "cloud_sync":
            if not getattr(proxy, "cloud_sync", False):
                return localize(self._hass, "state.disabled")
            return localize(
                self._hass,
                "state.connected"
                if proxy.is_cloud_connected(self._gateway_id)
                else "state.disconnected",
            )
        if self._key == "wifi_signal":
            return proxy.get_wifi_signal(self._gateway_id)
        return None
