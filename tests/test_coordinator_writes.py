"""Run: python3 tests/test_coordinator_writes.py (no Home Assistant needed; HA is stubbed)."""

import asyncio
import importlib
import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Minimal HA stubs, just enough to import the coordinator.
for name in (
    "homeassistant",
    "homeassistant.util",
    "homeassistant.helpers",
    "homeassistant.util.dt",
    "homeassistant.helpers.update_coordinator",
):
    sys.modules[name] = types.ModuleType(name)
sys.modules["homeassistant.util"].dt = sys.modules["homeassistant.util.dt"]


class _Coordinator:
    def __init__(self, *args, **kwargs):
        self.data = None


sys.modules[
    "homeassistant.helpers.update_coordinator"
].DataUpdateCoordinator = _Coordinator
UpdateFailed = sys.modules["homeassistant.helpers.update_coordinator"].UpdateFailed = (
    type("UpdateFailed", (Exception,), {})
)
_pkg = types.ModuleType("aecc")
_pkg.__path__ = [
    str(Path(__file__).parents[1] / "custom_components/aecc_local_community")
]
sys.modules["aecc"] = _pkg
coordinator = importlib.import_module("aecc.coordinator")
const = importlib.import_module("aecc.const")
coordinator._WRITE_VERIFY_DELAY = 0
coordinator._WRITE_RETRY_DELAY = 0


class FakeClient:
    def __init__(self, drop=0, streak=0, delay=0.0):
        self.writes = []
        self.drop = drop  # how many sends come back unconfirmed first
        self.delay = delay
        self.tcp_manager = types.SimpleNamespace(consecutive_failures=streak)

    async def set_control_parameters(self, payload):
        self.writes.append(dict(payload))
        await asyncio.sleep(self.delay)
        if self.drop:
            self.drop -= 1
            return None
        return {"ok": 1}

    async def get_control_parameters(self, regs):
        last = self.writes[-1]
        return {"ControlInfo": {r: last.get(r) for r in last}}


def make(**client_kwargs):
    c = coordinator.AECCDataUpdateCoordinator(None, "h", 1)
    c.client = FakeClient(**client_kwargs)
    return c


async def test_limit_change_during_charge_resends_slot():
    c = make()
    assert await c.async_set_battery_control("Charge", 600)
    c.commanded_charge_power = 300  # passive slider moved; must not reach the device
    assert await c.async_set_max_soc(90)
    last = c.client.writes[-1]
    assert last[const.REG_MAX_SOC] == "90"
    assert last[const.REG_CONTROL_TIME1] == "1,00:00,23:59,-600,0,6,4,0,0,90,10", last


async def test_limit_change_during_discharge_carries_new_floor():
    c = make()
    assert await c.async_set_battery_control("Discharge", 500)
    assert await c.async_set_min_soc(25)
    assert (
        c.client.writes[-1][const.REG_CONTROL_TIME1]
        == "1,00:00,23:59,500,0,6,4,0,0,98,25"
    )


async def test_no_slot_when_not_under_manual_control():
    c = make()
    assert await c.async_set_min_soc(20)  # startup / Self-Gen: AI owns the slot
    assert const.REG_CONTROL_TIME1 not in c.client.writes[-1]
    assert await c.async_set_battery_control("Idle", 0)
    assert await c.async_set_max_soc(95)
    assert const.REG_CONTROL_TIME1 not in c.client.writes[-1]
    assert await c.async_set_battery_control("Charge", 600)
    assert await c.async_restore_self_consumption()
    assert await c.async_set_max_soc(80)
    assert const.REG_CONTROL_TIME1 not in c.client.writes[-1]


async def test_unconfirmed_write_is_resent():
    c = make(drop=1)
    assert await c.async_set_min_soc(20)
    assert len(c.client.writes) == 2
    assert (
        c.write_history[-1]["attempts"] == 2
        and c.write_history[-1]["response_received"]
    )


async def test_gives_up_after_two_retries():
    c = make(drop=5)
    assert not await c.async_set_min_soc(20)
    assert len(c.client.writes) == 3
    assert c.write_history[-1]["attempts"] == 3


async def test_no_retry_during_outage():
    c = make(drop=5, streak=3)
    assert not await c.async_set_min_soc(20)
    assert len(c.client.writes) == 1


async def test_writes_serialize_and_superseded_verify_is_skipped():
    c = make(drop=1, delay=0.01)
    await asyncio.gather(c.async_set_min_soc(20), c.async_set_min_soc(30))
    # First write's retry landed before the second write: last value wins.
    assert [w[const.REG_MIN_SOC] for w in c.client.writes] == ["20", "20", "30"]
    first, second = c.write_history[-2:]
    assert first["verify_skipped"] == "superseded" and first["verify_result"] is None
    assert "verify_skipped" not in second and second["verify_result"]


class RssiClient:
    def __init__(self, values):
        self.values = list(values)
        self.calls = 0

    async def get_wifi_rssi(self):
        self.calls += 1
        return self.values.pop(0)


async def test_wifi_rssi_not_refreshed_when_unsupported():
    c = make()
    c.client = RssiClient([None])
    await c.async_probe_wifi_rssi()
    c._last_rssi_refresh -= 120
    await c._maybe_refresh_wifi_rssi()
    assert c.wifi_rssi is None and c.client.calls == 1


async def test_wifi_rssi_refresh_throttled_and_keeps_last_on_failure():
    c = make()
    c.client = RssiClient([-60, -55, None])
    await c.async_probe_wifi_rssi()
    await c._maybe_refresh_wifi_rssi()  # within 60s: skipped
    assert c.client.calls == 1
    c._last_rssi_refresh -= 61
    await c._maybe_refresh_wifi_rssi()
    assert c.wifi_rssi == -55
    c._last_rssi_refresh -= 61
    await c._maybe_refresh_wifi_rssi()  # failed read keeps the last value
    assert c.wifi_rssi == -55 and c.client.calls == 3


