import logging

DOMAIN = "ciaowarm_mqtt"
LOGGER = logging.getLogger(__package__)
REQUEST_URL_PREFIX = "https://api.iwarm.com"
CONF_PHONE = "phone"
CONF_KEY = "key"

# Local LAN proxy configuration (integration options, all optional)
CONF_LOCAL_MODE = "local_mode"
CONF_LOCAL_ENABLED = "local_enabled"
CONF_LOCAL_HTTP_PORT = "local_http_port"
CONF_LOCAL_MQTT_PORT = "local_mqtt_port"
CONF_LOCAL_HOST = "local_host"
CONF_LOCAL_CLOUD_SYNC = "local_cloud_sync"
CONF_LOCAL_OFFLINE = "local_offline"
CONF_LOCAL_PRODUCT_KEY = "local_product_key"

MODE_LOCAL_ONLY = "local_only"
MODE_LOCAL_FIRST = "local_first"
MODE_CLOUD_ONLY = "cloud_only"
LOCAL_MODES = (MODE_LOCAL_ONLY, MODE_LOCAL_FIRST, MODE_CLOUD_ONLY)
DEFAULT_LOCAL_MODE = MODE_LOCAL_ONLY

DEFAULT_LOCAL_HTTP_PORT = 8080
DEFAULT_LOCAL_MQTT_PORT = 18830
DEFAULT_LOCAL_HOST = ""
DEFAULT_LOCAL_CLOUD_SYNC = True
DEFAULT_LOCAL_OFFLINE = False
DEFAULT_LOCAL_PRODUCT_KEY = ""


def resolve_local_mode(options: dict | None) -> str:
    """Resolve the working mode, including legacy option flags and stored labels."""
    options = options or {}
    raw = options.get(CONF_LOCAL_MODE)
    if raw in LOCAL_MODES:
        return raw
    if raw:
        from .i18n import mode_from_legacy_label
        mapped = mode_from_legacy_label(raw)
        if mapped:
            return mapped
    if not options.get(CONF_LOCAL_ENABLED, True):
        return MODE_CLOUD_ONLY
    if options.get(CONF_LOCAL_OFFLINE, False):
        return MODE_LOCAL_ONLY
    if not options.get(CONF_LOCAL_CLOUD_SYNC, True):
        return MODE_LOCAL_ONLY
    return MODE_LOCAL_FIRST


# Cloud domain and fallback IP for gateway HTTP bootstrap endpoints
CLOUD_API_HOST = "api.iwarm.com"
CLOUD_API_FALLBACK_IP = "106.14.188.72"

# Work mode tokens; translated labels are managed in translations/*.json
WORK_MODE_KEYS = {
    0: "away",
    1: "home",
    2: "sleep",
}


class XiaowoApiError(Exception):
    """Error returned by the Ciaowarm cloud API."""


class XiaowoDevice:
    def __init__(self, phone, token, gateway_id, thermostat_id, boiler_id):
        self.phone = phone
        self.token = token
        self.gateway_id = gateway_id
        self.thermostat_id = thermostat_id
        self.boiler_id = boiler_id


class XiaowoThermostat(XiaowoDevice):
    def __init__(self, phone, token, gateway_id, thermostat):
        self.phone = phone
        self.token = token
        self.gateway_id = gateway_id
        self.thermostat_id = thermostat.get('thermostat_id')
        self.boiler_id = 0
        self.work_mode = thermostat.get('work_mode')
        self.trg_temp = thermostat.get('trg_temp')
        self.room_temp = thermostat.get('room_temp')
        self.room_temp_correct = thermostat.get('room_temp_correct')
        self.trg_temp_home = thermostat.get('trg_temp_home')
        self.trg_temp_leave = thermostat.get('trg_temp_leave')
        self.trg_temp_sleep = thermostat.get('trg_temp_sleep')
        self.thermostat_online = thermostat.get('thermostat_online')
        self.thermostat_name = thermostat.get('thermostat_name')

    @property
    def online(self) -> bool:
        """Return whether the device is online."""
        return bool(self.thermostat_online)

    def update(self, thermostat):
        self.work_mode = thermostat.get('work_mode')
        self.trg_temp = thermostat.get('trg_temp')
        self.room_temp = thermostat.get('room_temp')
        self.room_temp_correct = thermostat.get('room_temp_correct')
        self.trg_temp_home = thermostat.get('trg_temp_home')
        self.trg_temp_leave = thermostat.get('trg_temp_leave')
        self.trg_temp_sleep = thermostat.get('trg_temp_sleep')
        self.thermostat_online = thermostat.get('thermostat_online')
        self.thermostat_name = thermostat.get('thermostat_name')


class XiaowoExtBoiler(XiaowoDevice):
    def __init__(self, phone, token, gateway_id, ext_boiler):
        self.phone = phone
        self.token = token
        self.gateway_id = gateway_id
        self.thermostat_id = 0
        self.boiler_id = 0
        self.ch_setpoint = ext_boiler.get('ch_setpoint')
        self.dhw_setpoint = ext_boiler.get('dhw_setpoint')
        self.ext_auto_ctrl = ext_boiler.get('ext_auto_ctrl')
        self.ch_enable = ext_boiler.get('ch_enable')
        self.dhw_enable = ext_boiler.get('dhw_enable')
        self.ext_boiler_online = ext_boiler.get('ext_boiler_online')
        self.ch_water_temp = ext_boiler.get('ch_water_temp')
        self.dhw_water_temp = ext_boiler.get('dhw_water_temp')
        self.flame = ext_boiler.get('flame')
        self.error_code = ext_boiler.get('error_code')

    @property
    def online(self) -> bool:
        """Return whether the device is online."""
        return bool(self.ext_boiler_online)

    def update(self, ext_boiler):
        self.ch_setpoint = ext_boiler.get('ch_setpoint')
        self.dhw_setpoint = ext_boiler.get('dhw_setpoint')
        self.ext_auto_ctrl = ext_boiler.get('ext_auto_ctrl')
        self.ch_enable = ext_boiler.get('ch_enable')
        self.dhw_enable = ext_boiler.get('dhw_enable')
        self.ext_boiler_online = ext_boiler.get('ext_boiler_online')
        self.ch_water_temp = ext_boiler.get('ch_water_temp')
        self.dhw_water_temp = ext_boiler.get('dhw_water_temp')
        self.flame = ext_boiler.get('flame')
        self.error_code = ext_boiler.get('error_code')
