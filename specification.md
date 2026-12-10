# Engineering Specification: `circadian_learner` (Home Assistant Custom Integration)

## 1. System Overview & Constraints

* **Domain:** `circadian_learner`
* **Location:** `custom_components/circadian_learner/`
* **Target Runtime:** Home Assistant Core (`asyncio` event loop), `iot_class: calculated`, `config_flow: true`, `dependencies: ["sun"]`.
* **Dependency Constraint:** Zero external ML/scientific libraries (`numpy`, `scipy`, `scikit-learn`, `pandas` are strictly forbidden). Use only Python standard library (`math`, `statistics`, `datetime`, `collections`) and native Home Assistant helpers (`DataUpdateCoordinator`, `Store`, `color_util`, `async_track_state_change_event`, `async_call_later`, `get_astral_event_date`).
* **Target Hardware Profile:**
* Matter CCT bulbs (e.g., KAJPLATS, `ColorMode.COLOR_TEMP`).
* Matter RGB+CCT bulbs (e.g., KAJPLATS, `ColorMode.COLOR_TEMP`, `ColorMode.HS` / `ColorMode.XY`).
* Custom ESPHome CCT lightbars (`ColorMode.COLOR_TEMP`).
* ESPHome ambient illuminance sensors (`device_class: illuminance`, e.g., BH1750 with `0.1 lx` precision, potentially mounted behind diffusers reading `0.0–20.0 lx` with thresholds in the `1.0–5.0 lx` range). Reporting is filtered on-device: a 7-sample sliding median (`send_every: 1`) followed by `or: [delta: 10%, heartbeat: 60s]`. A step change is therefore reported within **~5 s**, while a reading that changes by less than 10% is only re-sent by the 60 s heartbeat. Consequently, **absence of an update after the median lag means the last reported value is within ~10% of the true value.**
* External mmWave occupancy radar automations that trigger `light.turn_on` / `light.turn_off`.
* Physical wireless remotes/buttons (`sensor.*_action`, `event.*`, `input_button.*`) triggering user-authored toggle/dimmer automations.

---

## 2. File & Directory Architecture

```text
custom_components/circadian_learner/
├── manifest.json          # Integration metadata, dependencies: ["sun"], config_flow: true
├── const.py               # Domain constants, defaults, deadbands, safety clamps, timing constants
├── config_flow.py         # Multi-entry ConfigFlow & OptionsFlow for room/zone mapping & tuning
├── __init__.py            # Entry setup/unload, Store init, service registration (reset_learning, resync_zone)
├── coordinator.py         # 60s DataUpdateCoordinator: solar phase, curves; event-driven lux gatekeeper & latch
├── controller.py          # Light/trigger/service-call listeners, Matter/ESPHome dispatch, Context ID tracking,
│                          #   override state machine, 15s debounce → 120s dwell pipelines, lux learning triggers
├── learner.py             # Gaussian kernel curve store/estimator & lux threshold EMA (persisted via Store)
├── binary_sensor.py       # Exposes binary_sensor.<zone>_lighting_needed
├── switch.py              # Exposes switch.<zone>_adaptive_lighting and switch.<zone>_sleep_mode
├── button.py              # Exposes button.<zone>_resync_zone (clears overrides and resumes autopilot)
├── number.py              # Exposes number.<zone>_lux_threshold (live view/adjustment of learned threshold)
├── services.yaml          # Service schemas for reset_learning and resync_zone
└── translations/en.json   # Config/options flow and entity name strings
```

---

## 3. Configuration & UI (`config_flow.py`)

### 3.1 Multi-Entry Architecture

Each `ConfigEntry` represents one independent logical zone (e.g., `brightness1 -> light1, light2`, `brightness2 -> light3`). Users add multiple zones via **Settings → Devices & Services → Add Integration**. Saving the options flow reloads the entry.

### 3.2 Tier 1: Initial Setup (`async_step_user`)