class ScheduleClient(FakeClient):
    """Device holding the vendor-app schedule from a real PS240 dump."""

    def __init__(self):
        super().__init__()
        self.regs = {
            "3003": "1,00:00,01:59,0,1600,3,0,0,0,10,10",
            "3004": "1,02:00,05:00,0,2000,1,0,0,0,100,10",
            "3005": "1,05:01,15:59,0,1600,3,0,0,0,10,50",
            "3006": "1,16:00,19:00,0,1600,0,0,0,0,99,10",
            "3007": "1,19:01,23:59,0,1600,3,0,0,0,10,10",
            "3008": "0,00:00,00:00,0,0,0,0,0,0,100,10",
        }

    async def set_control_parameters(self, payload):
        self.regs.update(payload)
        return await super().set_control_parameters(payload)

    async def get_control_parameters(self, regs):
        return {"ControlInfo": dict(self.regs)}


async def test_trough_target_edits_only_charge_soc_of_trough_slot():
    c = make()
    c.client = ScheduleClient()
    await c.async_read_initial_state()
    assert c.trough_charge_soc == 100
    assert await c.async_set_trough_charge_soc(70)
    assert c.client.writes == [{"3004": "1,02:00,05:00,0,2000,1,0,0,0,70,10"}]
    assert c.trough_charge_soc == 70


async def test_day_reserve_edits_discharge_floor_of_pre_peak_slot():
    c = make()
    c.client = ScheduleClient()
    await c.async_read_initial_state()
    assert c.day_reserve_soc == 50
    assert await c.async_set_day_reserve_soc(30)
    # 05:01-15:59 runs up to the 16:00 Peaks slot; 00:00-01:59 and 19:01 are left alone.
    assert c.client.writes == [{"3005": "1,05:01,15:59,0,1600,3,0,0,0,10,30"}]


async def test_day_reserve_absent_without_peaks_slot():
    c = make()
    c.client = ScheduleClient()
    del c.client.regs["3006"]
    await c.async_read_initial_state()
    assert c.day_reserve_soc is None
    assert not await c.async_set_day_reserve_soc(30)


async def test_trough_target_refuses_without_trough_slot():
    c = make()
    c.client = ScheduleClient()
    c.client.regs["3004"] = "0,00:00,00:00,0,0,0,0,0,0,100,10"
    await c.async_read_initial_state()
    assert c.trough_charge_soc is None
    assert not await c.async_set_trough_charge_soc(70)
    assert c.client.writes == []


async def test_has_app_schedule_follows_schedule_slots():
    c = make()
    c.client = ScheduleClient()
    await c.async_read_initial_state()
    assert c.has_app_schedule
    c = make()
    c.client = ScheduleClient()
    for reg in ("3004", "3005", "3006"):
        c.client.regs[reg] = "0,00:00,00:00,0,0,0,0,0,0,100,10"
    await c.async_read_initial_state()
    assert (
        not c.has_app_schedule
    )  # only Smart slots left: manual control stays available


async def test_telemetry_refresh_keeps_last_values_on_failure():
    c = make()
    answers = [{"fault": 0}, None]

    async def get_telemetry():
        return answers.pop(0)

    c.client.get_telemetry = get_telemetry
    await c.async_probe_telemetry()
    assert c.telemetry == {"fault": 0}
    c._last_telemetry_refresh -= coordinator._TELEMETRY_REFRESH_SECONDS
    await c._maybe_refresh_telemetry()
    assert c.telemetry == {"fault": 0} and not answers  # read failed, value kept
    c = make()

    async def none():
        return None

    c.client.get_telemetry = none
    await c.async_probe_telemetry()
    await c._maybe_refresh_telemetry()
    assert c.telemetry is None  # no answer at setup: never polled again


async def test_unreachable_device_raises_update_failed():
    c = make()

    async def no_reply():
        return None

    c.client.fetch_data = no_reply
    # First refresh with nothing to hold: HA must see a failure and retry setup.
    try:
        await c._async_update_data()
        raise AssertionError("expected UpdateFailed")
    except UpdateFailed:
        pass

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    c._last_good_data, c._last_good_time = {"held": 1}, t0
    c._consecutive_failures = const.FAILURE_TOLERANCE
    coordinator.dt_util.utcnow = lambda: t0 + timedelta(seconds=10)
    assert await c._async_update_data() == {"held": 1}  # inside the hold window
    coordinator.dt_util.utcnow = lambda: (
        t0 + timedelta(seconds=const.DATA_HOLD_SECONDS + 1)
    )
    try:
        await c._async_update_data()
        raise AssertionError("expected UpdateFailed after the hold window")
    except UpdateFailed:
        pass


async def test_backup_power_scaled_once_per_poll():
    c = make()
    frames = [
        {
            "SSumInfoList": {"TotalBackUpPower": 183.2},
            "Storage_list": [{"StorageSN": "A", "OffGridLoadPower": 1832}],
        },
        {"SSumInfoList": {"TotalBackUpPower": 0}, "Storage_list": []},  # held
        None,  # failed poll, and its retry: held
        None,
    ]

    async def fetch():
        return frames.pop(0)

    c.client.fetch_data = fetch
    for _ in range(3):
        data = await c._async_update_data()
        assert data["SSumInfoList"]["TotalBackUpPower"] == 1832
    assert not frames


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            asyncio.run(fn())
    print("ok")
