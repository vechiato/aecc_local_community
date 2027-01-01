import contextlib
import logging

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    SLOT_CHARGE_SOC,
    SLOT_DISCHARGE_SOC,
    SLOT_MAX_GRID_DRAW,
    SLOT_SCENE_PEAKS,
    SLOT_SCENE_SMART,
    SLOT_SCENE_TROUGHS,
)

_LOGGER = logging.getLogger(__name__)

_UNIT_TO_DEVICE_CLASS = {
    UnitOfPower.WATT: SensorDeviceClass.POWER,
    PERCENTAGE: SensorDeviceClass.BATTERY,
    UnitOfTemperature.CELSIUS: SensorDeviceClass.TEMPERATURE,
}

SN_KEYS = ("PlugSN", "ChargerSN", "HotSN", "StorageSN")

SENSOR_MAP = {
    "SSumInfoList": {
        "control_enable_status": ("ControlEnableStatus", None),
        "total_active_power": ("MeterTotalActivePower", UnitOfPower.WATT),
        "pv_power": ("TotalPVPower", UnitOfPower.WATT),
        "pv_charge_power": ("TotalPVChargePower", UnitOfPower.WATT),
        "ac_charge_power": ("TotalACChargePower", UnitOfPower.WATT),
        "smart_load_power": ("TotalSmartLoadElectricalPower", UnitOfPower.WATT),
        "avg_battery_soc": ("AverageBatteryAverageSOC", PERCENTAGE),
        "battery_output_power": ("TotalBatteryOutputPower", UnitOfPower.WATT),
        "grid_output_power": ("TotalGridOutputPower", UnitOfPower.WATT),
        "backup_power": ("TotalBackUpPower", UnitOfPower.WATT),
        "total_charge_power": ("TotalChargePower", UnitOfPower.WATT),
    },
    "Storage_list": {
        "status": ("StorageStatus", None),
        "pv_charging_power": ("PvChargingPower", UnitOfPower.WATT),
        "ac_charging_power": ("AcChargingPower", UnitOfPower.WATT),
        "battery_soc": ("BatterySoc", PERCENTAGE),
        "battery_discharging_power": ("BatteryDischargingPower", UnitOfPower.WATT),
        "ac_in_active_power": ("AcInActivePower", UnitOfPower.WATT),
        "off_grid_load_power": ("OffGridLoadPower", UnitOfPower.WATT),
        "battery_charging_power": ("BatteryChargingPower", UnitOfPower.WATT),
        "pv_string_count": ("PvStringCount", None),
        "pv1_power": ("Pv1Power", UnitOfPower.WATT),
        "pv2_power": ("Pv2Power", UnitOfPower.WATT),
        "pv3_power": ("Pv3Power", UnitOfPower.WATT),
        "pv4_power": ("Pv4Power", UnitOfPower.WATT),
    },
    "PlugInfoList": {
        "active_power": ("PlugActvePower", UnitOfPower.WATT),
    },
    "ChargerInfoList": {
        "connector_1_status": ("Connector1Status", None),
        "connector_1_power": ("Connector1Power", UnitOfPower.WATT),
        "connector_2_status": ("Connector2Status", None),
        "connector_2_power": ("Connector2Power", UnitOfPower.WATT),
    },
    "HotInfoList": {
        "active_power": ("HotActvePower", UnitOfPower.WATT),
        "max_power": ("HotActvePowerMAX", UnitOfPower.WATT),
        "temperature": ("HotTEMP", UnitOfTemperature.CELSIUS),
        "max_temperature": ("HotTEMPMAX", UnitOfTemperature.CELSIUS),
    },
}

# Raw value -> displayed unit, where it isn't 1. AECC's LAN interface doc:
# https://doc.ai-ec.cloud:8443/doc/appEMS-en?language=en
# OffGridLoadPower and Pv1-4Power are plain watts, unlike their neighbours.
# TotalBackUpPower is already in watts here, see cleaners.normalize_backup_power().
_SCALE = {
    "PvChargingPower": 0.1,
    "AcChargingPower": 0.1,
    "BatteryDischargingPower": 0.1,
    "AcInActivePower": 0.1,
    "BatteryChargingPower": 0.1,
    "PlugActvePower": 0.1,
    "HotTEMP": 0.1,
    "HotTEMPMAX": 0.1,
}