| Key | Selector | Required | Default | Validation / Notes |
| --- | --- | --- | --- | --- |
| `zone_name` | `TextSelector()` | Yes | — | Must be non-empty. Unique ID = `zone_name.strip().lower()`. Used for device & entity naming. |
| `lights` | `EntitySelector(domain="light", multiple=True)` | Yes | — | Target lights controlled by this zone (at least one; de-duplicated). |
| `sensors` | `EntitySelector(domain="sensor", device_class="illuminance", multiple=True)` | Yes | — | Illuminance sensors gating automated turn-ons (at least one; de-duplicated). |
| `aggregation` | `SelectSelector(["min", "geomean", "mean", "median"])` | No | `"min"` | Multi-sensor aggregation function (`min` prevents dark corners; `geomean` is computed as $\exp\!\big(\tfrac{1}{n}\sum \ln(1+L_i)\big) - 1$ so `0 lx` readings are valid). |
| `min_kelvin` | `NumberSelector(min=1800, max=6500, step=100, unit="K")` | No | `2700` | Nighttime color temperature floor $T_{\min}$. |
| `max_kelvin` | `NumberSelector(min=1800, max=6500, step=100, unit="K")` | No | `5500` | Midday color temperature peak $T_{\max}$ (must be $\ge$ `min_kelvin`). |
| `min_brightness` | `NumberSelector(min=1, max=100, step=1, unit="%")` | No | `15` | Nighttime brightness floor $B_{\min}$. |
| `max_brightness` | `NumberSelector(min=1, max=100, step=1, unit="%")` | No | `100` | Daytime plateau brightness $B_{\max}$ (must be $\ge$ `min_brightness`). |

The initial lux threshold is not configurable at setup; every zone starts at `DEFAULT_LUX_THRESHOLD = 3.0 lx` and is then learned or edited via `number.<zone>_lux_threshold`.

### 3.3 Tier 2: Zone Tuning (`OptionsFlow` — "Configure")

All Tier 1 fields (except `zone_name`) plus the following tunable parameters (stored in `entry.options`, falling back to defaults):

| Key | Selector | Default | Mathematical / Operational Role |
| --- | --- | --- | --- |
| `manual_triggers` | `EntitySelector(multiple=True)` | `[]` | Physical remote/button entities (`sensor.*_action`, `event.*`, `input_button.*`) whose triggered automations count as human input. |
| `latch_entities` | `EntitySelector(domain=["light","switch"], multiple=True)` | `[]` | Uncontrolled lights/switches (e.g. an RGB accent light) that brighten the zone's sensors. They hold `lighting_needed` `ON` but never block the `OFF` → `ON` transition; never controlled or learned from. Entities already in `lights` are dropped. |
| `phi_1` | `NumberSelector(min=0.00, max=0.95, step=0.01)` | `0.00` | Morning brightness brighten ramp start (dawn = `0.00`). |
| `phi_2` | `NumberSelector(min=0.01, max=0.96, step=0.01)` | `0.12` | Daytime brightness plateau start (late morning). |
| `phi_3` | `NumberSelector(min=0.02, max=0.98, step=0.01)` | `0.45` | Evening brightness dim ramp start (must satisfy $0 \le \phi_1 < \phi_2 < \phi_3 < \phi_4 < 1$). |
| `phi_4` | `NumberSelector(min=0.05, max=0.99, step=0.01)` | `0.62` | Night brightness floor reached ($>0.50$ extends brightness past dusk). |
| `spread_minutes` | `NumberSelector(min=15, max=180, step=5, unit="min")` | `45` | Gaussian kernel width $\sigma = \text{spread\_minutes} / 1440.0$. |
| `learning_speed` | `SelectSelector(["slow", "balanced", "fast"])` | `"balanced"` | Maps `"slow"` $\to 0.15$, `"balanced"` $\to 0.25$, `"fast"` $\to 0.40$ for both $\gamma$ and $\alpha_{\text{lux}}$. |
| `damping_c` | `NumberSelector(min=0.10, max=1.00, step=0.05)` | `0.25` | Confidence damping regularization constant $c$. |
| `sleep_brightness` | `NumberSelector(min=1, max=30, step=1, unit="%")` | `10` | Fixed brightness when `sleep_mode` switch is `ON`. |
| `sleep_kelvin` | `NumberSelector(min=1800, max=3000, step=100, unit="K")` | `2700` | Fixed color temp when `sleep_mode` switch is `ON`. |
| `override_timeout_min` | `NumberSelector(min=0, max=720, step=15, unit="min")` | `240` | Auto-clears manual overrides after $N$ min (`0` = hold until `OFF`). |

