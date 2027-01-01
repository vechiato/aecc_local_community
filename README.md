# AECC Local (Community)

<img src="custom_components/aecc_local_community/brand/icon.png" alt="AECC Local" width="96">

Monitor and control your AECC-based home battery from Home Assistant over your local network, without the vendor cloud. Tested on the AFERIY PS240, and confirmed by a user on the ALLPOWERS BS2500 Pro (with **Read Modbus telemetry** off). Other batteries built on the same AECC platform (TSUN, Voltdeer, Sunpura) use the same local protocol and often work, but they haven't been tested.

- Live battery, solar, grid and house power, plus battery charge level
- Charge, discharge, hold or return to self-consumption from automations, and set SoC limits
- See the schedule you set in the vendor app
- Finds the battery on your network automatically

## Using it alongside the vendor app

- **Monitoring sends no commands.** Reading sensors and the schedule leaves the app schedule in charge.
- **Operating Mode takes over.** Selecting a mode replaces the app schedule's first slot. To keep scheduling in the app, use **Trough Charge Target** and **Day Reserve** instead (see [Battery control](#battery-control)).
- **Some firmware cancels app commands on Modbus reads.** If your battery stops a charge or discharge started from its app while Home Assistant is connected, turn off **Read Modbus telemetry** in the [options](#configuration-options).

## Supported devices

| Device | Sensors | Control |
|--------|---------|---------|
| Inverter / Storage (e.g. AFERIY PS240) | Battery SoC, discharge power, total PV power, AC input power | Operating mode, SOC limits, charge/discharge power, app-schedule trough charge target and day reserve |
| System summary | Total PV, battery, grid, backup, and load power | — |
| Smart Plug (untested) | Active power | On/Off |
| EV Charger (untested) | Connector status and power | On/Off |
| Hot Water Controller (untested) | Power, max power, temperature | On/Off |

The untested rows come from the upstream code and haven't been confirmed on a real device. If you have one, please [open an issue](https://github.com/vechiato/aecc_local_community/issues) with what works.

## Installation via the Marketplace or HACS

1. Open **Marketplace** in the sidebar (**HACS** on older Home Assistant versions), then **⋮ → Custom repositories**
2. Add `https://github.com/vechiato/aecc_local_community` with category **Integration**
3. Install **AECC Local (Community)**
4. Restart Home Assistant
5. Go to **Settings → Devices & Services → Add Integration** and search for **AECC Local**

Devices on your network are normally discovered automatically and show up under **Discovered**. If yours isn't (for example it's on a separate VLAN, or your network filters mDNS), add it by IP instead: **Add Integration → AECC Local (Community)**, then enter the datalogger's IP address and port (default 8080).

## Manual installation

Copy `custom_components/aecc_local_community/` into your HA `custom_components/` directory and restart.

## Energy Dashboard

The integration automatically creates energy sensors (kWh) when a device is added — no manual helpers needed. Values persist across HA restarts.

**System-total sensors** (aggregate across all devices, no device prefix):

| Sensor | Measures |
|--------|----------|
| Solar Energy | Cumulative PV production |
| Battery Charge Energy | Cumulative energy into all batteries, from the grid and from their panels |
| Battery Discharge Energy | Cumulative energy the batteries deliver to the house |

