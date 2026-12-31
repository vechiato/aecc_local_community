"""Physics-aware sensor value cleaners.

Some AECC devices emit 0 for SOC and power fields when the datalog gateway
loses sync with the BMS for tens of seconds to minutes. The JSON response
defaults missing fields to 0 rather than marking them unavailable, so bogus
zeros pass through to Home Assistant and pollute energy accumulators.

Each cleaner receives a CleanerContext and returns either the accepted value
or None to signal rejection. A None causes the coordinator to substitute the
last accepted value, preventing garbage readings from reaching entities.

Ported and simplified from the Aferiy-PS240-Local integration (MIT licence).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# How long a SOC of 0 is withheld when there is no accepted value to judge it
# against. The first frames after a reload can report 0 with every power field
# also at 0, which no physics check can contradict. Warm-up measured upstream
# (StekkerDeal/aecc-battery-local) is 15-20s. Publishing the 0 is the costly
# mistake: it becomes the rate-check baseline and suppresses the true value for
# over a minute. A genuinely empty pack publishes 0 once the window passes.
SOC_ZERO_WARMUP_SECONDS = 60.0

# Resolution of reported SOC; the rate check tolerates one step of quantisation.
SOC_STEP_PCT = 1.0


@dataclass
class CleanerContext:
    key: str
    raw_value: float
    last_accepted_value: float | None
    last_accepted_at: float | None  # time.monotonic() epoch
    now: float  # time.monotonic() of current poll
    wall_power_w: float | None  # total battery activity power (abs used only)
    profile: dict[str, Any]
    seconds_since_first_poll: float | None = None  # None before the first valid frame
    unit_status: int | None = (
        None  # StorageStatus of the unit, None for system-level fields
    )


def clean_soc(ctx: CleanerContext) -> float | None:
    """Reject SOC readings that contradict observable physics.

    Two checks:
    1. SOC == 0 while the battery is actively cycling above the threshold
       power — a gateway glitch, not a real empty-battery event.
    2. Rate of change exceeds the physical maximum for the battery chemistry
       — impossible jumps indicate a stale or corrupted reading.
    """
    raw = ctx.raw_value
    profile = ctx.profile
    threshold_w = float(profile.get("soc_zero_reject_during_active_w", 100))
    max_rate = float(profile.get("soc_max_rate_pct_per_min", 4.0))

    if (
        raw == 0
        and ctx.wall_power_w is not None
        and abs(ctx.wall_power_w) > threshold_w
    ):
        return None

    # A unit in StorageStatus 0 reports SOC 0 regardless of its charge (seen on a
    # full PS240 that keeps dropping off the bus). Real empty readings come with status 1.
    if raw == 0 and ctx.unit_status == 0:
        return None

    if raw == 0 and ctx.last_accepted_value is None:
        elapsed = ctx.seconds_since_first_poll
        if elapsed is None or elapsed < SOC_ZERO_WARMUP_SECONDS:
            return None

    if (
        ctx.last_accepted_value is not None
        and ctx.last_accepted_at is not None
        and ctx.now > ctx.last_accepted_at
    ):
        elapsed_s = ctx.now - ctx.last_accepted_at
        if elapsed_s >= 1.0:  # ignore sub-second gaps between same-poll calls
            # SOC is reported in whole percent, so one step is always allowed on
            # top of the rate: a real 1% tick between two 10s polls reads as 6%/min.
            allowed = max_rate * elapsed_s / 60.0 + SOC_STEP_PCT
            if abs(raw - ctx.last_accepted_value) > allowed:
                return None

    return raw


# Default profile for generic AECC devices.
# Tuned conservatively — accept most readings, only reject clear glitches.
# 4%/min is over twice a PS240's physical maximum (~1.7%/min, 2.4 kWh at 2.4 kW)
# and still rejects a 2% jump within one 10s poll.
DEFAULT_PROFILE: dict[str, Any] = {
    "soc_zero_reject_during_active_w": 100,
    "soc_max_rate_pct_per_min": 4.0,
}

# ── Storage_list frame checks ─────────────────────────────────────────────────
# The gateway can briefly return a frame where a battery unit is missing or
# the whole Storage_list is empty.


def storage_units(data: dict | None) -> dict[str, dict]:
    """Storage_list entries keyed by StorageSN (entries without an SN are skipped)."""
    units = (data or {}).get("Storage_list") or []
    return {
        str(u["StorageSN"]): u
        for u in units
        if isinstance(u, dict) and u.get("StorageSN")
    }


def frame_suspect_reason(data: dict, last_good: dict | None) -> str | None:
    """Why this frame looks like a partial snapshot, or None if it looks complete."""
    last = storage_units(last_good)
    if not last:
        return None
    new = storage_units(data)
    if not new:
        return "Storage_list empty after previously reporting battery units"
    # Count only: this string lands in diagnostics, where StorageSN is redacted.
    missing = len(set(last) - set(new))
    if missing:
        return f"{missing} of {len(last)} unit(s) missing from Storage_list"
    return None


def fill_missing_soc(data: dict, last_good: dict | None) -> None:
    """Carry a unit's last BatterySoc forward when a poll omits just that field."""
    last = storage_units(last_good)
    for sn, unit in storage_units(data).items():
        if (
            unit.get("BatterySoc") is None
            and last.get(sn, {}).get("BatterySoc") is not None
        ):
            unit["BatterySoc"] = last[sn]["BatterySoc"]


def normalize_backup_power(data: dict) -> None:
    """Convert TotalBackUpPower to watts in place. Call once per fresh frame.

    Its unit depends on firmware: 10 W on most (and in AECC's doc), 1 W on
    1.4.9.9.9.3.7 (StekkerDeal/aecc-battery-local #41). OffGridLoadPower is the
    same load in watts, so it tells which; the true ratio is 1 or 10, and the
    threshold sits between. Without it, assume the documented 10 W.
    """
    summary = data.get("SSumInfoList")
    if not isinstance(summary, dict):
        return
    try:
        raw = float(summary["TotalBackUpPower"])
        offgrid = sum(
            float(u.get("OffGridLoadPower") or 0) for u in storage_units(data).values()
        )
    except (KeyError, TypeError, ValueError):
        return
    in_watts = offgrid > 0 and raw * 3 > offgrid
    summary["TotalBackUpPower"] = raw if in_watts else round(raw * 10, 1)


# Map canonical field name → cleaner function.
# Fields absent from this map are passed through unfiltered.
CLEANERS: dict[str, Any] = {
    "BatterySoc": clean_soc,
    "AverageBatteryAverageSOC": clean_soc,
}