### 3.4 Tier 3: Hardcoded Internal Constants (`const.py`)

* `UPDATE_INTERVAL_SEC = 60` (coordinator tick: solar phase, targets, drift sync)
* `INITIAL_TURN_ON_TRANSITION = 0.5` (seconds)
* `PERIODIC_DRIFT_TRANSITION = 10.0` (seconds)
* `RESYNC_TRANSITION = 1.5` (seconds)
* `MATTER_SETTLING_BUFFER = 2.0` (seconds)
* `MANUAL_TRIGGER_TTL_SEC = 2.0` (seconds)
* `DEBOUNCE_SEC = 15.0` (seconds)
* `DWELL_TIME_SEC = 120.0` (seconds)
* `AUTO_OFF_LEARNING_WINDOW_SEC = 180.0` (seconds)
* `UNLATCH_COOLDOWN_SEC = 10.0` (seconds; upper bound on the post-off settle wait — covers the ~5 s median lag plus bulb fade-out and margin)
* `MIN_UNLATCH_SETTLE_SEC = 5.0` (seconds; minimum post-off wait before unlatching)
* `SENSOR_POST_OFF_MARGIN_SEC = 2.0` (seconds; a sensor update counts as "fresh" only if received this long after all lights went off)
* `DARK_CONFIRM_SEC = 5.0` (seconds; $L_{\text{agg}} < L_{\text{th}}$ must persist this long before `lighting_needed` turns `ON`)
* `BRIGHTNESS_DEADBAND_PCT = 0.8` (%)
* `KELVIN_DEADBAND = 25` (K)
* `DROPOUT_WEIGHT_MIN = 0.20` ($w_{\min}$)
* `MAX_STORED_POINTS = 500`
* `EPSILON = 1e-9`
* `MIN_LUX_THRESHOLD = 0.2`, `MAX_LUX_THRESHOLD = 500.0`, `DEFAULT_LUX_THRESHOLD = 3.0`
* `PLAUSIBILITY_GATE_MULTIPLIER = 2.0` ($k$)
* Controller-local drift tolerances (`controller.py`): `DRIFT_BRIGHTNESS_TOLERANCE_PCT = 0.5`, `DRIFT_KELVIN_TOLERANCE = 15.0`, `DRIFT_RGB_TOLERANCE = 2`.

---

## 4. Exposed Entities & Services

All entities for a zone are grouped under a single Home Assistant `DeviceInfo` (`identifiers={(DOMAIN, entry.entry_id)}`, `name=zone_name`, `manufacturer="Circadian Learner"`, `model="Adaptive Circadian Zone"`).

1. **`binary_sensor.<zone>_lighting_needed`**
* **Device Class:** none (icon `mdi:lightbulb-auto`).
* **Behavior:** Gatekeeper condition for external mmWave automations. Computes $L_{\text{agg}}$ (rounded to `0.1 lx`) across available sensors (ignoring `unknown`/`unavailable`/non-numeric/negative values; if all sensors are unavailable, evaluates to `True`). Evaluated event-driven on every sensor state change, on zone/latch light transitions, and on each 60 s tick.
* **State Machine:**
* **Turn `ON`:** When `is_on == False` and $L_{\text{agg}} < L_{\text{th}}$ continuously for `DARK_CONFIRM_SEC = 5 s` (immediately, without confirmation, after a lux threshold change or when all lights go off while `OFF`). Snapshots $L_{\text{pre\_on}} = L_{\text{agg}}$.
* **Latch:** Remains `True` unconditionally while **any** light in `zone.lights` is `on`. While any zone light is on the state is frozen in **both** directions.
* **Hold-ON Latch (`latch_entities`):** While `lighting_needed == True`, remains `True` while any `latch_entities` entity is `on`; the unlatch settle wait starts only once all zone lights **and** latch entities are `off`. While `lighting_needed == False`, latch entities do **not** freeze the state — the dark-confirmation check keeps running (an extra light can only raise $L_{\text{agg}}$, so $L_{\text{agg}} < L_{\text{th}}$ is still conclusive).
* **Turn `OFF`:** Requires all zone lights and latch entities `off`, $L_{\text{agg}} > L_{\text{unlatch}} = L_{\text{th}} + \max(0.5,\; 0.25 \cdot L_{\text{th}})$, **AND** the post-off readings to have settled. With $t_{\text{off}}$ = moment the last light went off, settled means:
  * never before $t_{\text{off}} + 5\text{ s}$ (`MIN_UNLATCH_SETTLE_SEC`);
  * between $5\text{ s}$ and $10\text{ s}$: every available sensor has sent a state update at or after $t_{\text{off}} + 2\text{ s}$ (fast path);
  * from $t_{\text{off}} + 10\text{ s}$ (`UNLATCH_COOLDOWN_SEC`): unconditionally — a sensor that stayed silent changed by less than its 10% delta filter, which is inside the $\ge 25\%$ unlatch hysteresis.
  * Re-checks are scheduled by timer, so unlatching does not depend on a further sensor update arriving.
