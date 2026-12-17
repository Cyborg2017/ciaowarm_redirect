import asyncio
import inspect
from datetime import timedelta

import aiohttp

from homeassistant.components.logbook import async_log_entry
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .local_proxy import LocalProxyManager
from .const import (
    DOMAIN,
    LOGGER,
    REQUEST_URL_PREFIX,
    CONF_PHONE,
    CONF_KEY,
    MODE_LOCAL_ONLY,
    WORK_MODE_KEYS,
    resolve_local_mode,
    XiaowoApiError,
    XiaowoDevice, XiaowoThermostat, XiaowoExtBoiler,
)
from .i18n import async_preload, localize

GATEWAY_PLATFORMS = [
    Platform.SENSOR,
    Platform.NUMBER,
    Platform.SWITCH,
    Platform.CLIMATE,
    Platform.WATER_HEATER,
]

UPDATE_INTERVAL = timedelta(seconds=20)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)

# Legacy controls replaced by climate/water_heater/switch entities and removed
# features; these stale registry entries are cleaned up after upgrade. Target
# temperature number entities for away/home/sleep are kept.
STALE_ENTITY_SUFFIXES = (
    "Thermostat_work_mode",
    "Boiler_switch_ctrl",
    "Boiler_season_ctrl",
    "Boiler_dhw_trg_temp",
    "Boiler_auto_ctrl",
    "Boiler_dhw_preheat_status",
    "Ext_boiler_auto_ctrl",
    "Ext_boiler_ch_enable",
    "Ext_boiler_dhw_enable",
    # Third-party boiler setpoints are handled by water_heater entities
    "Ext_boiler_ch_setpoint",
    "Ext_boiler_dhw_setpoint",
    # Duplicate gateway ID sensor after device merge
    "Ext_boiler_gateway_id",
    # Removed gateway last report timestamp diagnostic
    "Gateway_last_update",
    # Removed boiler statistics sensors
    "Boiler_today_gas",
    "Boiler_today_electric",
    "Boiler_today_dhw_water",
    "Boiler_month_gas",
    "Boiler_month_electric",
    "Boiler_month_dhw_water",
    # Removed Ciaowarm boiler support
    "Boiler_water_heater",
    "Boiler_heating_trg_temp",
    "Boiler_gateway_id",
    "Boiler_boiler_id",
    "Boiler_boiler_online",
    "Boiler_water_pressure_value",
    "Boiler_heating_water_temp",
    "Boiler_dhw_water_temp",
    "Boiler_heating_return_water_temp",
    "Boiler_dhw_return_water_temp",
    "Boiler_flame_status",
    "Boiler_fault_code",
    "Boiler_dhw_preheat_mode",
)

# Climate preset changes are attribute changes that native Logbook does not
# render, so add localized Logbook entries after polling confirms them.
# The cloud may briefly report zero temperatures during link glitches; zeros are
# not valid setpoints/room temperatures, so keep the previous value instead.
ZERO_GLITCH_FIELDS = (
    "trg_temp_leave",
    "trg_temp_home",
    "trg_temp_sleep",
    "dhw_trg_temp",
    "room_temp",
    "room_temp_correct",
)

# Mark entities unavailable only after repeated poll failures (20s x 15 = 5 min);
# brief network/DNS glitches keep the last known data.
UNAVAILABLE_AFTER_FAILURES = 15


