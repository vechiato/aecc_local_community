DOMAIN = "aecc_local_community"
LOGGER_NAME = "custom_components.aecc_local_community"

CONF_POLL_INTERVAL = "poll_interval"
DEFAULT_POLL_INTERVAL = 10  # seconds
MIN_POLL_INTERVAL = 5
MAX_POLL_INTERVAL = 60
# Some firmware drops a running charge/discharge on any Modbus read (StekkerDeal #44)
CONF_READ_MODBUS = "read_modbus"

# How many consecutive poll failures before marking coordinator data unavailable
FAILURE_TOLERANCE = 5
# How long (seconds) to hold last good data while failures < FAILURE_TOLERANCE
DATA_HOLD_SECONDS = 120

# ── Control register addresses ────────────────────────────────────────────────
REG_EMS_ENABLE = "3000"  # 0 = off, 1 = on
REG_CONTROL_TIME1 = "3003"  # Power/direction time-slot (CSV string)
REG_SCHEDULE_MODE = "3020"  # 3 = AI self-consumption, 6 = custom schedule
REG_AI_SMART_CHARGE = "3021"  # 0 = off, 1 = on
REG_AI_SMART_DISC = "3022"  # 0 = off, 1 = on
REG_MIN_SOC = "3023"  # Minimum discharge SOC (%)
REG_MAX_SOC = "3024"  # Maximum charge SOC (%)
REG_CUSTOM_MODE = "3030"  # 0 = off, 1 = on
# Vendor-app schedule slots 1-16: "on,start,end,setpoint,max_grid_draw,scene,?,0,0,charge_soc,discharge_soc"
REG_SLOTS = [str(r) for r in range(3003, 3019)]
SLOT_SCENE_PEAKS = "0"  # scene field: 0 = Peaks, 1 = Troughs, 3 = Smart Linkage
SLOT_SCENE_TROUGHS = "1"
SLOT_SCENE_SMART = "3"
SLOT_MAX_GRID_DRAW = 4  # field index of the app's "Max grid-side draw" (W)
SLOT_CHARGE_SOC = 9  # field index of the slot's charge SoC
SLOT_DISCHARGE_SOC = 10  # field index of the slot's discharge SoC

# Disabled/idle time slot — clears any active schedule slot
SLOT_DISABLED = "0,00:00,00:00,0,0,0,0,0,0,100,10"

# ── Work modes ────────────────────────────────────────────────────────────────
MODE_SELF_CONSUMPTION = "Self-Consumption (AI)"
MODE_CUSTOM = "Custom / Manual"
MODE_DISABLED = "Disabled"

# ── Power limits ──────────────────────────────────────────────────────────────
MAX_CHARGE_POWER_W = 800  # conservative default; increase at your own risk
MAX_DISCHARGE_POWER_W = 800

DEVICE_TYPE_MAP = [
    (1, 49, "Inverter/Off-grid/Storage"),
    (50, 54, "Meter"),
    (55, 79, "EV Charger"),
    (80, 109, "Battery"),
    (110, 139, "Smart Plug"),
    (141, 145, "AC Coupler"),
    (150, 155, "Hot Water Controller"),
    (156, 160, "Relay"),
]


def get_device_type_name(device_type: int) -> str:
    for start, end, name in DEVICE_TYPE_MAP:
        if start <= device_type <= end:
            return name
    return "Device"