* **Startup:** `True` if any zone light or latch entity is on (cannot distinguish ambient from self-blinding), else $L_{\text{agg}} < L_{\text{th}}$ (or `True` if no sensor is available).
* **Extra State Attributes:** `aggregated_lux`, `lux_threshold`, `unlatch_threshold`, `pre_on_lux`, `any_light_on`, `latch_entity_holding`, `aggregation_mode`.

2. **`switch.<zone>_adaptive_lighting`**
* **Default State:** `ON` (restored via `RestoreEntity`).
* **Behavior:** Master toggle for automatic circadian updates. Turning `OFF` halts automatic light commands, cancels all pending debounce/dwell timers, and clears active overrides. Turning `ON` does the same clearing and immediately applies current targets to active lights (`transition: 0.5s`).
* **Extra State Attributes:** `solar_phase`, `target_brightness_pct`, `target_kelvin`, `learned_lux_threshold`, `active_brightness_overrides`, `active_kelvin_overrides`, `brightness_points_count`, `kelvin_points_count`.

3. **`switch.<zone>_sleep_mode`**
* **Default State:** `OFF` (restored via `RestoreEntity`).
* **Behavior:** When `ON`, sets zone target to `(sleep_brightness, sleep_kelvin)`, cancels pending timers, clears all existing manual overrides, applies the nightlight profile immediately to any active lights (`transition: 0.5s`), and suspends all learning (curve and lux) until turned `OFF`. Turning `OFF` re-applies circadian targets to active lights (`transition: 1.5s`) if `adaptive_lighting` is `ON`.

4. **`button.<zone>_resync_zone`**
* **Purpose:** Resynchronizes the zone back to autopilot without requiring lights to be turned off and on again.
* **Behavior on Press (`async_press`):**
* Cancels all pending 15s debounce timers, 120s curve dwell timers and 120s upward-lux dwell timers for the zone.
* Clears `brightness_override[id] = False`, `kelvin_override[id] = False`, and any override timestamps for all lights in `zone.lights`.
* Immediately applies current coordinator `(brightness, kelvin)` targets to all currently `on` lights in the zone using a smooth `transition: 1.5s` (even if a bulb was previously in RGB/HS color mode, returning it to white circadian control).

5. **`number.<zone>_lux_threshold`**
* **Range:** `min=0.2`, `max=500.0`, `step=0.1`, `unit_of_measurement="lx"`, `mode="box"`.
* **Behavior:** Reflects live $L_{\text{th}}$ from `learner.py` and allows manual adjustment from dashboards. Edits take effect immediately (the gatekeeper is re-evaluated without dark confirmation) and are persisted to `.storage` with a 2 s delayed save.

6. **Custom Services (`services.yaml`):**
* Both services target a zone via `entry_id`, `entity_id` (any entity of the zone, or one of its lights/sensors) or `device_id`; with no target and exactly one zone loaded, that zone is used.
* `circadian_learner.resync_zone`: Programmatic equivalent of pressing `button.<zone>_resync_zone`.
* `circadian_learner.reset_learning`: `reset_curves` (`bool`, default `True`), `reset_lux_threshold` (`bool`, default `True`). Clears stored override points and/or resets $L_{\text{th}}$ to `3.0 lx`, persisting to `.storage`, then re-applies targets to active lights (respecting overrides) when curves were reset.

---

## 5. Mathematical Engine (`coordinator.py`)

### 5.1 Normalized Seasonal Solar Phase $\phi(t) \in [0, 1)$