def scaled(path: str, value) -> float:
    """A raw API value in the unit its sensor shows (W, °C or %)."""
    return round(float(value) * _SCALE.get(path, 1), 3)


def battery_power_w(summary: dict | None) -> float | None:
    """Signed system battery power, positive = charging: PV in minus what leaves both sockets.

    The energy balance, so the Energy Dashboard adds up with Solar Energy as
    solar. TotalGridOutputPower is positive towards the house; the backup
    socket is the second way out. Not TotalChargePower/TotalBatteryOutputPower:
    those are cell side, so they miss inverter losses the house pays for.
    Ported from StekkerDeal/aecc-battery-local v1.8.0.

    A PS240 passes the grid straight through to the backup socket without
    counting it in TotalGridOutputPower (a JET does count it). More leaving than
    PV and the cells supply means that is happening, so the backup load is left out.
    """
    try:
        grid_output = float(summary["TotalGridOutputPower"])
    except (KeyError, TypeError, ValueError):
        return None
    try:
        pv = float(summary.get("TotalPVPower") or 0)
        backup = float(summary.get("TotalBackUpPower") or 0)
    except (TypeError, ValueError):
        return None
    balance = pv - grid_output - backup
    try:
        cells = float(summary["TotalChargePower"]) - float(
            summary["TotalBatteryOutputPower"]
        )
    except (KeyError, TypeError, ValueError):
        return round(balance, 1)
    # ponytail: all or nothing; one unit passing through while another feeds its
    # own backup socket from the battery needs a per-unit balance.
    if backup > 0 and balance < cells:
        balance += backup
    return round(balance, 1)


_SCENE_NAMES = {
    SLOT_SCENE_PEAKS: "Peaks",
    SLOT_SCENE_TROUGHS: "Troughs",
    SLOT_SCENE_SMART: "Smart Linkage",
    "6": "Manual",  # the slot this integration writes for Charge/Discharge
}


def describe_schedule(slots: list[tuple[str, list[str]]], hhmm: str):
    """(state, attributes) for the app schedule at local time hhmm ("HH:MM").

    State names the slot running now, e.g. "Peaks 16:00-18:59 -> 60%": the
    SoC it charges to (Troughs) or discharges down to (others). Times are
    zero-padded, so string comparison orders them; end is inclusive.
    """
    rows = []
    for reg, f in slots:
        scene = _SCENE_NAMES.get(f[5], f"Scene {f[5]}")
        try:
            charge, discharge = int(f[SLOT_CHARGE_SOC]), int(f[SLOT_DISCHARGE_SOC])
            # The cap on grid charging off-peak, not a setpoint.
            max_grid_draw = int(float(f[SLOT_MAX_GRID_DRAW]))
        except ValueError:
            continue
        rows.append(
            {
                "register": int(reg),
                "scene": scene,
                "start": f[1],
                "end": f[2],
                "charge_soc": charge,
                "discharge_soc": discharge,
                "max_grid_draw_w": max_grid_draw,
            }
        )
    rows.sort(key=lambda r: r["start"])

    def running(r):
        if r["start"] <= r["end"]:
            return r["start"] <= hhmm <= r["end"]
        return hhmm >= r["start"] or hhmm <= r["end"]  # crosses midnight

    active = next((r for r in rows if running(r)), None)
    attrs = {"slots": rows}
    if active is None:
        return "No slot", attrs
    target = (
        active["charge_soc"]
        if active["scene"] == "Troughs"
        else active["discharge_soc"]
    )
    attrs.update(
        active_charge_soc=active["charge_soc"],
        active_discharge_soc=active["discharge_soc"],
    )
    return f"{active['scene']} {active['start']}-{active['end']} -> {target}%", attrs


def system_losses_w(summary: dict | None) -> float | None:
    """Power the unit takes in that neither reaches the cells nor leaves a socket.

    The energy balance minus the cells' own net charge: the inverter's idle draw
    plus conversion losses. Accounts for Battery Power reading "charging" while
    the SoC falls, e.g. ~40 W by day when solar only partly covers that draw.
    """
    balance = battery_power_w(summary)
    if balance is None:
        return None
    try:
        charge = float(summary.get("TotalChargePower") or 0)
        discharge = float(summary.get("TotalBatteryOutputPower") or 0)
    except (TypeError, ValueError):
        return None
    return round(balance - charge + discharge, 1)


