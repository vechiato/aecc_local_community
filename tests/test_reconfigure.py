"""Run: python3 tests/test_reconfigure.py (no Home Assistant needed; HA is stubbed)."""

import asyncio
import importlib
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

for name in (
    "homeassistant",
    "homeassistant.config_entries",
    "homeassistant.helpers",
    "homeassistant.helpers.service_info",
    "homeassistant.helpers.service_info.zeroconf",
    "voluptuous",
):
    sys.modules[name] = MagicMock()


class _Flow:
    def __init_subclass__(cls, **kwargs):
        pass

    def async_show_form(self, **kw):
        return {"type": "form", **kw}

    def async_update_reload_and_abort(self, entry, data_updates):
        return {"type": "abort", "data_updates": data_updates}

    configured: set = frozenset()

    def _async_current_ids(self):
        return set(self.configured)

    async def async_set_unique_id(self, uid):
        self.unique_id = uid

    def _abort_if_unique_id_configured(self):
        pass

    def async_abort(self, reason):
        return {"type": "abort", "reason": reason}

    def async_create_entry(self, title, data):
        return {"type": "create_entry", "title": title, "data": data}


sys.modules["homeassistant.config_entries"].ConfigFlow = _Flow
sys.modules["homeassistant.config_entries"].OptionsFlow = object
sys.modules["homeassistant"].config_entries = sys.modules[
    "homeassistant.config_entries"
]
_pkg = types.ModuleType("aecc")
_pkg.__path__ = [
    str(Path(__file__).parents[1] / "custom_components/aecc_local_community")
]
sys.modules["aecc"] = _pkg
flow_mod = importlib.import_module("aecc.config_flow")


def fake_client(reply):
    class Client:
        def __init__(self, host, port):
            pass

        async def fetch_data(self):
            return reply

        async def disconnect(self):
            pass

    flow_mod.AECCDeviceClient = Client


def run(reply, ip="192.168.0.50"):
    fake_client(reply)
    flow = flow_mod.AeccLocalPluginConfigFlow()
    entry = types.SimpleNamespace(
        data={"device_sn": "SN1", "device_ip": "192.168.0.219", "device_port": 8080}
    )
    flow._get_reconfigure_entry = lambda: entry
    return asyncio.run(
        flow.async_step_reconfigure({"device_ip": f" {ip} ", "device_port": 8080})
    )


def test_reconfigure():
    ok = run({"Storage_list": [{"StorageSN": "SN1"}, {"StorageSN": "SN2"}]})
    assert ok["type"] == "abort"
    assert ok["data_updates"] == {
        "host": "192.168.0.50",
        "device_ip": "192.168.0.50",
        "port": 8080,
        "device_port": 8080,
    }
    assert run(None)["errors"] == {"base": "cannot_connect"}
    assert run({"Storage_list": [{"StorageSN": "OTHER"}]})["errors"] == {
        "base": "wrong_device"
    }
    assert (
        run({"PlugInfoList": []})["type"] == "abort"
    )  # no storage list: nothing to cross-check


def add(reply, configured=()):
    fake_client(reply)
    flow = flow_mod.AeccLocalPluginConfigFlow()
    flow.configured = set(configured)
    result = asyncio.run(
        flow.async_step_user({"device_ip": " 192.168.0.50 ", "device_port": 8080})
    )
    return flow, result


def test_add_by_ip():
    units = {"Storage_list": [{"StorageSN": "SN1"}, {"StorageSN": "SN2"}]}
    flow, ok = add(units)
    assert ok["type"] == "create_entry"
    assert flow.unique_id == "SN1"
    # Same keys the zeroconf path stores, so setup and reconfigure work unchanged.
    assert ok["data"] == {
        "host": "192.168.0.50",
        "port": 8080,
        "device_sn": "SN1",
        "device_ip": "192.168.0.50",
        "device_type": 0,
        "device_port": 8080,
        "friendlyName": "SN1",
    }
    assert add(None)[1]["errors"] == {"base": "cannot_connect"}
    assert add({"PlugInfoList": []})[1]["errors"] == {"base": "no_serial"}
    # Either unit already configured (e.g. discovered under SN2): no second entry.
    assert add(units, configured={"SN2"})[1] == {
        "type": "abort",
        "reason": "already_configured",
    }


if __name__ == "__main__":
    test_reconfigure()
    test_add_by_ip()
    print("ok")