Computed every 60s. Dawn/dusk instants are computed for the local calendar date with `get_astral_event_date(hass, "dawn"|"dusk", date)` (using yesterday's dusk before today's dawn and tomorrow's dawn after today's dusk), giving the active interval $[t_{\text{dawn}}, t_{\text{dusk}})$ or $[t_{\text{dusk}}, t_{\text{next\_dawn}})$ around current UTC time $t$:

$$\phi(t) = \begin{cases} 0.5 \cdot \dfrac{t - t_{\text{dawn}}}{t_{\text{dusk}} - t_{\text{dawn}}}, & t \in [t_{\text{dawn}}, t_{\text{dusk}}), \\ 0.5 + 0.5 \cdot \dfrac{t - t_{\text{dusk}}}{t_{\text{next\_dawn}} - t_{\text{dusk}}}, & t \in [t_{\text{dusk}}, t_{\text{next\_dawn}}). \end{cases}$$

*(Fallbacks, in order, when astral events are undefined (e.g. polar day/night): reconstruct the interval from `sun.sun` `next_dawn` / `next_dusk` attributes; otherwise $\phi(t) = \text{seconds\_since\_local\_midnight} / 86400.0$.)*

### 5.2 Baseline Curves

* **Color Temperature $T_{\text{base}}(\phi)$ (Half-Sine Daytime Arch):**

$$T_{\text{base}}(\phi) = \begin{cases} T_{\min} + (T_{\max} - T_{\min}) \sin(2\pi \phi), & \phi \in [0, 0.5), \\ T_{\min}, & \phi \in [0.5, 1.0). \end{cases}$$

* **Brightness $B_{\text{base}}(\phi)$ (Raised-Cosine / Tukey Trapezoid):**
Given $0 \le \phi_1 < \phi_2 < \phi_3 < \phi_4 < 1$:

$$B_{\text{base}}(\phi) = \begin{cases} B_{\min}, & \phi \in [0, \phi_1) \cup [\phi_4, 1.0), \\ B_{\min} + \dfrac{B_{\max} - B_{\min}}{2}\!\left(1 - \cos\!\left(\pi \dfrac{\phi - \phi_1}{\phi_2 - \phi_1}\right)\right), & \phi \in [\phi_1, \phi_2), \\ B_{\max}, & \phi \in [\phi_2, \phi_3), \\ B_{\min} + \dfrac{B_{\max} - B_{\min}}{2}\!\left(1 + \cos\!\left(\pi \dfrac{\phi - \phi_3}{\phi_4 - \phi_3}\right)\right), & \phi \in [\phi_3, \phi_4). \end{cases}$$

### 5.3 Target Computation

$$T_{\text{raw}}(\phi) = \operatorname{clamp}\!\left(T_{\text{base}}(\phi) + \hat{\delta}_T(\phi),\; T_{\min},\; T_{\max}\right)$$

$$B_{\text{target}}(\phi) = \operatorname{clamp}\!\left(\operatorname{round}\!\left(B_{\text{base}}(\phi) + \hat{\delta}_B(\phi)\right),\; 1,\; 100\right)$$

*(When `sleep_mode` is `ON`, bypass curves and output $T_{\text{raw}} = T_{\text{sleep}}$, $B_{\text{target}} = B_{\text{sleep}}$.)*

---

## 6. Bucketless Gaussian Kernel & Threshold Learner (`learner.py`)

### 6.1 Persistence Schema (`Store`)

Stored via `homeassistant.helpers.storage.Store(hass, version=1, key=f"circadian_learner.{entry_id}")` (deleted when the config entry is removed):

```json
{
  "profile": "default",
  "lux_threshold": 3.0,
  "brightness_overrides": [
    {"phi": 0.4125, "delta": -15.0, "weight": 1.0}
  ],
  "kelvin_overrides": [
    {"phi": 0.6850, "delta": -300.0, "weight": 1.0}
  ]
}
```

* `brightness_overrides` ($\mathcal{D}_B$) and `kelvin_overrides` ($\mathcal{D}_T$) are stored and updated **completely independently** so adjusting one axis never decays or shifts the other.
* On load, $L_{\text{th}}$ is clamped to $[0.2, 500.0]$ and malformed points are dropped.

### 6.2 Curve Inference (Confidence-Damped Nadaraya–Watson Estimator)