Both battery counters follow **Battery Power** (signed, positive = charging), which is the energy balance: PV in minus what leaves the grid and backup sockets. That is measured on the house side, so inverter losses count where the house pays for them and the Energy Dashboard adds up with **Solar Energy** as solar. (Before 1.4.0 the counters used the device's cell-side figures, which missed those losses; existing counters continue from their current value.)

Because it is measured on the house side, **Battery Power** also counts what the unit uses itself, so it can read "charging" while the SoC falls. A PS240 draws about 40 W whenever its inverter is running without delivering power. On some days that starts with the morning solar and lasts until the evening peak, and a unit without panels stays asleep instead. On a winter day solar covers only part of that, so Battery Power shows the small solar input as charge while the cells slowly discharge. **System Losses** shows that part on its own: power going into the unit that neither reaches the cells nor leaves a socket, so its idle draw plus conversion losses. It is the energy balance minus the cells' net charge (`TotalChargePower` − `TotalBatteryOutputPower`). To track it per day, add an Integral helper on it (kWh) and a daily Utility Meter on that.

Both sensors assume `TotalGridOutputPower` is the unit's own output, as on the PS240. Some other AECC-platform devices report the house's grid import there instead (a TSUN MAU5000 does), which makes both read too high. Compare them with the vendor app before relying on them.

**Per-device sensors** (one set per device, prefixed with the device serial number, e.g. `ABC123 Battery Charge Energy`):

| Sensor | Measures |
|--------|----------|
| `<SN>` Battery Charge Energy | Cumulative energy into this battery |
| `<SN>` Battery Discharge Energy | Cumulative energy out of this battery |
| `<SN>` Grid Charge Energy | Cumulative grid energy this unit charged with, measured on the house side (solar charging not included) |

**Configuring the HA Energy Dashboard:**

1. Go to **Settings → Dashboards → Energy**
2. Under **Solar panels**, add **Solar Energy**
3. Under **Battery systems**, add a battery using **Battery Charge Energy** (in) and **Battery Discharge Energy** (out)

For single-device setups the system-total and per-device values will match — use whichever you prefer. For multi-device setups, use the system-total sensors in the Energy Dashboard so all devices are aggregated.

## Known firmware limitations (tested on firmware 3.2)

Several fields in the device API are not reliably populated and always report 0 regardless of actual device state:

| Sensor | API field | Issue | Reliable alternative |
|--------|-----------|-------|----------------------|
| Battery Charging Power | `Storage_list.BatteryChargingPower` | Always 0 even when battery is charging | **Battery Power** (system energy balance) |
| Pv Charging Power | `Storage_list.PvChargingPower` | Always 0 even when PV is producing | **Pv Power** (`SSumInfoList.TotalPVPower`) |
| Pv1–Pv4 Power | `Storage_list.Pv1Power`–`Pv4Power` | Per-string breakdown not reported | **Pv Power** for system total |
| Pv String Count | `Storage_list.PvStringCount` | Always 0 | Not available |
| Total Active Power | `SSumInfoList.MeterTotalActivePower` | Always 0; requires an external grid meter | Not available without meter |

As a result of the `BatteryChargingPower` issue, the per-device `<SN> Battery Charge Energy` sensor will always stay at 0 kWh. Use the system-total **Battery Charge Energy** sensor (driven by Battery Power) for accurate energy tracking. For one battery, `<SN>` Grid Charge Energy counts what it charged from the grid.

While the grid is up and its battery is idle, a PS240 (seen on firmware 1.4.9.8.601) feeds its backup socket straight from the grid and does not report that power as grid input or output. **Backup Power** and **Off Grid Load Power** still show the load, but **Battery Power** and the battery energy counters leave it out, because it never came from the battery. While the battery is discharging it feeds the socket itself, and the load is counted.

If you are running a different firmware version and some of these fields work correctly, please [open an issue](https://github.com/vechiato/aecc_local_community/issues).

## Battery control

Inverter/Storage devices expose five control entities in addition to read-only sensors, plus **Trough Charge Target** and **Day Reserve** when the AECC app schedule has matching slots. When either of those is present, Operating Mode is not created (see below).

### Operating Mode

| Mode | Behaviour |
|------|-----------|
| **Self-Gen / Zero Export** | AI self-consumption — the battery decides when to charge and discharge automatically. This is the safe default to return to after manual control. Selecting it clears the AECC app schedule's first slot. |
| **Idle** | Battery does nothing — no charging or discharging. |
| **Charge** | Forces the battery to charge at the **Charge Power** slider value. |
| **Discharge** | Forces the battery to discharge at the **Discharge Power** slider value. |

Every mode replaces the AECC app schedule's first slot, so Operating Mode is not created when the app schedule has a Troughs slot, or a Smart Linkage slot leading into a Peaks slot. The schedule is read when the integration starts: after adding or removing those slots in the app, reload the integration. On an install that had Operating Mode before, the old entity shows as no longer provided and can be deleted. AI Mode in the vendor app has the same effect: the cloud writes its day plan into the schedule as Troughs, Peaks and Smart Linkage slots, so Operating Mode is hidden while that plan is on the battery.

Selecting a mode writes up to 6 control registers atomically. The integration verifies the write was accepted by reading the registers back. On success, all coordinator state variables are updated immediately and pushed to all listening entities — no need to wait for the next poll.

### SOC limits

| Entity | Register | Default | Description |
|--------|----------|---------|-------------|
| **Discharge Limit** | 3023 | 10% | Battery will not discharge below this SoC |
| **Charge Limit** | 3024 | 98% | Battery will not charge above this SoC |

Both sliders write to the device immediately on change. On startup the integration reads the current values from the device, so the sliders always reflect actual device state rather than assumed defaults. If you change a limit while Operating Mode is Charge or Discharge, the active command is re-sent with the new limit at the same power, because the battery applies the limits stored with the running command, not the separate limit registers.

### Power targets

| Entity | Default | Description |
|--------|---------|-------------|
| **Charge Power** | 800 W | Power applied when Operating Mode → Charge |
| **Discharge Power** | 800 W | Power applied when Operating Mode → Discharge |

These sliders are passive — they store the target locally and do not send a command to the device by themselves. The power is applied the next time the mode is set to Charge or Discharge. Like Operating Mode, they are not created when the app schedule exists.

> **Note:** 800 W is the observed reliable limit for local TCP control. Higher values may work on some devices but are not guaranteed.

### Trough Charge Target and Day Reserve (vendor-app schedule)

If you schedule the battery in the AECC app, two sliders can adjust that schedule without replacing it:

| Entity | Edits | Appears when the app schedule has |
|--------|-------|-----------------------------------|
| **Trough Charge Target** | Charge SoC of the Troughs slot (e.g. 02:00–05:00 cheap-rate charging) | An enabled Troughs slot |
| **Day Reserve** | Discharge SoC of the Smart Linkage slot that runs up to the Peaks slot (e.g. 05:01–15:59 before a 16:00 peak), the charge held back for the peak | An enabled Peaks slot with a Smart Linkage slot before it |

Each slider changes only that one value on the device; slot times, power and every other app slot are left as they are. The battery keeps running the app schedule itself, so it still works if Home Assistant is down. The sliders are created only if their slot was found when the integration started.

Use them together from an automation: on a sunny day the panels refill the battery before the peak, so it needs less charge overnight and less held back during the day. Lowering only the charge target below the day reserve leaves the battery unable to cover the morning.

A read-only **Schedule** sensor (under the device's diagnostic entities) shows the app schedule. Its state is the slot running now, e.g. `Peaks 16:00-19:00 -> 10%`: the SoC that slot charges to (Troughs) or discharges down to (the others). The `slots` attribute lists every enabled slot with its times, scene, both SoCs and `max_grid_draw_w` (the app's **Max grid-side draw**, the most it may draw from the grid to charge itself off-peak), so templates can read values such as the peak's discharge floor:

```jinja
{{ state_attr('sensor.<device>_schedule', 'slots') | selectattr('scene', 'eq', 'Peaks') | map(attribute='discharge_soc') | first }}
```

The schedule is re-read every 5 minutes, so edits in the app show within that time. The sensor is created when the schedule could be read at startup.

Example at 01:30 from a Solcast forecast. `2` is the solar the house uses directly during the day (kWh), `3.9` the total battery capacity (kWh), `1.5` the solar surplus that refills enough for the peak:

```yaml
automation:
  - alias: Battery - overnight targets from Solcast
    triggers:
      - trigger: time
        at: "01:30:00"
    variables:
      surplus: "{{ [states('sensor.solcast_pv_forecast_forecast_today') | float(0) - 2, 0] | max }}"
      target: "{{ [100 - (surplus / 3.9 * 100) | round(0), 30] | max | int }}"
      reserve: "{{ 30 if surplus >= 1.5 else 50 }}"
    actions:
      - action: number.set_value
        target:
          entity_id: number.<sn>_local_trough_charge_target
        data:
          value: "{{ target }}"
      - action: number.set_value
        target:
          entity_id: number.<sn>_local_day_reserve
        data:
          value: "{{ reserve }}"
      - action: notify.send_message  # optional: report tonight's values
        target:
          entity_id: notify.<your_notify_entity>
        data:
          message: "Overnight charge: {{ target }}%, day reserve: {{ reserve }}%"
```

If the forecast is unavailable, `float(0)` makes the surplus 0, so it charges to 100% and keeps a 50% reserve.

> **Note:** Operating Mode replaces the app schedule's first slot, so it is hidden while these sliders exist.

## Configuration options

After adding a device, open **Settings → Devices & Services → AECC Local (Community) → Configure** to adjust:

| Option | Default | Range | Description |
|--------|---------|-------|-------------|
| Poll interval | 10 s | 5–60 s | How often the integration fetches data from the device |
| Read Modbus telemetry | On | On / Off | Adds the Modbus entities below. Turn it off if your battery stops a charge or discharge started from its app while Home Assistant is connected |

Changes take effect immediately (the integration reloads automatically).

### Changing the device IP

If a device moves to a new IP (for example after re-adding it in the vendor app), the integration normally follows it from its mDNS announcement. If it doesn't, open **Settings → Devices & Services → AECC Local (Community) → ⋮ → Reconfigure** on the entry and enter the new IP. The integration checks that the device answers and reports the same serial, then reloads; entities, history and energy counters are kept. A DHCP reservation in your router stops the IP changing in the first place.

## Diagnostic entities

Each device exposes these diagnostic sensors to help with troubleshooting:

| Sensor | Description |
|--------|-------------|
| Last Successful Update | Timestamp of the most recent successful data fetch |
| Consecutive Poll Failures | Number of failed polls since the last successful response |
| Wi-Fi Signal | Datalogger Wi-Fi strength in dBm, refreshed every 60 seconds. Only created if the device reports it at setup; not all AECC firmware does |

These sensors are hidden by default — enable them under the device's entity list if needed.

### Fault and Modbus telemetry

Some devices also answer read-only Modbus TCP requests on port 8080. The integration tries this once at setup. If the device answers, it adds these entities, refreshed every 30 seconds. On some firmware (reported on TSUN batteries and the ALLPOWERS BS2500 Pro), any Modbus read cancels a charge or discharge that is running; turn off **Read Modbus telemetry** in the options to stop these reads:

| Entity | Description |
|--------|-------------|
| Fault | Binary sensor, on when the device reports a fault (register 65039). Attribute `alarm_flags` is the raw alarm word (65051); the bit meanings are unknown |
| Nominal Power | The inverter's rated power in W (65035); 1200 W on a PS240 |
| Register 65030 / 65031 / 65036 | Unnamed values, disabled by default. On a PS240, 65036 matched PV power in two readings; unconfirmed |

A failed read keeps the last values. Register map from [StekkerDeal/aecc-battery-local](https://github.com/StekkerDeal/aecc-battery-local) (MIT). On a PS240 only this block answers: temperatures (30073) and the device's energy counters (52050, 52080) are refused.

### Restart Data Logger

A **Restart Data Logger** button (under the device's configuration entities) reboots the device's Wi-Fi datalogger over the local connection. Use it when the device stops answering polls but is still on the network. Expect the device to be unreachable for a short while as the logger reboots; the integration reconnects on its own.

> **Note:** this command was found on the AFERIY PS240 (from odryl's Aferiy-PS240-Agile repository, since removed) and hasn't been confirmed on every AECC device. If pressing it has no effect on yours, please [open an issue](https://github.com/vechiato/aecc_local_community/issues).

## HA diagnostics download

Go to **Settings → Devices & Services → AECC Local (Community) → ⋮ → Download diagnostics** to get a full redacted snapshot including:

- Integration version and device identity (host, IP, and serial number redacted)
- Live coordinator state — commanded mode, SOC limits, failure reason, consecutive failures, Wi-Fi signal, Modbus telemetry
- SOC cleaner state — last accepted values and timestamps
- Partial-frame counters — how many incomplete battery-list polls were held and the last reason (unit count only, no serials)
- Last raw poll response
- Fresh control-register dump (registers 3000–3130 read at download time)
- Last 20 control writes with payloads, attempt counts and per-register verify outcomes
- Time of the last datalogger restart and whether it was sent

This makes it easy to diagnose silent register drops or mode changes not sticking without needing shell access to the device.

## Reliability

<details>
<summary>How the integration handles dropouts, bad readings and write failures</summary>

- **Failure tolerance**: the integration holds the last known values for up to 5 consecutive poll failures (or 120 seconds) before marking entities unavailable. Transient network dropouts no longer cause flapping.
- **Offline at startup**: if the device doesn't answer when Home Assistant starts (for example after a power cut, when Home Assistant boots before the battery), setup is retried automatically until it does, with no reload needed.
- **SOC cleaning**: battery state-of-charge readings are validated against observable physics. Readings of 0% during active charge or discharge cycles, and impossible rate-of-change jumps, are rejected and replaced with the last accepted value.
- **Startup SOC guard**: for the first 60 seconds after startup, a 0% battery reading with nothing earlier to compare against is held back and the sensor shows unknown. Some devices report a false 0% for 15–20 seconds while warming up. A battery that really is empty shows 0% once the window passes.
- **Partial battery-list protection**: if a poll returns an empty battery list or omits a unit it previously reported, the last good data is kept for up to 3 polls. If the change persists, it's accepted as real (unit removed or replaced). A unit that reports without its SoC keeps its last value.
- **Missing units show unavailable**: a battery unit absent from the device's report shows as unavailable instead of dropping to 0. Its entities are kept; delete them manually if the unit was permanently removed.
- **Restart during a reporting gap**: if Home Assistant starts while a unit is temporarily missing, its known sensors are restored from the entity registry and resume when the unit reports again, with no reload needed.
- **Write verification**: every control register write is verified by reading the register back after 0.5 seconds. Mismatches are logged as warnings. All writes are recorded in a rolling audit trail (last 20) visible in the diagnostics download.
- **Write retries**: a write the device doesn't confirm is re-sent up to 2 more times, which covers the device's periodic connection resets. Retries stop early if the device looks unreachable, so a real outage fails fast. Writes run one at a time in the order they were made, so a re-sent write can never overwrite a newer one. If another write is already waiting, the read-back check for the earlier one is skipped, because it would read the newer value.
- **IP changes are followed**: if a device comes back on a new IP (e.g. after re-adding it in the vendor app), its mDNS announcement updates the stored address and the integration reloads on its own.
- **Connection resilience**: after a TCP error the integration waits before reconnecting, starting at 2 seconds and doubling up to 60 seconds during a sustained outage, then back to 2 seconds once the device answers. The old socket is always closed before a new one opens, since some firmware only serves one client at a time. After 3 requests in a row get no reply, the socket is assumed dead and replaced.
- **One request at a time**: polls and control writes share one socket and take turns, so they can't read each other's replies. Each reply is matched to its request by serial number, and a late reply to an earlier request is discarded instead of being taken as the answer to the next one.

</details>

## Notes

- Requires the device to be on the same local network
- [docs/REGISTERS.md](docs/REGISTERS.md) is a reference copy of the inverter register map from [makstech/esphome-aecc](https://github.com/makstech/esphome-aecc) (GPL-3.0). Its addresses are the inverter's own Modbus registers, not the datalogger registers this integration uses

## License

MIT, see [LICENSE](LICENSE). Parts are ported from other MIT-licensed projects; their notices are in [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES). The reference document [docs/REGISTERS.md](docs/REGISTERS.md) is GPL-3.0, see [docs/LICENSE-GPL-3.0](docs/LICENSE-GPL-3.0).
