import asyncio
import logging
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .cleaners import (
    CLEANERS,
    DEFAULT_PROFILE,
    CleanerContext,
    fill_missing_soc,
    frame_suspect_reason,
    normalize_backup_power,
)
from .const import (
    DATA_HOLD_SECONDS,
    DEFAULT_POLL_INTERVAL,
    FAILURE_TOLERANCE,
    REG_AI_SMART_CHARGE,
    REG_AI_SMART_DISC,
    REG_CONTROL_TIME1,
    REG_CUSTOM_MODE,
    REG_EMS_ENABLE,
    REG_MAX_SOC,
    REG_MIN_SOC,
    REG_SCHEDULE_MODE,
    REG_SLOTS,
    SLOT_CHARGE_SOC,
    SLOT_DISABLED,
    SLOT_DISCHARGE_SOC,
    SLOT_SCENE_PEAKS,
    SLOT_SCENE_SMART,
    SLOT_SCENE_TROUGHS,
)
from .tcp_client import AECCDeviceClient

_LOGGER = logging.getLogger(__name__)

_SOC_FIELDS = [
    ("SSumInfoList", None, "AverageBatteryAverageSOC"),
    ("Storage_list", "StorageSN", "BatterySoc"),
]

_WRITE_VERIFY_DELAY = 0.5

# Re-sends after an unconfirmed write. The datalogger periodically resets its
# TCP connection, and a write landing in that window comes back unconfirmed
# (~2% of writes, measured upstream in StekkerDeal/aecc-battery-local). Control
# writes are idempotent, so re-sending is safe.
_WRITE_RETRY_ATTEMPTS = 2
_WRITE_RETRY_DELAY = 1.0
# Stop retrying once the connection-failure streak says sustained outage, not a
# reset blip: each retry would sit through the growing reconnect cooldown while
# newer writes queue behind it.
_WRITE_RETRY_OUTAGE_STREAK = 3

# Wi-Fi signal changes slowly and costs a separate command, so re-read it well
# below the poll rate.
_WIFI_RSSI_REFRESH_SECONDS = 60
_TELEMETRY_REFRESH_SECONDS = 30
_SLOTS_REFRESH_SECONDS = 300  # app edits show within 5 min

# Hold a partial Storage_list frame this many polls before accepting it as a
# real change (unit removed/replaced).
_SUSPECT_FRAME_TOLERANCE = 3


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _enabled_slots(params: dict) -> list[tuple[str, list[str]]]:
    """Enabled app-schedule slots as (register, fields)."""
    slots = []
    for reg in REG_SLOTS:
        fields = str(params.get(reg) or params.get(int(reg)) or "").split(",")
        if len(fields) == 11 and fields[0] == "1":
            slots.append((reg, fields))
    return slots


def _find_trough_slot(params: dict) -> tuple[str, list[str]] | None:
    """First enabled Troughs slot of the app schedule."""
    return next(
        (s for s in _enabled_slots(params) if s[1][5] == SLOT_SCENE_TROUGHS), None
    )


def _find_day_slot(params: dict) -> tuple[str, list[str]] | None:
    """The Smart Linkage slot that runs up to the Peaks slot, e.g. 05:01-15:59 before 16:00.

    Its discharge floor is the reserve held for the peak. Times are zero-padded
    HH:MM, so string comparison orders them.
    """
    slots = _enabled_slots(params)
    peak = next((s for s in slots if s[1][5] == SLOT_SCENE_PEAKS), None)
    if peak is None:
        return None
    before = [s for s in slots if s[1][5] == SLOT_SCENE_SMART and s[1][2] <= peak[1][1]]
    return max(before, key=lambda s: s[1][2], default=None)


class AECCDataUpdateCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, host, port, poll_interval: int = DEFAULT_POLL_INTERVAL):
        super().__init__(
            hass,
            _LOGGER,
            name="AECC Device Coordinator",
            update_interval=timedelta(seconds=poll_interval),
        )
        self.client = AECCDeviceClient(host, port)
        self.devices = {}

        # Poll health tracking
        self._consecutive_failures: int = 0
        self._last_good_data: dict | None = None
        self._last_good_time: datetime | None = None
        self.last_failed_update: datetime | None = None
        self.last_failure_reason: str | None = None
        self._cleaner_state: dict = {}
        self._first_poll_at: float | None = (
            None  # monotonic; for the SOC warm-up window
        )
        self._suspect_streak: int = 0
        self.suspect_frames_total: int = 0
        self.last_suspect_reason: str | None = None

        # Control state
        self._commanded_min_soc: int = 10
        self._commanded_max_soc: int = 98
        self._commanded_direction: str = "Idle"
        self.commanded_operating_mode: str | None = None
        self.commanded_charge_power: int = 800
        self.commanded_discharge_power: int = 800
        # Power in the slot the battery is running now. Separate from
        # commanded_*_power, which the passive sliders change without a write.
        self._active_power_w: int = 0

        # Read from device on first setup
        self.initial_min_soc: int | None = None
        self.initial_max_soc: int | None = None

        # Rolling audit trail of control writes (last 20)
        self._write_history: deque[dict[str, Any]] = deque(maxlen=20)
        # Serializes whole write sequences (retries + verify). asyncio locks wake
        # waiters FIFO, so a re-sent payload can never land after a newer command,
        # and a verify can't read back the next command's value.
        self._write_lock = asyncio.Lock()

        # None until the setup probe reads it; stays None on devices without it.
        self.wifi_rssi: int | None = None
        self._last_rssi_refresh: float | None = None
        # Modbus telemetry; None unless the setup probe answered.
        self.telemetry: dict[str, int] | None = None
        self._last_telemetry_refresh: float | None = None
        # Enabled app-schedule slots as (register, fields); None until read.
        self.slots: list[tuple[str, list[str]]] | None = None
        self._last_slots_refresh: float | None = None
        # None unless the vendor-app schedule has a Troughs slot.
        self.trough_charge_soc: int | None = None
        # None unless the schedule has a Smart Linkage slot running up to a Peaks slot.
        self.day_reserve_soc: int | None = None

        self.last_datalogger_restart_at: datetime | None = None
        self.last_datalogger_restart_sent: bool | None = None
        self._pending_writes = 0

    # ── Diagnostic properties ─────────────────────────────────────────────────

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    @property
    def last_successful_update(self) -> datetime | None:
        return self._last_good_time

    @property
    def write_history(self) -> list[dict[str, Any]]:
        return list(self._write_history)

    @property
    def latest_write(self) -> dict[str, Any] | None:
        return self._write_history[-1] if self._write_history else None

    # ── SOC cleaning ──────────────────────────────────────────────────────────

    def _get_wall_power(self, data: dict) -> float | None:
        summary = data.get("SSumInfoList")
        if not isinstance(summary, dict):
            return None
        try:
            charge = float(summary.get("TotalChargePower") or 0)
            discharge = float(summary.get("TotalBatteryOutputPower") or 0)
            return charge + discharge
        except (ValueError, TypeError):
            return None

    def _apply_soc_cleaners(self, data: dict) -> dict:
        now = time.monotonic()
        if self._first_poll_at is None:
            self._first_poll_at = now
        wall_power = self._get_wall_power(data)

        for data_type, sn_key, field in _SOC_FIELDS:
            cleaner = CLEANERS.get(field)
            if cleaner is None:
                continue
            raw_data = data.get(data_type)
            if raw_data is None:
                continue
            items = raw_data if isinstance(raw_data, list) else [raw_data]
            for item in items:
                raw_val = item.get(field)
                if raw_val is None:
                    continue
                try:
                    raw_val = float(raw_val)
                except (ValueError, TypeError):
                    continue

                sn = item.get(sn_key) if sn_key else "_system"
                state_key = f"{data_type}.{sn}.{field}"
                state = self._cleaner_state.get(state_key, {})

                ctx = CleanerContext(
                    key=state_key,
                    raw_value=raw_val,
                    last_accepted_value=state.get("last_accepted_value"),
                    last_accepted_at=state.get("last_accepted_at"),
                    now=now,
                    wall_power_w=wall_power,
                    profile=DEFAULT_PROFILE,
                    seconds_since_first_poll=now - self._first_poll_at,
                    unit_status=_as_int(item.get("StorageStatus")),
                )
                result = cleaner(ctx)
                if result is None:
                    _LOGGER.debug(
                        "SOC cleaner rejected %s=%.1f for %s; holding last accepted=%.1f",
                        field,
                        raw_val,
                        sn,
                        state.get("last_accepted_value", float("nan")),
                    )
                    # Nothing accepted yet (startup warm-up): publish unknown, not the 0.
                    item[field] = state.get("last_accepted_value")
                else:
                    self._cleaner_state[state_key] = {
                        "last_accepted_value": result,
                        "last_accepted_at": now,
                    }
                    item[field] = result

        return data

    # ── Poll ──────────────────────────────────────────────────────────────────

    async def _fetch_with_retry(self) -> dict | None:
        # One retry. The client already backs off and reconnects after a
        # connection error, so reconnecting here too would cost two sockets per
        # failure.
        for attempt in (1, 2):
            data = await self.client.fetch_data()
            if data:
                return dict(data)
            if attempt == 1:
                _LOGGER.warning("No data returned on first attempt, retrying...")
        _LOGGER.error("No data returned after retry")
        return None

    async def _async_update_data(self):
        data = await self._fetch_with_retry()

        if data:
            reason = frame_suspect_reason(data, self._last_good_data)
            if reason:
                self.last_suspect_reason = reason
                if self._suspect_streak < _SUSPECT_FRAME_TOLERANCE:
                    self._suspect_streak += 1
                    self.suspect_frames_total += 1
                    self._consecutive_failures = 0
                    _LOGGER.info(
                        "Holding last good data, suspect frame (%s) %d/%d",
                        reason,
                        self._suspect_streak,
                        _SUSPECT_FRAME_TOLERANCE,
                    )
                    return self._last_good_data
                _LOGGER.warning(
                    "Accepting changed battery list after %d suspect polls: %s",
                    self._suspect_streak,
                    reason,
                )
            self._suspect_streak = 0

            normalize_backup_power(data)
            fill_missing_soc(data, self._last_good_data)
            data = self._apply_soc_cleaners(data)
            self._consecutive_failures = 0
            self._last_good_data = data
            self._last_good_time = dt_util.utcnow()
            self.last_failure_reason = None
            await self._maybe_refresh_wifi_rssi()
            await self._maybe_refresh_telemetry()
            await self._maybe_refresh_slots()
            return data

        self._consecutive_failures += 1
        self.last_failed_update = datetime.now(UTC)
        self.last_failure_reason = "no response from device"

        if (
            self._last_good_data is not None
            and self._consecutive_failures < FAILURE_TOLERANCE
        ):
            _LOGGER.debug(
                "Holding last good data (failure %d/%d)",
                self._consecutive_failures,
                FAILURE_TOLERANCE,
            )
            return self._last_good_data

        if self._last_good_data is not None and self._last_good_time is not None:
            elapsed = (dt_util.utcnow() - self._last_good_time).total_seconds()
            if elapsed < DATA_HOLD_SECONDS:
                _LOGGER.warning(
                    "Failure tolerance exceeded but within hold window (%.0fs); keeping last data",
                    elapsed,
                )
                return self._last_good_data

        # Entities go unavailable, and a failed first refresh makes HA retry setup.
        raise UpdateFailed(
            f"AECC device unreachable after {self._consecutive_failures} consecutive failures"
        )

    # ── Register write helpers ────────────────────────────────────────────────

    async def _verify_write(
        self,
        expected: dict[str, str],
        operation: str,
    ) -> list[dict[str, Any]] | None:
        """Re-read registers after a write and warn on mismatch."""
        try:
            reg_addrs = [int(k) for k in expected if k != REG_CONTROL_TIME1]
            if not reg_addrs:
                return None
            resp = await self.client.get_control_parameters(reg_addrs)
            if resp is None:
                return None
            params = resp.get("ControlInfo") or resp.get("GetParameters") or {}
            if not isinstance(params, dict):
                return None
            results: list[dict[str, Any]] = []
            for reg, expected_val in expected.items():
                if reg == REG_CONTROL_TIME1:
                    _LOGGER.debug(
                        "Write verify %s: reg %s = %r (expected %r, log-only)",
                        operation,
                        reg,
                        params.get(reg) or params.get(int(reg)),
                        expected_val,
                    )
                    results.append(
                        {
                            "register": reg,
                            "expected": expected_val,
                            "actual": params.get(reg),
                            "match": None,
                        }
                    )
                    continue
                actual = params.get(reg) or params.get(int(reg))
                match = (
                    str(actual).strip() == str(expected_val).strip()
                    if actual is not None
                    else None
                )
                if match is False:
                    _LOGGER.warning(
                        "Write verify mismatch for %s: reg %s expected %r, got %r",
                        operation,
                        reg,
                        expected_val,
                        actual,
                    )
                results.append(
                    {
                        "register": reg,
                        "expected": expected_val,
                        "actual": actual,
                        "match": match,
                    }
                )
            return results
        except Exception as e:
            _LOGGER.debug("Write verify for %s failed: %s", operation, e)
            return None

    async def _logged_write(self, payload: dict[str, str], operation: str) -> bool:
        """Send a register write, record it in the audit trail, and verify."""
        entry: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "operation": operation,
            "payload": dict(payload),
            "response_received": False,
            "attempts": 0,
            "verify_result": None,
        }
        self._write_history.append(entry)
        self._pending_writes += 1
        try:
            async with self._write_lock:
                return await self._send_and_verify(entry, payload, operation)
        finally:
            self._pending_writes -= 1

    async def _send_and_verify(
        self, entry: dict[str, Any], payload: dict[str, str], operation: str
    ) -> bool:
        resp = None
        for attempt in range(1, _WRITE_RETRY_ATTEMPTS + 2):
            entry["attempts"] = attempt
            resp = await self.client.set_control_parameters(payload)
            if resp is not None or attempt > _WRITE_RETRY_ATTEMPTS:
                break
            streak = self.client.tcp_manager.consecutive_failures
            if streak >= _WRITE_RETRY_OUTAGE_STREAK:
                _LOGGER.debug(
                    "SET %s unconfirmed, device unreachable (streak %d); not retrying",
                    operation,
                    streak,
                )
                break
            _LOGGER.info(
                "SET %s unconfirmed; re-sending (retry %d of %d)",
                operation,
                attempt,
                _WRITE_RETRY_ATTEMPTS,
            )
            await asyncio.sleep(_WRITE_RETRY_DELAY)

        entry["response_received"] = resp is not None
        if resp is None:
            _LOGGER.warning(
                "SET %s — no response from device after %d attempt(s)",
                operation,
                entry["attempts"],
            )
            return False

        _LOGGER.debug("SET %s response: %s", operation, resp)

        if self._pending_writes > 1:
            # The read-back would describe the queued write, not this one.
            _LOGGER.debug(
                "SET %s: newer write queued, skipping write-back verify", operation
            )
            entry["verify_skipped"] = "superseded"
            return True

        await asyncio.sleep(_WRITE_VERIFY_DELAY)
        entry["verify_result"] = await self._verify_write(payload, operation)

        if entry["verify_result"] and any(
            item.get("match") is False for item in entry["verify_result"]
        ):
            _LOGGER.warning("SET %s failed write-back verification", operation)
            return False

        return True

    @property
    def has_app_schedule(self) -> bool:
        """The vendor-app schedule has a slot HA can tune; manual control would overwrite it."""
        return self.trough_charge_soc is not None or self.day_reserve_soc is not None

    # ── Control API ───────────────────────────────────────────────────────────

    def _slot_for(self, direction: str, power_w: int) -> str:
        """Register 3003 slot for a command, carrying the commanded SOC limits.

        The battery enforces the limits inside the active slot, not registers
        3023/3024, so a limit change during a command must re-send the slot.
        """
        charge_soc = self._commanded_max_soc
        discharge_soc = self._commanded_min_soc
        if direction == "Idle" or power_w == 0:
            return f"0,00:00,00:00,0,0,0,0,0,0,{charge_soc},{discharge_soc}"
        has_storage = bool(self.data and self.data.get("Storage_list"))
        field7 = 5 if has_storage else 4
        reg_power = -power_w if direction == "Charge" else power_w
        return (
            f"1,00:00,23:59,{reg_power},0,6,{field7},0,0,{charge_soc},{discharge_soc}"
        )

    def _active_slot_payload(self) -> dict[str, str]:
        """The slot to re-send with a limit write, only while Charge/Discharge runs."""
        if (
            self._commanded_direction in ("Charge", "Discharge")
            and self._active_power_w > 0
        ):
            return {
                REG_CONTROL_TIME1: self._slot_for(
                    self._commanded_direction, self._active_power_w
                )
            }
        return {}

    async def _set_soc_limit(self, register: str, value: int, name: str) -> bool:
        payload = {register: str(value), **self._active_slot_payload()}
        suffix = "+slot" if REG_CONTROL_TIME1 in payload else ""
        return await self._logged_write(payload, f"{name}({value}%){suffix}")

    async def async_set_min_soc(self, value: int) -> bool:
        self._commanded_min_soc = value
        return await self._set_soc_limit(REG_MIN_SOC, value, "min_soc")

    async def async_set_max_soc(self, value: int) -> bool:
        self._commanded_max_soc = value
        return await self._set_soc_limit(REG_MAX_SOC, value, "max_soc")

    async def async_set_battery_control(self, direction: str, power_w: int) -> bool:
        slot1 = self._slot_for(direction, power_w)

        payload = {
            REG_EMS_ENABLE: "1",
            REG_SCHEDULE_MODE: "6",
            REG_AI_SMART_CHARGE: "0",
            REG_AI_SMART_DISC: "0",
            REG_CUSTOM_MODE: "1",
            REG_CONTROL_TIME1: slot1,
        }

        _LOGGER.info(
            "SET battery_control direction=%s power=%dW -> 3003=%r",
            direction,
            power_w,
            slot1,
        )

        success = await self._logged_write(
            payload, f"battery_control({direction}, {power_w}W)"
        )
        if success:
            self._commanded_direction = direction
            self._active_power_w = 0 if direction == "Idle" else power_w
            if direction == "Charge" and power_w > 0:
                self.commanded_charge_power = power_w
            elif direction == "Discharge" and power_w > 0:
                self.commanded_discharge_power = power_w
        return success

    async def async_restore_self_consumption(self) -> bool:
        """Return battery to AI self-consumption mode (schedule-3 pattern)."""
        clear_payload = {REG_CONTROL_TIME1: SLOT_DISABLED, REG_CUSTOM_MODE: "0"}
        restore_payload = {
            REG_EMS_ENABLE: "1",
            REG_SCHEDULE_MODE: "3",
            REG_AI_SMART_CHARGE: "0",
            REG_AI_SMART_DISC: "1",
            REG_CUSTOM_MODE: "0",
            REG_CONTROL_TIME1: SLOT_DISABLED,
        }

        for attempt in range(1, 4):
            await self._logged_write(
                clear_payload, f"self_consumption(clear #{attempt})"
            )
            await asyncio.sleep(0.75)
            ok = await self._logged_write(
                restore_payload, f"self_consumption(restore #{attempt})"
            )
            if ok:
                self._commanded_direction = "Idle"
                self._active_power_w = 0
                self.commanded_operating_mode = "Self-Gen/Zero Export"
                return True
            if attempt < 3:
                _LOGGER.warning(
                    "Self-consumption restore attempt %d failed; retrying", attempt
                )
                await asyncio.sleep(2)

        return False

    async def async_restart_datalogger(self) -> bool:
        sent = await self.client.restart_datalogger()
        self.last_datalogger_restart_at = datetime.now(UTC)
        self.last_datalogger_restart_sent = sent
        if sent:
            _LOGGER.warning(
                "Datalogger restart sent; the device will be unreachable briefly while it reboots"
            )
        else:
            _LOGGER.error("Datalogger restart could not be sent")
        return sent

    async def async_probe_wifi_rssi(self) -> None:
        """Read the Wi-Fi signal once at setup; refreshes run only if this works."""
        self.wifi_rssi = await self.client.get_wifi_rssi()
        self._last_rssi_refresh = time.monotonic()
        if self.wifi_rssi is None:
            _LOGGER.debug("Wi-Fi signal not reported by this device; no sensor created")

    async def _maybe_refresh_wifi_rssi(self) -> None:
        # Devices that didn't answer the setup probe never pay for the command.
        if self.wifi_rssi is None or self._last_rssi_refresh is None:
            return
        now = time.monotonic()
        if now - self._last_rssi_refresh < _WIFI_RSSI_REFRESH_SECONDS:
            return
        self._last_rssi_refresh = now
        rssi = await self.client.get_wifi_rssi()
        if rssi is not None:  # a failed read keeps the last value
            self.wifi_rssi = rssi

    async def async_probe_telemetry(self) -> None:
        """Read the Modbus telemetry once at setup; refreshes run only if this works."""
        self.telemetry = await self.client.get_telemetry()
        self._last_telemetry_refresh = time.monotonic()
        if self.telemetry is None:
            _LOGGER.debug(
                "Modbus telemetry not answered by this device; no entities created"
            )

    async def _maybe_refresh_telemetry(self) -> None:
        if self.telemetry is None or self._last_telemetry_refresh is None:
            return
        now = time.monotonic()
        if now - self._last_telemetry_refresh < _TELEMETRY_REFRESH_SECONDS:
            return
        self._last_telemetry_refresh = now
        telemetry = await self.client.get_telemetry()
        if telemetry is not None:  # a failed read keeps the last values
            self.telemetry = telemetry

    async def _maybe_refresh_slots(self) -> None:
        # Devices whose startup read had no slots never pay for the command.
        if self.slots is None or self._last_slots_refresh is None:
            return
        now = time.monotonic()
        if now - self._last_slots_refresh < _SLOTS_REFRESH_SECONDS:
            return
        self._last_slots_refresh = now
        resp = await self.client.get_control_parameters([int(r) for r in REG_SLOTS])
        params = (resp or {}).get("ControlInfo") or (resp or {}).get("GetParameters")
        if isinstance(params, dict) and params:  # a failed read keeps the last
            self.slots = _enabled_slots(params)

    async def _set_slot_soc(self, find_slot, field: int, soc: int, name: str) -> bool:
        """Change one SoC field of one app-schedule slot.

        The slots are re-read first so app edits to times or power are kept.
        """
        resp = await self.client.get_control_parameters([int(r) for r in REG_SLOTS])
        slot = find_slot(
            (resp or {}).get("ControlInfo") or (resp or {}).get("GetParameters") or {}
        )
        if slot is None:
            _LOGGER.warning(
                "No matching slot in the app schedule; %s not changed", name
            )
            return False
        reg, fields = slot
        fields[field] = str(soc)
        return await self._logged_write({reg: ",".join(fields)}, f"{name}({soc}%)")

    async def async_set_trough_charge_soc(self, soc: int) -> bool:
        """Change only the charge target of the app schedule's Troughs slot."""
        success = await self._set_slot_soc(
            _find_trough_slot, SLOT_CHARGE_SOC, soc, "trough_charge_soc"
        )
        if success:
            self.trough_charge_soc = soc
        return success

    async def async_set_day_reserve_soc(self, soc: int) -> bool:
        """Change only the discharge floor of the slot running up to the peak."""
        success = await self._set_slot_soc(
            _find_day_slot, SLOT_DISCHARGE_SOC, soc, "day_reserve_soc"
        )
        if success:
            self.day_reserve_soc = soc
        return success

    async def async_read_initial_state(self) -> None:
        """Read Min/Max SOC from device on startup so sliders reflect actual state."""
        resp = await self.client.get_control_parameters(
            [int(REG_MIN_SOC), int(REG_MAX_SOC), *(int(r) for r in REG_SLOTS)]
        )
        if resp is None:
            _LOGGER.debug("Initial state read: no response (device may not support it)")
            return

        params = (
            resp.get("ControlInfo")
            or resp.get("GetParameters")
            or resp.get("Parameters")
            or {}
        )
        if not isinstance(params, dict):
            return

        def _int(key: str) -> int | None:
            val = params.get(key) or params.get(int(key))
            if val is None:
                return None
            try:
                return int(val)
            except (TypeError, ValueError):
                return None

        min_soc = _int(REG_MIN_SOC)
        max_soc = _int(REG_MAX_SOC)

        if min_soc is not None:
            self.initial_min_soc = min_soc
            self._commanded_min_soc = min_soc
            _LOGGER.info("Read initial min SOC: %d%%", min_soc)

        if max_soc is not None:
            self.initial_max_soc = max_soc
            self._commanded_max_soc = max_soc
            _LOGGER.info("Read initial max SOC: %d%%", max_soc)

        if any(params.get(r) or params.get(int(r)) for r in REG_SLOTS):
            self.slots = _enabled_slots(params)
            self._last_slots_refresh = time.monotonic()

        trough = _find_trough_slot(params)
        if trough is not None:
            self.trough_charge_soc = int(trough[1][SLOT_CHARGE_SOC])
            _LOGGER.info(
                "Read app Troughs slot %s, charge target %d%%",
                trough[0],
                self.trough_charge_soc,
            )
        day = _find_day_slot(params)
        if day is not None:
            self.day_reserve_soc = int(day[1][SLOT_DISCHARGE_SOC])
            _LOGGER.info(
                "Read app pre-peak slot %s, day reserve %d%%",
                day[0],
                self.day_reserve_soc,
            )