For circular distance $d_{\circ}(\phi, \phi_i) = \min(\vert{}\phi - \phi_i\vert{},\; 1.0 - \vert{}\phi - \phi_i\vert{})$ and Gaussian kernel $K_{\sigma}(d) = \exp\!\left(-\frac{d^2}{2\sigma^2}\right)$ where $\sigma = \text{spread\_minutes} / 1440.0$:

$$W(\phi) = \sum_{i=1}^{M} w_i \, K_{\sigma}\!\left(d_{\circ}(\phi, \phi_i)\right), \qquad \hat{\delta}(\phi) = \frac{W(\phi)}{c + W(\phi)} \cdot \frac{\sum_{i=1}^{M} w_i \, K_{\sigma}\!\left(d_{\circ}(\phi, \phi_i)\right) \delta_i}{W(\phi) + \epsilon}.$$

### 6.3 Curve Recording, Local Neighborhood Decay & Dropout Pruning

1. **Noise Filters (Per Bulb, Per Axis — implemented in `controller.py`):**
* **15s Debounce:** Rapid slider adjustments or repeated remote dimmer taps restart a 15s timer. The phase $\phi_0$ and un-overridden baseline $X_{\text{base}}(\phi_0)$ (for Kelvin, clamped to the bulb's range) are recorded at the first adjustment; the final settled user value $X_{\text{user}}$ is captured.
* **120s Dwell Check:** After the 15s debounce settles, schedule a 120s verification timer. Commit the override **only if**, after 120s, the bulb is still `on`, its override flag for that axis is still set (not resynced/expired), `adaptive_lighting` is `ON` and `sleep_mode` is `OFF`.
* The observed delta is $\delta_{\text{new}} = X_{\text{user}} - X_{\text{base}}(\phi_0)$ (unscaled).

2. **Multi-Bulb Weighting, Local Decay & Pruning on Commit:** In a zone with $N$ bulbs, each single-bulb observation carries $1/N$ of the influence of a whole-zone change:
* Decay existing points in that axis's list proportionally to proximity:

$$w_i \leftarrow w_i \cdot \left(1 - \frac{\gamma}{N} \, K_{\sigma}\!\left(d_{\circ}(\phi_{\text{new}}, \phi_i)\right)\right).$$

* Prune all points where $w_i < \min(0.20,\; 0.5/N)$ (`DROPOUT_WEIGHT_MIN`, relaxed so fresh $1/N$ points survive).
* Append `{"phi": round(phi_new, 5), "delta": round(delta_new, 2), "weight": 1/N}`. Cap total list at `500` highest-weight entries (ties keep the newer point).

### 6.4 Gatekeeper Lux Threshold Learning

* **Ambient History:** The coordinator keeps the last 8 lux samples taken while **no zone light** was on (`_lux_history`). "Ambient lux before $t$" = the latest such sample at least 2 s before $t$ (falling back to the oldest sample, then the current $L_{\text{agg}}$). Latch entities do not exclude samples — their contribution biases ambient readings upward, which only makes downward updates more conservative.
* **Pre-Turn-On Snapshot $L_{\text{pre\_on}}$:** Set to $L_{\text{agg}}$ when `lighting_needed` transitions `OFF` $\to$ `ON`, and overwritten with the ambient lux before turn-on whenever a zone light transitions `off` $\to$ `on` via non-human automation while `lighting_needed == ON` and no other zone light was already `on`. Cleared when `lighting_needed` unlatches.
* **Update Rules** with proportional margin $\Delta L(L) = \max(0.2,\; 0.15 \cdot L)$ and plausibility gate $L_{\text{gate}} = \max(L_{\text{th}} + 1.0,\; 2.0 \cdot L_{\text{th}})$. Updates are one-directional: an upward update is skipped if $L_{\text{target}} \le L_{\text{th}}$, a downward update if $L_{\text{target}} \ge L_{\text{th}}$. No updates while `sleep_mode` is `ON`.
1. **Too Dark (Upward Update):** Triggered when a human-initiated action turns a zone light `on` while `lighting_needed == OFF` and `sleep_mode == OFF`. Let $L_{\text{amb}}$ = ambient lux before the turn-on; skip if $L_{\text{amb}} > L_{\text{gate}}$. Commit only if the light is still `on` after the **120s dwell check**:

$$L_{\text{target}} = \min\!\left(500.0,\; L_{\text{amb}} + \Delta L(L_{\text{amb}})\right).$$

2. **Too Bright (Downward Update):** Triggered when a human-initiated action turns a light `off` within **180 seconds** of an automated turn-on and valid $L_{\text{pre\_on}}$ exists:

$$L_{\text{target}} = \max\!\left(0.2,\; L_{\text{pre\_on}} - \Delta L(L_{\text{pre\_on}})\right).$$

3. **EMA Step:**

$$L_{\text{th}}^{(n)} = \operatorname{round}_{0.1}\!\left(\operatorname{clamp}\!\left(L_{\text{th}}^{(n-1)} + \alpha_{\text{lux}} \cdot \left(L_{\text{target}} - L_{\text{th}}^{(n-1)}\right),\; 0.2,\; 500.0\right)\right).$$

After any threshold change the gatekeeper is re-evaluated immediately (no dark confirmation).

---

## 7. Hardware Adaptation & Event Controller (`controller.py`)

### 7.1 Hardware Dispatch Rules

* **Per-Bulb Kelvin Clamping:** Clamp $T_{\text{raw}}$ individually to each bulb's `min_color_temp_kelvin` and `max_color_temp_kelvin` attributes (falling back to the zone's $T_{\min}/T_{\max}$) before sending commands and before comparing expected vs. actual states in override detection.
* **Color Mode Routing:**
* If `ColorMode.COLOR_TEMP` in `supported_color_modes`: send `color_temp_kelvin`.
* Else if RGB/HS/XY/RGBW/RGBWW supported: convert via `color_util.color_temperature_to_rgb()` and send `rgb_color`.
* `brightness_pct` is only sent to bulbs that support brightness.
* **Command Batching:** Group bulbs sharing identical `(brightness_pct, color mode, color value)` into a single `light.turn_on` call (`entity_id: [...]`) to minimize Matter-over-Thread radio traffic.
* **Drift Skipping (periodic tick only):** Skip a value if the bulb is already within `0.5 %` brightness, `15 K` (in `COLOR_TEMP` mode) or `2` per RGB channel of the target.
* **Context & Settling Window:** Attach a unique `Context()` to every service call and record `context.id` in an expiring set (TTL $\max(\text{transition} + 7\text{ s},\; 15\text{ s})$). Set `settling_until[id] = now + transition + 2.0s` for each targeted bulb.

