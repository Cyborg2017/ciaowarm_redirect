"""Config flow for Ciaowarm MQTT."""
from __future__ import annotations

import asyncio

import aiohttp
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_KEY,
    CONF_LOCAL_HOST,
    CONF_LOCAL_HTTP_PORT,
    CONF_LOCAL_MODE,
    CONF_LOCAL_MQTT_PORT,
    CONF_LOCAL_PRODUCT_KEY,
    CONF_PHONE,
    DEFAULT_LOCAL_HOST,
    DEFAULT_LOCAL_HTTP_PORT,
    DEFAULT_LOCAL_MODE,
    DEFAULT_LOCAL_MQTT_PORT,
    DEFAULT_LOCAL_PRODUCT_KEY,
    DOMAIN,
    LOGGER,
    REQUEST_URL_PREFIX,
    resolve_local_mode,
)
from .i18n import async_preload, localize_mode_options

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)


def _mode_selector(hass) -> selector.SelectSelector:
    """Build a dropdown selector with translated mode labels."""
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=localize_mode_options(hass),
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


class XiaowoConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Xiaowo Config Flow."""

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Return the options flow."""
        return XiaowoOptionsFlow()

    async def async_step_user(self, user_input=None):
        """Handle the user step."""
        await async_preload(self.hass)
        errors = {}
        placeholders = {}

        if user_input is not None:
            device_info_url = (
                f"{REQUEST_URL_PREFIX}/ciaowarm/hass/v1/account/check"
                f"?phone={user_input[CONF_PHONE]}"
            )
            try:
                headers = {"token": user_input[CONF_KEY]}
                session = async_get_clientsession(self.hass)
                async with session.get(
                    device_info_url, headers=headers, timeout=REQUEST_TIMEOUT
                ) as response:
                    json_data = await response.json()
                if json_data is not None and json_data.get("message_code") == 0:
                    data = {
                        CONF_PHONE: user_input[CONF_PHONE],
                        CONF_KEY: user_input[CONF_KEY],
                    }
                    return self.async_create_entry(
                        title=user_input[CONF_PHONE],
                        data=data,
                        options={
                            CONF_LOCAL_MODE: user_input.get(
                                CONF_LOCAL_MODE, DEFAULT_LOCAL_MODE
                            ),
                        },
                    )
                LOGGER.error("Account check failed: %s", json_data)
                errors["base"] = "cloud_rejected"
            except (asyncio.TimeoutError, aiohttp.ClientError):
                LOGGER.error("Error while accessing: %s", device_info_url)
                errors["base"] = "request_failed"

        if user_input is None:
            user_input = {}

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_PHONE, default=user_input.get(CONF_PHONE, "")
                    ): str,
                    vol.Required(
                        CONF_KEY, default=user_input.get(CONF_KEY, "")
                    ): str,
                    vol.Optional(
                        CONF_LOCAL_MODE,
                        default=user_input.get(CONF_LOCAL_MODE, DEFAULT_LOCAL_MODE),
                    ): _mode_selector(self.hass),
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )


class XiaowoOptionsFlow(config_entries.OptionsFlow):
    """Options for local proxy mode, ports, host address and product key."""

    async def async_step_init(self, user_input=None):
        """Manage local proxy options."""
        await async_preload(self.hass)
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        options = self.config_entry.options or {}
        host_default = options.get(CONF_LOCAL_HOST, DEFAULT_LOCAL_HOST)
        if not host_default:
            data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
            local_proxy = data.get("local_proxy")
            if local_proxy is not None:
                detected = await self.hass.async_add_executor_job(
                    local_proxy._resolve_local_host
                )
                host_default = detected or DEFAULT_LOCAL_HOST
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_LOCAL_MODE,
                    default=resolve_local_mode(options),
                ): _mode_selector(self.hass),
                vol.Optional(
                    CONF_LOCAL_MQTT_PORT,
                    default=options.get(
                        CONF_LOCAL_MQTT_PORT, DEFAULT_LOCAL_MQTT_PORT
                    ),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
                vol.Optional(
                    CONF_LOCAL_HTTP_PORT,
                    default=options.get(
                        CONF_LOCAL_HTTP_PORT, DEFAULT_LOCAL_HTTP_PORT
                    ),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
                vol.Optional(
                    CONF_LOCAL_HOST,
                    default=host_default,
                ): str,
                vol.Optional(
                    CONF_LOCAL_PRODUCT_KEY,
                    default=options.get(
                        CONF_LOCAL_PRODUCT_KEY, DEFAULT_LOCAL_PRODUCT_KEY
                    ),
                ): str,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
