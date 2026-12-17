import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
from .moj_elektro_api import MojElektroApi
from .const import DOMAIN, CONF_TOKEN, CONF_METER_ID, CONF_DECIMAL
from . import meter_already_configured

class MojeElektroFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1
    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            meter_id = user_input[CONF_METER_ID]
            if meter_already_configured(
                self.hass.config_entries.async_entries(DOMAIN),
                meter_id,
            ):
                return self.async_abort(reason="already_configured")
            session = async_get_clientsession(self.hass)
            decimal = user_input.get(CONF_DECIMAL)
            api = MojElektroApi(user_input[CONF_TOKEN], meter_id, decimal, session)
            error = await api.validate_token(dt_util.now().date())
            if error is None:
                await self.async_set_unique_id(meter_id)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title="Moj Elektro", data=user_input)
            errors["base"] = error

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({
                vol.Required(CONF_TOKEN): str,
                vol.Required(CONF_METER_ID): str,
                vol.Optional(CONF_DECIMAL): vol.All(vol.Coerce(float), vol.Range(min=0, max=10))
            }),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data):
        """Start a repair when the token is rejected."""

        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        """Ask for a new token and reload the entry."""

        errors = {}
        entry = self._reauth_entry
        if user_input is not None and entry is not None:
            session = async_get_clientsession(self.hass)
            api = MojElektroApi(
                user_input[CONF_TOKEN],
                entry.data[CONF_METER_ID],
                entry.data.get(CONF_DECIMAL),
                session,
            )
            error = await api.validate_token(dt_util.now().date())
            if error is None:
                self.hass.config_entries.async_update_entry(
                    entry,
                    data={**entry.data, CONF_TOKEN: user_input[CONF_TOKEN]},
                )
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reauth_successful")
            errors["base"] = error

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_TOKEN): str}),
            errors=errors,
        )
