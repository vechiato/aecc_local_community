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
cleaners = importlib.import_module("aecc.cleaners")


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


def _shown(data, data_type, path, unit="W"):
    raw = data.get(data_type) or {}
    s = sensor.AECCSensor.__new__(sensor.AECCSensor)
    s.coordinator = types.SimpleNamespace(data=data)
    s._item = raw[0] if isinstance(raw, list) else raw
    s._data_type, s._path, s._unit = data_type, path, unit
    return s


def test_power_scaling():
    # Real captures from the StekkerDeal/aecc-battery-homey fixtures (MIT).
    # JET GreenARK Pro: an 1832 W heater on the backup socket, fed by the grid.
    jet = {
        "Storage_list": [
            {
                "StorageSN": "A",
                "AcChargingPower": 90,
                "AcInActivePower": -18410,
                "OffGridLoadPower": 1832,
            }
        ],
        "SSumInfoList": {
            "TotalPVPower": 0,
            "TotalGridOutputPower": -1841,
            "TotalBackUpPower": 183.2,
            "TotalBatteryOutputPower": 0,
            "TotalChargePower": 0,
        },
    }
    cleaners.normalize_backup_power(jet)
    assert _shown(jet, "SSumInfoList", "TotalBackUpPower").native_value == 1832
    assert _shown(jet, "Storage_list", "OffGridLoadPower").native_value == 1832
    assert _shown(jet, "Storage_list", "AcInActivePower").native_value == -1841
    assert _shown(jet, "Storage_list", "AcChargingPower").native_value == 9
    assert sensor.battery_power_w(jet["SSumInfoList"]) == 9
    assert sensor.system_losses_w(jet["SSumInfoList"]) == 9

    # Sunpura S2400: two strings adding up to TotalPVPower 190.
    pv = {"Storage_list": [{"StorageSN": "A", "Pv1Power": 88, "Pv2Power": 102}]}
    assert _shown(pv, "Storage_list", "Pv1Power").native_value == 88
    assert _shown(pv, "Storage_list", "Pv2Power").native_value == 102

    # Vendor doc only, no capture: 0.1 W.
    plug = {"PlugInfoList": [{"PlugSN": "P", "PlugActvePower": 2000}]}
    assert _shown(plug, "PlugInfoList", "PlugActvePower").native_value == 200


def test_backup_power_unit_follows_firmware():
    def watts(total, *offgrid):
        data = {
            "SSumInfoList": {"TotalBackUpPower": total},
            "Storage_list": [
                {"StorageSN": str(i), "OffGridLoadPower": w}
                for i, w in enumerate(offgrid)
            ],
        }
        cleaners.normalize_backup_power(data)
        return data["SSumInfoList"]["TotalBackUpPower"]

    assert watts(35.4, 354) == 354  # TSUN MAU5000, firmware 1.4.9.9.9.4.3
    assert watts(1388, 1388) == 1388  # firmware reporting plain watts
    assert watts(100, 600, 400) == 1000  # two units
    assert watts(183.2, 0) == 1832  # no per-unit figure: documented 10 W
    assert watts(0, 0) == 0
    cleaners.normalize_backup_power({"DataUnavailable": True})  # no summary


def test_backup_load_passed_through_from_grid():
    # Real PS240 pair, a heat gun on unit 2's backup socket with the grid up: the
    # house meter rose by ~1 kW, TotalGridOutputPower didn't, the cells were idle.
    ps240 = {
        "SSumInfoList": {
            "TotalPVPower": 56,
            "TotalGridOutputPower": 30,
            "TotalBackUpPower": 106.2,
            "TotalBatteryOutputPower": 3,
            "TotalChargePower": 0,
        },
        "Storage_list": [
            {"StorageSN": "A", "OffGridLoadPower": 0},
            {"StorageSN": "B", "OffGridLoadPower": 1062},
        ],
    }
    cleaners.normalize_backup_power(ps240)
    summary = ps240["SSumInfoList"]
    assert summary["TotalBackUpPower"] == 1062
    assert sensor.battery_power_w(summary) == 26
    assert sensor.system_losses_w(summary) == 29  # its usual idle draw

    # Same pair and load at peak time, both units discharging: the meter stayed
    # at 0 and the cells rose by the load, so it stays in the balance.
    peak = {
        "TotalPVPower": 0,
        "TotalGridOutputPower": 510,
        "TotalBackUpPower": 1110,
        "TotalBatteryOutputPower": 1794,
        "TotalChargePower": 0,
    }
    assert sensor.battery_power_w(peak) == -1620
    assert sensor.system_losses_w(peak) == 174


def test_missing_summary_is_unavailable():
    sensor.CoordinatorEntity.available = True
    ok = {"SSumInfoList": {"TotalPVPower": 0}}
    assert _shown(ok, "SSumInfoList", "TotalPVPower").available
    for data in ({"DataUnavailable": True, "Storage_list": []}, None):
        s = _shown(ok, "SSumInfoList", "TotalPVPower")
        s.coordinator.data = data
        assert not s.available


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


def test_grid_charge_energy_is_per_unit():
    # The per-unit cell figure stays 0 on a PS240 while it charges from the grid.
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    _, data_type, path, _ = next(
        d for d in sensor.ENERGY_SENSOR_DEFS if d[0] == "grid_charge_energy"
    )
    units = [
        {"StorageSN": "A", "AcChargingPower": 6000, "BatteryChargingPower": 0},
        {"StorageSN": "B", "AcChargingPower": 0, "BatteryChargingPower": 0},
    ]
    for sn, kwh in (("A", 0.6), ("B", 0)):
        e = sensor.AECCEnergySensor.__new__(sensor.AECCEnergySensor)
        e._data_type, e._api_path, e._sn = data_type, path, sn
        e._energy_kwh, e._last_update = 0.0, t0
        e.async_write_ha_state = lambda: None
        e.coordinator = types.SimpleNamespace(
            data={"Storage_list": units}, last_update_success=True
        )
        sensor.dt_util.utcnow = lambda: t0 + timedelta(hours=1)
        e._handle_coordinator_update()
        assert round(e._energy_kwh, 3) == kwh  # 600 W for an hour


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