# Energy sensors auto-created for the HA Energy Dashboard.
# Tuples: (key_suffix, data_type, api_path, label)
# SSumInfoList entries produce system-total sensors (no SN prefix).
# Storage_list entries produce per-device sensors (SN prefix).
# api_path "BALANCE_IN"/"BALANCE_OUT" = positive/negative part of battery_power_w().
_BALANCE_PATHS = {"BALANCE_IN": 1, "BALANCE_OUT": -1}
ENERGY_SENSOR_DEFS = [
    ("solar_energy", "SSumInfoList", "TotalPVPower", "Solar Energy"),
    ("battery_charge_energy", "SSumInfoList", "BALANCE_IN", "Battery Charge Energy"),
    (
        "battery_discharge_energy",
        "SSumInfoList",
        "BALANCE_OUT",
        "Battery Discharge Energy",
    ),
    (
        "battery_charge_energy",
        "Storage_list",
        "BatteryChargingPower",
        "Battery Charge Energy",
    ),
    (
        "battery_discharge_energy",
        "Storage_list",
        "BatteryDischargingPower",
        "Battery Discharge Energy",
    ),
    # Grid charging only: BatteryChargingPower stays 0 on a PS240.
    ("grid_charge_energy", "Storage_list", "AcChargingPower", "Grid Charge Energy"),
]


async def async_setup_entry(hass, config_entry, async_add_entities):
    coordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]
    device_sn = config_entry.data["device_sn"]

    sensors = []

    for data_type, field_map in SENSOR_MAP.items():
        raw_data = coordinator.data.get(data_type)
        if not raw_data:
            continue

        if isinstance(raw_data, list):
            for item in raw_data:
                sn = next((item.get(k) for k in SN_KEYS if item.get(k)), None)
                if not sn:
                    continue
                for key, (path, unit) in field_map.items():
                    if item.get(path) is None:
                        continue
                    sensors.append(
                        AECCSensor(
                            coordinator, device_sn, item, data_type, key, path, unit
                        )
                    )
        else:
            item = raw_data
            for key, (path, unit) in field_map.items():
                if item.get(path) is None:
                    continue
                sensors.append(
                    AECCSensor(coordinator, device_sn, item, data_type, key, path, unit)
                )

    for key_suffix, data_type, api_path, label in ENERGY_SENSOR_DEFS:
        raw_data = coordinator.data.get(data_type)
        if not raw_data:
            continue
        if isinstance(raw_data, list):
            for item in raw_data:
                sn = next((item.get(k) for k in SN_KEYS if item.get(k)), None)
                if not sn or item.get(api_path) is None:
                    continue
                sensors.append(
                    AECCEnergySensor(
                        coordinator,
                        device_sn,
                        data_type,
                        api_path,
                        key_suffix,
                        label,
                        sn=sn,
                    )
                )
        else:
            value = (
                battery_power_w(raw_data)
                if api_path in _BALANCE_PATHS
                else raw_data.get(api_path)
            )
            if value is not None:
                sensors.append(
                    AECCEnergySensor(
                        coordinator, device_sn, data_type, api_path, key_suffix, label
                    )
                )

    if battery_power_w(coordinator.data.get("SSumInfoList")) is not None:
        sensors.append(AECCBatteryPowerSensor(coordinator, device_sn))
        sensors.append(AECCSystemLossesSensor(coordinator, device_sn))

    sensors.extend(
        _restore_missing_storage_sensors(hass, config_entry, coordinator, device_sn)
    )

    sensors.append(AECCLastUpdateSensor(coordinator, device_sn))
    sensors.append(AECCFailureCountSensor(coordinator, device_sn))
    if coordinator.wifi_rssi is not None:
        sensors.append(AECCWifiSignalSensor(coordinator, device_sn))
    if coordinator.slots is not None:
        sensors.append(AECCScheduleSensor(coordinator, device_sn))
    if coordinator.telemetry is not None:
        sensors.extend(
            AECCTelemetrySensor(coordinator, device_sn, *d)
            for d in TELEMETRY_SENSOR_DEFS
        )

    async_add_entities(sensors)