### 7.2 Human Action Classification (`manual_triggers`)

To support physical Zigbee/Matter remotes and buttons that trigger Home Assistant automations (which assign a non-null `event.context.parent_id` to downstream `light.*` state changes):

* Subscribe via `async_track_state_change_event` to all entities configured in `manual_triggers`. Whenever one changes state, record its `event.context.id` in an expiring `human_trigger_contexts` dictionary with a `2.0s` TTL (`MANUAL_TRIGGER_TTL_SEC`).
* Listen to `call_service` events for the `light` and `scene` domains (ignoring the integration's own contexts):
* If the call's `parent_id` is a human trigger context, propagate: add the call's own `context.id` to `human_trigger_contexts` (covers automation → script → light hops).
* If the call has no `user_id` and is not human-propagated, record it as an automated service context (5 s TTL).
* If the call is `scene.turn_on`, or `light.turn_on` carrying any explicit key (`brightness`, `brightness_pct`, `brightness_step(_pct)`, `color_temp_kelvin`, `rgb(w|ww)_color`, `hs_color`, `xy_color`, `color_name`, `profile`, `effect`), record it as an explicit-scene context for its target lights (5 s TTL).
* **Circadian Pass-Through Exception:** A `light.turn_on` whose only explicit keys are `brightness_pct` and/or `color_temp_kelvin`, with values within `0.8 %` / `25 K` of the zone's current `target_brightness` / `target_kelvin`, is **not** recorded as explicit. This lets automations turn lights on directly at the circadian targets (read from the adaptive lighting switch's `target_brightness_pct` / `target_kelvin` attributes) to avoid a flash at the bulb's last level, while keeping normal turn-on bookkeeping and autopilot.
* Helper `is_human_action(event) -> bool` returns `True` if:
* `event.context.user_id` is set (HA UI / app), **OR**
* `event.context.id` or `event.context.parent_id` is in `human_trigger_contexts`, **OR**
* the change is device-initiated: `parent_id is None` and `context.id` was not seen as an automated service call (e.g. a physical wall switch or directly bound remote).
* All other changes — notably presence/occupancy (mmWave) automations — are non-human, so automated room-vacant turn-offs never trigger downward lux threshold learning.

