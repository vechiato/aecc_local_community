"""Run: python3 tests/test_battery_power.py (no Home Assistant needed; HA is mocked)."""

import importlib
import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

for name in (
    "homeassistant",
    "homeassistant.components",
    "homeassistant.components.sensor",
    "homeassistant.helpers",
    "homeassistant.helpers.entity_registry",
    "homeassistant.helpers.entity",
    "homeassistant.helpers.update_coordinator",
    "homeassistant.helpers.restore_state",
    "homeassistant.core",
    "homeassistant.util",
    "homeassistant.const",
):
    sys.modules[name] = MagicMock()
# Entity base classes must be real classes to subclass.
sys.modules["homeassistant.components.sensor"].SensorEntity = type(
    "SensorEntity", (), {}
)
sys.modules["homeassistant.helpers.update_coordinator"].CoordinatorEntity = type(
    "CoordinatorEntity", (), {}
)
sys.modules["homeassistant.helpers.restore_state"].RestoreEntity = type(
    "RestoreEntity", (), {}
)
sys.modules["homeassistant.core"].callback = lambda f: f
_pkg = types.ModuleType("aecc")
_pkg.__path__ = [
    str(Path(__file__).parents[1] / "custom_components/aecc_local_community")
]
sys.modules["aecc"] = _pkg
sensor = importlib.import_module("aecc.sensor")


def test_battery_power_from_energy_balance():
    # Real PS240 poll: PV 217 W, 392 W out of the grid socket -> discharging 175 W.
    summary = {
        "TotalPVPower": 217,
        "TotalGridOutputPower": 392,
        "TotalBackUpPower": 0,
        "TotalBatteryOutputPower": 258,
        "TotalChargePower": 0,
    }
    assert sensor.battery_power_w(summary) == -175.0
    # Grid charging: the grid socket runs backwards.
    assert (
        sensor.battery_power_w({"TotalPVPower": 0, "TotalGridOutputPower": -2000})
        == 2000.0
    )
    # Backup load is a way out too, not charge.
    assert (
        sensor.battery_power_w(
            {"TotalPVPower": 500, "TotalGridOutputPower": 0, "TotalBackUpPower": 300}
        )
        == 200.0
    )
    assert sensor.battery_power_w({"TotalPVPower": 500}) is None
    assert sensor.battery_power_w(None) is None

    # Real readings from a PS240 (Dec 3): idle by day, grid charging, peak.
    day = {
        "TotalPVPower": 12.6,
        "TotalGridOutputPower": 0,
        "TotalBatteryOutputPower": 27.6,
    }
    assert sensor.system_losses_w(day) == 40.2
    charging = {"TotalGridOutputPower": -1021.9, "TotalChargePower": 951.6}
    assert sensor.system_losses_w(charging) == 70.3
    peak = {
        "TotalGridOutputPower": 412.4,
        "TotalChargePower": 2.7,
        "TotalBatteryOutputPower": 467.2,
    }
    assert sensor.system_losses_w(peak) == 52.1
    assert sensor.system_losses_w({"TotalPVPower": 500}) is None


def test_energy_not_integrated_across_outage():
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    e = sensor.AECCEnergySensor.__new__(sensor.AECCEnergySensor)
    e._data_type, e._api_path, e._sn = "SSumInfoList", "TotalPVPower", None
    e._energy_kwh, e._last_update = 0.0, t0
    e.async_write_ha_state = lambda: None
    e.coordinator = types.SimpleNamespace(
        data={"SSumInfoList": {"TotalPVPower": 2000}}, last_update_success=True
    )

    def poll(minutes, ok=True):
        e.coordinator.last_update_success = ok
        sensor.dt_util.utcnow = lambda: t0 + timedelta(minutes=minutes)
        e._handle_coordinator_update()

    poll(3)
    assert round(e._energy_kwh, 3) == 0.1  # 2 kW for 3 min
    poll(4, ok=False)  # device gone
    poll(34)  # back after 30 min: re-baseline only
    assert round(e._energy_kwh, 3) == 0.1
    poll(37)
    assert round(e._energy_kwh, 3) == 0.2


def test_describe_schedule():
    # A PS240 day plan: charge overnight, hold a reserve, discharge at the peak.
    raw = {
        "3005": "1,16:00,18:59,0,0,0,5,0,0,100,60",
        "3003": "1,01:30,04:59,0,1600,1,0,0,0,97,10",
        "3004": "1,05:01,15:59,0,0,3,5,0,0,100,90",
        "3006": "1,22:00,00:59,0,0,7,5,0,0,100,10",  # crosses midnight
    }
    slots = [(reg, fields.split(",")) for reg, fields in raw.items()]
    state, attrs = sensor.describe_schedule(slots, "17:30")
    assert state == "Peaks 16:00-18:59 -> 60%"
    assert attrs["active_discharge_soc"] == 60
    assert [r["start"] for r in attrs["slots"]] == ["01:30", "05:01", "16:00", "22:00"]
    assert attrs["slots"][0]["charge_soc"] == 97
    assert attrs["slots"][0]["max_grid_draw_w"] == 1600
    assert sensor.describe_schedule(slots, "02:00")[0] == "Troughs 01:30-04:59 -> 97%"
    assert sensor.describe_schedule(slots, "15:59")[0].startswith("Smart Linkage")
    assert sensor.describe_schedule(slots, "00:30")[0] == "Scene 7 22:00-00:59 -> 10%"
    state, attrs = sensor.describe_schedule(slots, "05:00")
    assert state == "No slot" and "active_discharge_soc" not in attrs
    assert sensor.describe_schedule([], "12:00") == ("No slot", {"slots": []})


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ok")
