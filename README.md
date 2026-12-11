# Circadian Learner

A Home Assistant custom integration for adaptive circadian lighting with online machine learning and ambient illuminance gatekeeping. Built exclusively on Python's standard library and native Home Assistant helpers.

## Features

- **Seasonal Solar Phase Engine:** Normalizes daily curves against `sun.sun` (`next_dawn` / `next_dusk`) with a raised-cosine brightness trapezoid and half-sine color temperature arch.
- **Bucketless Gaussian Kernel Learning:** Learns per-zone brightness and Kelvin offsets independently from manual adjustments after a 15-second debounce and 120-second dwell check, using confidence-damped Nadaraya–Watson regression and local neighborhood decay.
- **Adaptive Lux Gatekeeper:** Exposes `binary_sensor.<zone>_lighting_needed` with hysteresis, a freshness-aware post-off unlatch delay (5–10 s), and optional latch-holding entities for uncontrolled lights to gate mmWave occupancy automations, continuously tuning its lux threshold from human turn-on/turn-off behavior.
- **Hardware-Aware Dispatch:** Batches Matter/ESPHome `light.turn_on` calls, respects per-bulb Kelvin limits, falls back to RGB conversion when `color_temp` is unsupported, and tracks `Context` IDs and physical remote triggers (`manual_triggers`).

## Installation

### HACS / Marketplace (Custom Repository)
1. Open **HACS** (or **Marketplace**) in Home Assistant.
2. Select **⋮ → Custom repositories**, enter this repository's URL, and choose **Integration**.
3. Search for **Circadian Learner**, download it, and restart Home Assistant.
4. Go to **Settings → Devices & Services → + Add Integration** and search for **Circadian Learner**.

### Manual
Copy `custom_components/circadian_learner` into your Home Assistant `/config/custom_components/` directory, restart Home Assistant, and add the integration via the UI.

## Entities

Each configured zone creates a device exposing:

| Entity | Purpose |
| :--- | :--- |
| `binary_sensor.<zone>_lighting_needed` | Gatekeeper condition (`on` when ambient lux is below threshold or lights are active). |
| `switch.<zone>_adaptive_lighting` | Master toggle for automatic circadian updates and override tracking. |
| `switch.<zone>_sleep_mode` | Locks the zone to fixed nightlight brightness/Kelvin and pauses learning. |
| `button.<zone>_resync_zone` | Clears active overrides/timers and transitions active bulbs back to autopilot. |
| `number.<zone>_lux_threshold` | Live view and manual override for the learned illuminance threshold (`lx`). |

## Dashboard card

The integration ships a Lovelace card that plots each zone's **base curve**, the
**learned (adapted) curve** and the stored **override points** for brightness and
colour temperature. It is loaded automatically: no resource to add, no HACS frontend
plugin. Add it from the card picker ("Circadian Curve") or in YAML:

```yaml
type: custom:circadian-curve-card
entity: switch.living_room_adaptive_lighting  # any entity of the zone; optional with one zone
x_axis: time                # time (today's clock) | phase (solar phase 0–1)
y_axis: auto                # auto (fit to curves and points) | full (0–100 %, zone Kelvin range)
charts: [brightness, kelvin]
show_points: true
title: Living room          # optional, defaults to the zone name
```

Point opacity reflects the point's current kernel weight; night is shaded. Hover a
curve for base/learned values, or a point for the value that was set. The card
updates live whenever the learner records an override, resets, or the zone's options
change. Series colours can be themed with `--circadian-brightness-color` and
`--circadian-kelvin-color`.

Data comes over the websocket API (`circadian_learner/subscribe_curve`,
`circadian_learner/curve`, `circadian_learner/zones`), not entity attributes, so
nothing is written to the recorder.

## Services

- `circadian_learner.resync_zone`: Clears active overrides and resynchronizes active lights in a target zone.
- `circadian_learner.reset_learning`: Resets learned brightness/Kelvin override points and/or restores the default `3.0 lx` gatekeeper threshold.