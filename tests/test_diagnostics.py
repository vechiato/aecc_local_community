"""Run: python3 tests/test_diagnostics.py (no Home Assistant needed; HA is stubbed)."""

import asyncio
import importlib
import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

for name in (
    "homeassistant",
    "homeassistant.components",
    "homeassistant.components.diagnostics",
    "homeassistant.config_entries",
    "homeassistant.core",
    "homeassistant.loader",
    "homeassistant.util",
    "homeassistant.util.dt",
    "homeassistant.helpers",
    "homeassistant.helpers.update_coordinator",
):
    sys.modules[name] = MagicMock()


async def _version(hass, domain):
    return types.SimpleNamespace(version="9.9.9")


def _redact(data, keys):
    """What HA's async_redact_data does: values of matching keys, at any depth."""
    if isinstance(data, list):
        return [_redact(v, keys) for v in data]
    if isinstance(data, dict):
        return {
            k: "**REDACTED**" if k in keys and v else _redact(v, keys)
            for k, v in data.items()
        }
    return data


sys.modules["homeassistant.components.diagnostics"].async_redact_data = _redact
sys.modules["homeassistant.loader"].async_get_integration = _version
_pkg = types.ModuleType("aecc")
_pkg.__path__ = [
    str(Path(__file__).parents[1] / "custom_components/aecc_local_community")
]
sys.modules["aecc"] = _pkg
diagnostics = importlib.import_module("aecc.diagnostics")


def test_unloaded_entry_does_not_crash():
    hass = types.SimpleNamespace(data={})  # integration never set up for this entry
    entry = types.SimpleNamespace(
        entry_id="x",
        state=types.SimpleNamespace(value="not_loaded"),
        disabled_by="user",
    )
    out = asyncio.run(diagnostics.async_get_config_entry_diagnostics(hass, entry))
    assert out["integration"]["version"] == "9.9.9"
    assert out["entry"] == {"state": "not_loaded", "disabled_by": "user"}


def test_no_serial_anywhere_in_the_download():
    async def registers(_addrs):
        return {"ControlInfo": {"3000": "1"}}

    soc = {"last_accepted_value": 95.0, "last_accepted_at": 1.0}
    coordinator = MagicMock()
    for name in (
        "last_successful_update",
        "last_failed_update",
        "last_datalogger_restart_at",
        "update_interval",
    ):
        setattr(coordinator, name, None)
    coordinator.client.host = "SECRET-host"
    coordinator.client.get_control_parameters = registers
    coordinator._cleaner_state = {
        "SSumInfoList._system.AverageBatteryAverageSOC": soc,
        "Storage_list.SECRET-a.BatterySoc": soc,
        "Storage_list.SECRET.b.BatterySoc": soc,  # a serial may contain a dot
    }
    coordinator.data = {
        "Storage_list": [{"StorageSN": "SECRET-a", "BatterySoc": 95}],
        "PlugInfoList": [{"PlugSN": "SECRET-plug"}],
        "ChargerInfoList": [{"ChargerSN": "SECRET-ev", "StationId": "SECRET-st"}],
        "HotInfoList": [{"HotSN": "SECRET-hot"}],
        "InterverInfoList": [{"InterverSN": "SECRET-inv"}],
        "meterList": [{"SN": "SECRET-meter", "power": 1}],
    }
    entry = types.SimpleNamespace(
        entry_id="x", data={"device_sn": "SECRET-a"}, options={}
    )
    hass = types.SimpleNamespace(
        data={diagnostics.DOMAIN: {"x": {"coordinator": coordinator}}}
    )
    out = asyncio.run(diagnostics.async_get_config_entry_diagnostics(hass, entry))
    assert "SECRET" not in json.dumps(out, default=str)
    assert out["cleaner_state"] == {
        "SSumInfoList._system.AverageBatteryAverageSOC": soc,
        "Storage_list.unit_1.BatterySoc": soc,
        "Storage_list.unit_2.BatterySoc": soc,
    }
    assert out["last_poll"]["Storage_list"][0]["BatterySoc"] == 95


if __name__ == "__main__":
    test_unloaded_entry_does_not_crash()
    test_no_serial_anywhere_in_the_download()
    print("ok")