### 7.3 State Transition Matrix (`async_track_state_change_event`)

* **Startup Initialization:** On setup, each light already `on` gets `brightness_override[id] = True` if its brightness differs from the target by more than `0.8 %`, and `kelvin_override[id] = True` if (in `COLOR_TEMP` mode) its Kelvin differs from the clamped target by more than `25 K`, or if it is in an RGB mode (CCT-capable bulb, or RGB-only bulb whose color diverges from circadian white). If no coordinator data exists yet, both overrides are set. Restarts therefore never cause sudden jumps on manually adjusted lights.
* **Transition Evaluation Order:**
1. **Self-Triggered:** If `event.context.id` or `event.context.parent_id` is in `app_context_ids` $\to$ ignore.
2. **Transition `any` $\to$ `off`** (never blocked by settling): Clear both overrides and timestamps, cancel the bulb's debounce/dwell timers. If `is_human_action(event)`, `sleep_mode == OFF`, `now - last_auto_on[id] <= 180s` and $L_{\text{pre\_on}}$ exists, trigger the downward lux threshold update. If all zone lights are now `off`, notify the coordinator to begin the unlatch settle wait (§4.1).
3. **Transition `off` / `unavailable` / `unknown` $\to$ `on`** (never blocked by settling):
* Clear overrides (`False`), cancel the bulb's timers.
* **Explicit Scene:** If the change stems from an explicit-scene context (§7.2), **or** a `COLOR_TEMP`-capable bulb turned on in an RGB color mode $\to$ set `brightness_override[id] = True`, `kelvin_override[id] = True` (do not overwrite, do not learn) and stop.
* Otherwise (human UI/remote turn-on or bare automation turn-on):
* If `not human` and `lighting_needed == ON`: set `last_auto_on[id] = now`; if no other zone light was on, snapshot $L_{\text{pre\_on}}$ (§6.4).
* If `human` and `lighting_needed == OFF` and `sleep_mode == OFF`: start 120s dwell timer for upward lux threshold learning.
* If `adaptive_lighting` is `ON`: immediately apply current target (`transition: 0.5s`, ignoring overrides, skipping axes already within drift tolerance so a turn-on that already carried the targets sends no redundant command).

4. **Transition `on` $\to$ `on` (Attribute Change):**
* Ignore if `adaptive_lighting` is `OFF` or `not is_human_action(event)`.
* **Settling:** A change carrying a `user_id` clears `settling_until[id]` and is processed; any other change while `now < settling_until[id]` is ignored (device echo of our own transition).
* **RGB Accent Detection:** If active `color_mode` is RGB-family and the bulb supports `COLOR_TEMP` (or is RGB-only with a color diverging from circadian white) $\to$ set `kelvin_override[id] = True` and cancel any pending Kelvin debounce/dwell (suppress Kelvin learning).
* **Independent Axis Override:**
* If the raw `brightness` attribute changed and `|new_brightness_pct - B_target| > 0.8` $\to$ set `brightness_override[id] = True` and (unless `sleep_mode`) start/reset the 15s debounce $\to$ 120s dwell pipeline for $\mathcal{D}_B$.
* If the bulb is in `COLOR_TEMP` mode, Kelvin changed by more than `1 K`, and `|new_kelvin - expected_kelvin| > 25` $\to$ set `kelvin_override[id] = True` and (unless `sleep_mode`) start/reset the 15s debounce $\to$ 120s dwell pipeline for $\mathcal{D}_T$.

5. **Periodic 60s Coordinator Tick** (only if `adaptive_lighting` is `ON`): If `override_timeout_min > 0`, first clear any override older than the timeout. Then, for each light where `state == "on"`, send updated brightness (if `not brightness_override[id]`) and/or updated Kelvin/RGB (if `not kelvin_override[id]`) with `transition: 10.0s`, skipping values already within the drift tolerances (§7.1).
