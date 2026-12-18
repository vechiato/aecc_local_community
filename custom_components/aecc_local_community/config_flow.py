import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .const import (
    CONF_POLL_INTERVAL,
    CONF_READ_MODBUS,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    LOGGER_NAME,
    MAX_POLL_INTERVAL,
    MIN_POLL_INTERVAL,
    get_device_type_name,
)
from .tcp_client import AECCDeviceClient

_LOGGER = logging.getLogger(LOGGER_NAME)


class AeccLocalPluginConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1
    MINOR_VERSION = 1

    def __init__(self):
        self._host: str = ""
        self._port: int = 0
        self._device_sn: str = ""
        self._device_ip: str = ""
        self._device_type: str = ""
        self._device_port: int = 0
        self._default_name: str = ""

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> "AeccLocalOptionsFlow":
        return AeccLocalOptionsFlow(config_entry)

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        """Add a device by IP, for networks where its mDNS announcement doesn't arrive."""
        errors: dict[str, str] = {}
        if user_input is not None:
            ip, port = user_input["device_ip"].strip(), user_input["device_port"]
            client = AECCDeviceClient(ip, port)
            try:
                data = await client.fetch_data()
            finally:
                await client.disconnect()
            serials = [
                str(u["StorageSN"])
                for u in (data or {}).get("Storage_list") or []
                if isinstance(u, dict) and u.get("StorageSN")
            ]
            if not data:
                errors["base"] = "cannot_connect"
            elif not serials:
                errors["base"] = "no_serial"
            elif set(serials) & self._async_current_ids():
                return self.async_abort(reason="already_configured")
            else:
                # ponytail: mDNS announces one serial and we can't tell which unit
                # it is, so take the first. The check above already stops a
                # second entry for a system whose other unit is configured.
                sn = serials[0]
                await self.async_set_unique_id(sn)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=sn,
                    data={
                        "host": ip,
                        "port": port,
                        "device_sn": sn,
                        "device_ip": ip,
                        "device_type": 0,  # only mDNS reports it; diagnostics-only
                        "device_port": port,
                        "friendlyName": sn,
                    },
                )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required("device_ip"): str,
                    vol.Required("device_port", default=8080): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=65535)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo):
        if not discovery_info.name.startswith("SXD-mDNS-IF"):
            return self.async_abort(reason="not_aecc_device")

        self._host = str(discovery_info.addresses[0])
        self._port = discovery_info.port
        properties = dict(discovery_info.properties)

        self._device_sn = properties.get("s_sn", "")
        self._device_ip = properties.get("s_ip", "")
        self._device_type = int(properties.get("s_type", "0"))
        self._device_port = properties.get("s_port", 0)

        device_type_name = get_device_type_name(self._device_type)
        self._default_name = f"{device_type_name}--{self._device_sn}--{self._device_ip}"

        _LOGGER.info("discovery: %s", self._default_name)
        await self.async_set_unique_id(self._device_sn)
        # A device re-added in the vendor app can come back on a new IP; follow it.
        self._abort_if_unique_id_configured(
            updates={
                "host": self._host,
                "device_ip": self._device_ip or self._host,
                "device_port": self._device_port,
            }
        )

        self.context.update({"title_placeholders": {"name": self._default_name}})
        return await self.async_step_confirm_discovery()

    async def async_step_confirm_discovery(
        self,
        user_input: dict[str, Any] | None = None,
    ):
        if user_input is not None:
            return self.async_create_entry(
                title=f"{self._device_sn}",
                data={
                    "host": self._host,
                    "port": self._port,
                    "device_sn": self._device_sn,
                    "device_ip": self._device_ip or self._host,
                    "device_type": self._device_type,
                    "device_port": self._device_port,
                    "friendlyName": user_input.get("deviceName", self._device_sn),
                },
            )

        return self.async_show_form(
            step_id="confirm_discovery",
            description_placeholders={
                "sn": self._device_sn,
                "ip": self._device_ip,
                "type": self._device_type,
            },
            data_schema=vol.Schema(
                {
                    vol.Required("deviceName"): vol.All(str, vol.Length(min=1, max=64)),
                }
            ),
            errors={},
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None):
        """Point an existing entry at a new IP, keeping its entities and history."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            ip, port = user_input["device_ip"].strip(), user_input["device_port"]
            client = AECCDeviceClient(ip, port)
            try:
                data = await client.fetch_data()
            finally:
                await client.disconnect()
            units = (data or {}).get("Storage_list")
            if not data:
                errors["base"] = "cannot_connect"
            elif units and entry.data["device_sn"] not in {
                u.get("StorageSN") for u in units
            }:
                errors["base"] = "wrong_device"
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        "host": ip,
                        "device_ip": ip,
                        "port": port,
                        "device_port": port,
                    },
                )

        return self.async_show_form(
            step_id="reconfigure",
            description_placeholders={"sn": entry.data["device_sn"]},
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "device_ip", default=entry.data.get("device_ip", "")
                    ): str,
                    vol.Required(
                        "device_port",
                        default=int(entry.data.get("device_port") or 8080),
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
                }
            ),
            errors=errors,
        )


class AeccLocalOptionsFlow(config_entries.OptionsFlowWithReload):
    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._entry = config_entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    CONF_POLL_INTERVAL: user_input[CONF_POLL_INTERVAL],
                    CONF_READ_MODBUS: user_input[CONF_READ_MODBUS],
                },
            )

        current = self._entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_POLL_INTERVAL, default=current): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=MIN_POLL_INTERVAL, max=MAX_POLL_INTERVAL),
                    ),
                    vol.Optional(
                        CONF_READ_MODBUS,
                        default=self._entry.options.get(CONF_READ_MODBUS, True),
                    ): bool,
                }
            ),
        )