def _restore_missing_storage_sensors(hass, config_entry, coordinator, device_sn):
    """Recreate registered battery-unit sensors absent from the first poll.

    If HA restarts while the gateway omits a unit, that unit's entities would
    otherwise not be created until the next reload.
    """
    prefix = f"aecc_{device_sn}_storage_list_"
    field_map = SENSOR_MAP["Storage_list"]
    energy_defs = {d[0]: d for d in ENERGY_SENSOR_DEFS if d[1] == "Storage_list"}
    # Longest first so e.g. "battery_charging_power" wins over a shorter suffix.
    known_keys = sorted([*field_map, *energy_defs], key=len, reverse=True)
    present = {
        str(item.get("StorageSN"))
        for item in coordinator.data.get("Storage_list") or []
        if isinstance(item, dict)
    }

    restored = []
    registry = er.async_get(hass)
    for entry in er.async_entries_for_config_entry(registry, config_entry.entry_id):
        if entry.domain != "sensor" or not entry.unique_id.startswith(prefix):
            continue
        rest = entry.unique_id[len(prefix) :]
        key = next((k for k in known_keys if rest.endswith(f"_{k}")), None)
        if key is None:
            continue
        sn = rest[: -len(key) - 1]
        if not sn or sn in present:
            continue
        if key in field_map:
            path, unit = field_map[key]
            restored.append(
                AECCSensor(
                    coordinator,
                    device_sn,
                    {"StorageSN": sn},
                    "Storage_list",
                    key,
                    path,
                    unit,
                )
            )
        else:
            _, data_type, api_path, label = energy_defs[key]
            restored.append(
                AECCEnergySensor(
                    coordinator, device_sn, data_type, api_path, key, label, sn=sn
                )
            )

    if restored:
        _LOGGER.info(
            "Restored %d sensor(s) for battery units missing at startup", len(restored)
        )
    return restored


class AECCSensor(CoordinatorEntity, SensorEntity):
    def __init__(self, coordinator, device_sn, item, data_type, key, path, unit):
        super().__init__(coordinator)
        self.coordinator = coordinator
        self._item = item
        self._data_type = data_type
        self._device_sn = device_sn
        self._key = key
        self._path = path
        self._unit = unit
        self._unique_id = self._generate_unique_id(device_sn, item)

    def _generate_unique_id(self, device_sn, item):
        sn = next((item.get(k) for k in SN_KEYS if item.get(k)), None)
        if sn:
            return f"aecc_{device_sn}_{self._data_type.lower()}_{sn}_{self._key}"
        else:
            return f"aecc_{device_sn}_{self._data_type.lower()}_{self._key}"

    def _get_current_item(self):
        raw = (
            self.coordinator.data.get(self._data_type)
            if self.coordinator.data
            else None
        )
        if raw is None:
            return {}
        if isinstance(raw, list):
            sn_key = next((k for k in SN_KEYS if k in self._item), None)
            if sn_key:
                sn = self._item.get(sn_key)
                for entry in raw:
                    if entry.get(sn_key) == sn:
                        return entry
            return {}
        return raw

    @property
    def name(self):
        sn = next((self._item.get(k) for k in SN_KEYS if self._item.get(k)), None)
        if sn:
            return f"{sn} {self._key.replace('_', ' ').title()}"
        else:
            return f"{self._key.replace('_', ' ').title()}"

    @property
    def unique_id(self):
        return self._unique_id

    @property
    def available(self):
        # A unit missing from a list, or a summary the device left out (it does
        # when DataUnavailable is true), shows unavailable rather than 0.
        return bool(self._get_current_item()) and super().available

    @property
    def native_value(self):
        value = self._get_current_item().get(self._path)
        _LOGGER.debug(f"Analysis key {self._path} value: {value}")
        if value is None:
            # SOC withheld by the cleaner (startup warm-up) shows unknown, not 0%.
            return None if self._unit == PERCENTAGE else 0.0
        try:
            return scaled(self._path, value)
        except (ValueError, TypeError):
            _LOGGER.debug(f"Exception value: {value} is not a float, returning 0.0")
            return 0.0

    @property
    def device_class(self):
        return _UNIT_TO_DEVICE_CLASS.get(self._unit)

    @property
    def state_class(self):
        if self._unit is not None:
            return SensorStateClass.MEASUREMENT
        return None

    @property
    def native_unit_of_measurement(self):
        return self._unit

    @property
    def device_info(self):
        model_map = {
            "SSumInfoList": "System Summary",
            "Storage_list": "Inverter/Storage",
            "PlugInfoList": "Smart Plug",
            "ChargerInfoList": "EV Charger",
            "HotInfoList": "Heater",
        }
        model = model_map.get(self._data_type, self._data_type)

        return {
            "identifiers": {(DOMAIN, self._device_sn)},
            "name": self._device_sn,
            "model": model,
            "manufacturer": "AECC",
        }