async def async_fetch_device_info(hass: HomeAssistant, phone: str, token: str) -> list:
    """Fetch cloud device info and return message_info."""
    _device_info_url = REQUEST_URL_PREFIX + "/ciaowarm/hass/v1/device/info?phone=" + phone
    session = async_get_clientsession(hass)
    async with session.get(_device_info_url, headers={'token': token},
                           timeout=REQUEST_TIMEOUT) as response:
        json_data = await response.json()
    message_code = json_data.get("message_code")
    if message_code != 0:
        raise XiaowoApiError(
            json_data.get("message_info", localize(hass, "error.unknown")))
    return json_data.get("message_info") or []


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up ciaowarm from a config entry."""
    await async_preload(hass)
    hass.data.setdefault(DOMAIN, {})
    phone = entry.data[CONF_PHONE]
    access_token = entry.data[CONF_KEY]

    # Local cache allows offline startup with the last known device list.
    store = Store(hass, 1, f"{DOMAIN}_cache_{entry.entry_id}")
    cached = await store.async_load()
    cache: dict = cached if isinstance(cached, dict) else {}

    mode = resolve_local_mode(entry.options or {})
    offline_mode = mode == MODE_LOCAL_ONLY

    # Start local services early so gateways can connect while cloud is polled.
    local_proxy = LocalProxyManager(hass, entry.entry_id, entry.options or {}, cache, store)
    await local_proxy.async_start()

    cloud_error = None
    message_info = None
    used_cache = False
    cached_device_info = cache.get("device_info")
    if (offline_mode and isinstance(cached_device_info, list)
            and cached_device_info):
        LOGGER.info("Local-only mode, using cached device list without cloud request")
        message_info = cached_device_info
        used_cache = True
    elif offline_mode:
        LOGGER.warning("Local-only mode has no cached device list, trying cloud once")

    if message_info is None:
        try:
            message_info = await async_fetch_device_info(hass, phone, access_token)
        except XiaowoApiError as err:
            cloud_error = f"Cloud API error: {err}"
        except (asyncio.TimeoutError, aiohttp.ClientError):
            cloud_error = f"Cloud API unavailable: {REQUEST_URL_PREFIX}"

    if message_info is not None:
        cache["device_info"] = message_info
    else:
        LOGGER.warning("%s", cloud_error)
        cached_device_info = cache.get("device_info")
        if isinstance(cached_device_info, list) and cached_device_info:
            LOGGER.warning("Cloud device info unavailable, using cached device list")
            message_info = cached_device_info
            used_cache = True
        else:
            LOGGER.error("%s", cloud_error)
            await local_proxy.async_stop()
            return False

    device_registry = dr.async_get(hass)
    device_list: list[XiaowoDevice] = []
    for item in message_info:
        gateway_id = item.get('gateway_id')
        gateway_device_id = "g" + str(gateway_id)
        # Merge all thermostats and boilers under a single gateway device entry.
        gateway_device = device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, gateway_device_id)},
            manufacturer="IWARM TECH CO., LTD.",
            name=localize(hass, "device.gateway_name", gateway_id=gateway_id),
            model="gateway",
        )
        legacy_device_ids: list[str] = []
        for gateway_item in item:
            if gateway_item == "thermostats":
                thermostats = item[gateway_item]
                for thermostat in thermostats:
                    device_list.append(XiaowoThermostat(phone, access_token, gateway_id, thermostat))
                    legacy_device_ids.append("t" + str(thermostat["thermostat_id"]))
            if gateway_item == "extBoiler":
                ext_boiler = item[gateway_item]
                device_list.append(XiaowoExtBoiler(phone, access_token, gateway_id, ext_boiler))
                legacy_device_ids.append("e" + str(gateway_id))
        if legacy_device_ids:
            await _async_merge_gateway_devices(
                hass, device_registry, gateway_device, entry.entry_id,
                legacy_device_ids)

    coordinator = XiaowoCoordinator(hass, phone, access_token, device_list)
    coordinator._allow_initial_offline = used_cache
    coordinator.offline_mode = offline_mode

    local_proxy.set_known_gateway_ids(
        item.get("gateway_id") for item in message_info
        if isinstance(item, dict) and item.get("gateway_id") is not None)
    local_proxy.set_cloud_device_info(message_info)
    coordinator.local_proxy = local_proxy
    local_proxy.on_local_update = coordinator.apply_local_state
    local_proxy.on_gateway_disconnect = coordinator.handle_gateway_disconnect
    if local_proxy.gateway_states:
        coordinator.apply_local_state()
    await local_proxy.async_save_cache()

    await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator,
        "local_proxy": local_proxy,
        "devices": device_list,
    }

    _async_remove_stale_entities(hass, entry)

    await hass.config_entries.async_forward_entry_setups(entry, GATEWAY_PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(update_listener))

    return True


async def _async_merge_gateway_devices(hass: HomeAssistant, device_registry,
                                       target_device, entry_id: str,
                                       legacy_device_ids: list[str]) -> None:
    """Move entities from legacy child devices to the gateway device and remove old entries."""
    entity_registry = er.async_get(hass)
    entry_devices = dr.async_entries_for_config_entry(device_registry, entry_id)
    for legacy_device_id in legacy_device_ids:
        legacy_identifier = (DOMAIN, legacy_device_id)
        legacy_device = next(
            (device for device in entry_devices
             if legacy_identifier in device.identifiers),
            None,
        )
        if legacy_device is None or legacy_device.id == target_device.id:
            continue
        for registry_entry in list(entity_registry.entities.values()):
            if registry_entry.device_id != legacy_device.id:
                continue
            entity_registry.async_update_entity(
                registry_entry.entity_id, device_id=target_device.id)
        result = device_registry.async_remove_device(legacy_device.id)
        if inspect.isawaitable(result):
            await result


def _async_remove_stale_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove stale entities that are no longer provided by this integration."""
    entity_registry = er.async_get(hass)
    for registry_entry in list(entity_registry.entities.values()):
        if registry_entry.platform != DOMAIN:
            continue
        if registry_entry.config_entry_id != entry.entry_id:
            continue
        if (registry_entry.unique_id.endswith(STALE_ENTITY_SUFFIXES)
                or "Manifold_" in registry_entry.unique_id
                or "Valve_" in registry_entry.unique_id):
            entity_registry.async_remove(registry_entry.entity_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, GATEWAY_PLATFORMS)
    if unload_ok:
        data = hass.data[DOMAIN].pop(entry.entry_id, None)
        local_proxy = data.get("local_proxy") if isinstance(data, dict) else None
        if local_proxy is not None:
            await local_proxy.async_save_cache()
            await local_proxy.async_stop()
    return unload_ok