class AECCEnergySensor(CoordinatorEntity, SensorEntity, RestoreEntity):
    """Cumulative energy sensor (kWh) derived by integrating a power sensor over time."""

    def __init__(
        self, coordinator, device_sn, data_type, api_path, key_suffix, label, sn=None
    ):
        super().__init__(coordinator)
        self._device_sn = device_sn
        self._data_type = data_type
        self._api_path = api_path
        self._sn = sn
        self._energy_kwh = 0.0
        self._last_update = None
        if sn:
            self._unique_id = f"aecc_{device_sn}_{data_type.lower()}_{sn}_{key_suffix}"
            self._attr_name = f"{sn} {label}"
        else:
            self._unique_id = f"aecc_{device_sn}_{data_type.lower()}_{key_suffix}"
            self._attr_name = label

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state and last_state.state not in ("unknown", "unavailable"):
            with contextlib.suppress(ValueError, TypeError):
                self._energy_kwh = float(last_state.state)
        self._last_update = dt_util.utcnow()

    def _get_power_w(self):
        raw = (
            self.coordinator.data.get(self._data_type)
            if self.coordinator.data
            else None
        )
        if raw is None:
            return None
        if isinstance(raw, list):
            item = (
                next(
                    (i for i in raw if any(i.get(k) == self._sn for k in SN_KEYS)), None
                )
                if self._sn
                else (raw[0] if raw else None)
            )
        else:
            item = raw
        if item is None:
            return None
        if self._api_path in _BALANCE_PATHS:
            power = battery_power_w(item)
            return (
                None
                if power is None
                else max(power * _BALANCE_PATHS[self._api_path], 0.0)
            )
        value = item.get(self._api_path)
        if value is None:
            return None
        return scaled(self._api_path, value)

    @callback
    def _handle_coordinator_update(self):
        if not self.coordinator.last_update_success:
            # Don't integrate across an outage: the first good poll only re-baselines.
            self._last_update = None
            self.async_write_ha_state()
            return
        now = dt_util.utcnow()
        power_w = self._get_power_w()
        if power_w is not None and self._last_update is not None:
            elapsed_hours = (now - self._last_update).total_seconds() / 3600
            self._energy_kwh += max(0.0, power_w * elapsed_hours / 1000)
        self._last_update = now
        self.async_write_ha_state()

    @property
    def unique_id(self):
        return self._unique_id

    @property
    def native_value(self):
        return round(self._energy_kwh, 3)

    @property
    def native_unit_of_measurement(self):
        return UnitOfEnergy.KILO_WATT_HOUR

    @property
    def device_class(self):
        return SensorDeviceClass.ENERGY

    @property
    def state_class(self):
        return SensorStateClass.TOTAL_INCREASING

    @property
    def device_info(self):
        model_map = {
            "SSumInfoList": "System Summary",
            "Storage_list": "Inverter/Storage",
        }
        model = model_map.get(self._data_type, self._data_type)
        return {
            "identifiers": {(DOMAIN, self._device_sn)},
            "name": self._device_sn,
            "model": model,
            "manufacturer": "AECC",
        }


class AECCBatteryPowerSensor(CoordinatorEntity, SensorEntity):
    """Signed system battery power from the energy balance, positive = charging."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_has_entity_name = True

    def __init__(self, coordinator, device_sn: str) -> None:
        super().__init__(coordinator)
        self._device_sn = device_sn
        self._attr_unique_id = f"aecc_{device_sn}_battery_power"
        self._attr_name = "Battery Power"

    @property
    def native_value(self):
        return battery_power_w(
            self.coordinator.data.get("SSumInfoList") if self.coordinator.data else None
        )

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, self._device_sn)},
            "name": self._device_sn,
            "manufacturer": "AECC",
        }


class AECCSystemLossesSensor(AECCBatteryPowerSensor):
    """The unit's idle draw plus conversion losses, from system_losses_w()."""

    def __init__(self, coordinator, device_sn: str) -> None:
        super().__init__(coordinator, device_sn)
        self._attr_unique_id = f"aecc_{device_sn}_system_losses"
        self._attr_name = "System Losses"

    @property
    def native_value(self):
        return system_losses_w(
            self.coordinator.data.get("SSumInfoList") if self.coordinator.data else None
        )


class AECCLastUpdateSensor(CoordinatorEntity, SensorEntity):
    """Timestamp of the last successful data fetch from the device."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True

    def __init__(self, coordinator, device_sn: str) -> None:
        super().__init__(coordinator)
        self._device_sn = device_sn
        self._attr_unique_id = f"aecc_{device_sn}_last_successful_update"
        self._attr_name = "Last Successful Update"

    @property
    def available(self) -> bool:
        # Most useful during an outage, when the data entities are unavailable.
        return True

    @property
    def native_value(self):
        return self.coordinator.last_successful_update

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, self._device_sn)},
            "name": self._device_sn,
            "manufacturer": "AECC",
        }


class AECCFailureCountSensor(CoordinatorEntity, SensorEntity):
    """Number of consecutive poll failures since the last successful fetch."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True

    def __init__(self, coordinator, device_sn: str) -> None:
        super().__init__(coordinator)
        self._device_sn = device_sn
        self._attr_unique_id = f"aecc_{device_sn}_consecutive_failures"
        self._attr_name = "Consecutive Poll Failures"

    @property
    def available(self) -> bool:
        return True  # same as AECCLastUpdateSensor

    @property
    def native_value(self) -> int:
        return self.coordinator.consecutive_failures

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, self._device_sn)},
            "name": self._device_sn,
            "manufacturer": "AECC",
        }


class AECCWifiSignalSensor(CoordinatorEntity, SensorEntity):
    """Datalogger Wi-Fi signal strength (DeviceManagement register 76)."""

    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True

    def __init__(self, coordinator, device_sn: str) -> None:
        super().__init__(coordinator)
        self._device_sn = device_sn
        self._attr_unique_id = f"aecc_{device_sn}_wifi_rssi"
        self._attr_name = "Wi-Fi Signal"

    @property
    def native_value(self):
        return self.coordinator.wifi_rssi

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, self._device_sn)},
            "name": self._device_sn,
            "manufacturer": "AECC",
        }


class AECCScheduleSensor(AECCWifiSignalSensor):
    """The app's charge/discharge schedule, read-only; see describe_schedule()."""

    _attr_device_class = None
    _attr_native_unit_of_measurement = None
    _attr_state_class = None

    def __init__(self, coordinator, device_sn: str) -> None:
        super().__init__(coordinator, device_sn)
        self._attr_unique_id = f"aecc_{device_sn}_schedule"
        self._attr_name = "Schedule"

    def _describe(self):
        return describe_schedule(
            self.coordinator.slots or [], dt_util.now().strftime("%H:%M")
        )

    @property
    def native_value(self):
        return self._describe()[0]

    @property
    def extra_state_attributes(self):
        return self._describe()[1]


# (key, name, unit, enabled by default). The raw registers are unnamed in every
# source; they are here to be watched, not relied on.
TELEMETRY_SENSOR_DEFS = [
    ("nominal_power", "Nominal Power", UnitOfPower.WATT, True),
    ("reg_65030", "Register 65030", None, False),
    ("reg_65031", "Register 65031", None, False),
    ("reg_65036", "Register 65036", None, False),
]


class AECCTelemetrySensor(CoordinatorEntity, SensorEntity):
    """A value from the Modbus telemetry block, refreshed every 30 s."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True

    def __init__(
        self, coordinator, device_sn: str, key: str, name: str, unit, enabled: bool
    ) -> None:
        super().__init__(coordinator)
        self._device_sn = device_sn
        self._key = key
        self._attr_unique_id = f"aecc_{device_sn}_modbus_{key}"
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        self._attr_entity_registry_enabled_default = enabled
        if unit == UnitOfPower.WATT:
            self._attr_device_class = SensorDeviceClass.POWER
        else:
            self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self):
        return (self.coordinator.telemetry or {}).get(self._key)

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, self._device_sn)},
            "name": self._device_sn,
            "manufacturer": "AECC",
        }