async def update_listener(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Handle options update."""
    await hass.config_entries.async_reload(config_entry.entry_id)


class XiaowoCoordinator(DataUpdateCoordinator[list[XiaowoDevice]]):
    """Poll cloud device info and update the shared device model."""

    def __init__(self, hass: HomeAssistant, phone: str, token: str, device_list: list[XiaowoDevice]):
        """Initialize coordinator."""
        super().__init__(
            hass,
            LOGGER,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self._phone = phone
        self._token = token
        self.device_list = device_list
        self._consecutive_failures = 0
        self.local_proxy: LocalProxyManager | None = None
        self.offline_mode = False
        self._allow_initial_offline = False

    @property
    def degraded(self) -> bool:
        """Return whether failures exceeded the availability threshold."""
        return self._consecutive_failures >= UNAVAILABLE_AFTER_FAILURES

    @property
    def local_active(self) -> bool:
        """Return whether a local gateway is connected and active."""
        return self.local_proxy is not None and self.local_proxy.has_active_gateway()

    async def _async_update_data(self) -> list[XiaowoDevice]:
        """Fetch cloud device info and overlay local gateway state."""
        if self.offline_mode:
            if self.local_proxy is not None:
                local_items = self.local_proxy.build_message_info()
                if local_items:
                    self._apply_message_info(local_items)
            self._consecutive_failures = 0
            return self.device_list

        message_info = None
        cloud_error = None
        try:
            message_info = await async_fetch_device_info(self.hass, self._phone, self._token)
        except XiaowoApiError as err:
            cloud_error = f"Cloud API error: {err}"
        except (asyncio.TimeoutError, aiohttp.ClientError) as err:
            cloud_error = f"Cloud API unavailable: {err}"

        local_active = self.local_active
        if message_info is not None:
            self._consecutive_failures = 0
            if self.local_proxy is not None:
                self.local_proxy.set_cloud_device_info(message_info)
            self._apply_message_info(message_info)
        elif local_active:
            # Local gateway is online, so local reports keep entities available.
            self._consecutive_failures = 0
            if cloud_error:
                LOGGER.debug("Cloud API unavailable, using local gateway state: %s", cloud_error)
        elif self._allow_initial_offline:
            # Initial refresh after offline cache startup keeps cached state.
            self._allow_initial_offline = False
            if cloud_error:
                LOGGER.warning("Cloud API unavailable, using cached state: %s", cloud_error)
        else:
            self._consecutive_failures += 1
            raise UpdateFailed(cloud_error or "Cloud API unavailable")

        # Local reports override cloud fields; cloud only fills missing metadata.
        if self.local_proxy is not None:
            local_items = self.local_proxy.build_message_info()
            if local_items:
                self._apply_message_info(local_items)

        return self.device_list

    def _apply_message_info(self, message_info: list) -> None:
        """Apply cloud or converted local device info to the shared models."""
        for item in message_info:
            gateway_id = item.get('gateway_id')
            for gateway_item in item:
                if gateway_item == "thermostats":
                    for thermostat in item[gateway_item]:
                        for device in self.device_list:
                            if isinstance(device, XiaowoThermostat):
                                if device.thermostat_id == thermostat.get('thermostat_id'):
                                    thermostat = self._drop_zero_glitch(device, thermostat)
                                    self._log_thermostat_changes(device, thermostat)
                                    device.update(thermostat)
                if gateway_item == "extBoiler":
                    ext_boiler = item[gateway_item]
                    for device in self.device_list:
                        if isinstance(device, XiaowoExtBoiler):
                            if device.gateway_id == gateway_id:
                                device.update(ext_boiler)

    def apply_local_state(self) -> None:
        """Apply local gateway reports immediately without waiting for cloud polling."""
        if self.local_proxy is None:
            return
        local_items = self.local_proxy.build_message_info()
        if not local_items:
            return
        self._apply_message_info(local_items)
        self._consecutive_failures = 0
        self.async_set_updated_data(self.device_list)

    def handle_gateway_disconnect(self, gateway_id: int) -> None:
        """Mark thermostats and third-party boilers offline when the gateway disconnects."""
        changed = False
        for device in self.device_list:
            if device.gateway_id != gateway_id:
                continue
            if isinstance(device, XiaowoThermostat):
                if device.thermostat_online:
                    device.thermostat_online = False
                    changed = True
            elif isinstance(device, XiaowoExtBoiler):
                if device.ext_boiler_online:
                    device.ext_boiler_online = False
                    changed = True
        if changed:
            self.async_set_updated_data(self.device_list)

    @staticmethod
    def _drop_zero_glitch(device: XiaowoDevice, payload: dict) -> dict:
        """Keep the previous value when the cloud reports a transient zero."""
        for field in ZERO_GLITCH_FIELDS:
            if payload.get(field) == 0:
                LOGGER.debug("Cloud reported zero for %s; keeping previous value", field)
                payload[field] = getattr(device, field, None)
        return payload

    def _logbook_entry(self, name: str, message: str, platform: Platform, unique_id: str) -> None:
        """Write a Logbook entry associated with the target entity."""
        entity_id = er.async_get(self.hass).async_get_entity_id(platform, DOMAIN, unique_id)
        async_log_entry(self.hass, name, message, DOMAIN, entity_id)

    def _log_thermostat_changes(self, device: XiaowoThermostat, thermostat: dict) -> None:
        """Add a localized Logbook entry when the thermostat mode changes."""
        unique_id = f"xiaowo.t{device.thermostat_id}Thermostat_climate"
        name = device.thermostat_name or localize(
            self.hass, "entity.climate.default_name")
        old_mode = device.work_mode
        new_mode = thermostat.get("work_mode")
        if old_mode is not None and new_mode is not None and old_mode != new_mode:
            old_key = WORK_MODE_KEYS.get(old_mode)
            new_key = WORK_MODE_KEYS.get(new_mode)
            old_label = (
                localize(self.hass, f"preset.{old_key}") if old_key else str(old_mode)
            )
            new_label = (
                localize(self.hass, f"preset.{new_key}") if new_key else str(new_mode)
            )
            self._logbook_entry(
                name,
                localize(
                    self.hass,
                    "logbook.mode_changed",
                    old=old_label,
                    new=new_label,
                ),
                Platform.CLIMATE,
                unique_id,
            )
