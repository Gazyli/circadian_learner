# Engineering Specification: `circadian_learner` (Home Assistant Custom Integration)

## 1. System Overview & Constraints

* **Domain:** `circadian_learner`
* **Location:** `custom_components/circadian_learner/`
* **Target Runtime:** Home Assistant Core (`asyncio` event loop), `iot_class: calculated`, `config_flow: true`, `dependencies: ["sun"]`.
* **Dependency Constraint:** Zero external ML/scientific libraries (`numpy`, `scipy`, `scikit-learn`, `pandas` are strictly forbidden). Use only Python standard library (`math`, `statistics`, `datetime`, `collections`) and native Home Assistant helpers (`DataUpdateCoordinator`, `Store`, `color_util`, `async_track_state_change_event`, `async_call_later`).
* **Target Hardware Profile:**
* Matter CCT bulbs (e.g., KAJPLATS, `ColorMode.COLOR_TEMP`).
* Matter RGB+CCT bulbs (e.g., KAJPLATS, `ColorMode.COLOR_TEMP`, `ColorMode.HS` / `ColorMode.XY`).
* Custom ESPHome CCT lightbars (`ColorMode.COLOR_TEMP`).
* ESPHome ambient illuminance sensors (`device_class: illuminance`, e.g., BH1750 reporting every ~60s with `0.1 lx` precision, potentially mounted behind diffusers reading `0.0–20.0 lx` with thresholds in the `1.0–5.0 lx` range).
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
├── coordinator.py         # 60s DataUpdateCoordinator computing solar phase, curves & gatekeeper lux
├── controller.py          # State/event listeners, Matter/ESPHome adapter, Context ID & override state machine
├── learner.py             # Debounced override collector, dwell filter, Gaussian EMA kernel & lux learner
├── binary_sensor.py       # Exposes binary_sensor.<zone>_lighting_needed
├── switch.py              # Exposes switch.<zone>_adaptive_lighting and switch.<zone>_sleep_mode
├── button.py              # Exposes button.<zone>_resync_zone (clears overrides and resumes autopilot)
├── number.py              # Exposes number.<zone>_lux_threshold (live view/adjustment of learned threshold)
└── services.yaml          # Service schemas for reset_learning and resync_zone

```

---

## 3. Configuration & UI (`config_flow.py`)

### 3.1 Multi-Entry Architecture

Each `ConfigEntry` represents one independent logical zone (e.g., `brightness1 -> light1, light2`, `brightness2 -> light3`). Users add multiple zones via **Settings → Devices & Services → Add Integration**.

### 3.2 Tier 1: Initial Setup (`async_step_user`)

| Key | Selector | Required | Default | Validation / Notes |
| --- | --- | --- | --- | --- |
| `zone_name` | `TextSelector()` | Yes | — | Unique ID (`zone_name.lower().strip()`). Used for device & entity naming. |
| `lights` | `EntitySelector(domain="light", multiple=True)` | Yes | — | Target lights controlled by this zone. |
| `sensors` | `EntitySelector(domain="sensor", device_class="illuminance", multiple=True)` | Yes | — | Illuminance sensors gating automated turn-ons. |
| `aggregation` | `SelectSelector(["min", "geomean", "mean", "median"])` | No | `"min"` | Multi-sensor aggregation function (`min` prevents dark corners). |
| `initial_lux_threshold` | `NumberSelector(min=0.2, max=500.0, step=0.1, unit="lx", mode="box")` | No | `3.0` | Starting illuminance threshold $L_{\text{th}}^{(0)}$ for `lighting_needed` (`0.1 lx` resolution for diffused sensors; also used as the reset target for `reset_learning`). |
| `min_kelvin` | `NumberSelector(min=1800, max=6500, step=100, unit="K")` | No | `2200` | Nighttime color temperature floor $T_{\min}$. |
| `max_kelvin` | `NumberSelector(min=1800, max=6500, step=100, unit="K")` | No | `5500` | Midday color temperature peak $T_{\max}$ (must be $\ge$ `min_kelvin`). |
| `min_brightness` | `NumberSelector(min=1, max=100, step=1, unit="%")` | No | `15` | Nighttime brightness floor $B_{\min}$. |
| `max_brightness` | `NumberSelector(min=1, max=100, step=1, unit="%")` | No | `100` | Daytime plateau brightness $B_{\max}$ (must be $\ge$ `min_brightness`). |

### 3.3 Tier 2: Zone Tuning (`OptionsFlow` — "Configure")

All Tier 1 fields (except `zone_name`) plus the following tunable parameters (stored in `entry.options`, falling back to defaults):

| Key | Selector | Default | Mathematical / Operational Role |
| --- | --- | --- | --- |
| `manual_triggers` | `EntitySelector(multiple=True)` | `[]` | Physical remote/button entities (`sensor.*_action`, `event.*`, `input_button.*`) whose triggered automations count as human input. |
| `phi_1` | `NumberSelector(min=0.00, max=0.95, step=0.01)` | `0.00` | Morning brightness brighten ramp start (dawn = `0.00`). |
| `phi_2` | `NumberSelector(min=0.01, max=0.96, step=0.01)` | `0.12` | Daytime brightness plateau start (late morning). |
| `phi_3` | `NumberSelector(min=0.02, max=0.98, step=0.01)` | `0.45` | Evening brightness dim ramp start (must satisfy $\phi_1 < \phi_2 < \phi_3 < \phi_4$). |
| `phi_4` | `NumberSelector(min=0.05, max=0.99, step=0.01)` | `0.62` | Night brightness floor reached ($>0.50$ extends brightness past sunset). |
| `spread_minutes` | `NumberSelector(min=15, max=180, step=5, unit="min")` | `45` | Gaussian kernel width $\sigma = \text{spread\_minutes} / 1440.0$. |
| `learning_speed` | `SelectSelector(["slow", "balanced", "fast"])` | `"balanced"` | Maps `"slow"` $\to 0.15$, `"balanced"` $\to 0.25$, `"fast"` $\to 0.40$ for both $\gamma$ and $\alpha_{\text{lux}}$. |
| `damping_c` | `NumberSelector(min=0.10, max=1.00, step=0.05)` | `0.35` | Confidence damping regularization constant $c$. |
| `sleep_brightness` | `NumberSelector(min=1, max=30, step=1, unit="%")` | `3` | Fixed brightness when `sleep_mode` switch is `ON`. |
| `sleep_kelvin` | `NumberSelector(min=1800, max=3000, step=100, unit="K")` | `2200` | Fixed color temp when `sleep_mode` switch is `ON`. |
| `override_timeout_min` | `NumberSelector(min=0, max=720, step=15, unit="min")` | `240` | Auto-clears manual overrides after $N$ min (`0` = hold until `OFF`). |

### 3.4 Tier 3: Hardcoded Internal Constants (`const.py`)

* `UPDATE_INTERVAL_SEC = 60`
* `INITIAL_TURN_ON_TRANSITION = 0.5` (seconds)
* `PERIODIC_DRIFT_TRANSITION = 10.0` (seconds)
* `MATTER_SETTLING_BUFFER = 2.0` (seconds)
* `MANUAL_TRIGGER_TTL_SEC = 2.0` (seconds)
* `DEBOUNCE_SEC = 15.0` (seconds)
* `DWELL_TIME_SEC = 120.0` (seconds)
* `AUTO_OFF_LEARNING_WINDOW_SEC = 180.0` (seconds)
* `UNLATCH_COOLDOWN_SEC = 60.0` (seconds)
* `BRIGHTNESS_DEADBAND_PCT = 5.0` (%)
* `KELVIN_DEADBAND = 100` (K)
* `DROPOUT_WEIGHT_MIN = 0.20` ($w_{\min}$)
* `MAX_STORED_POINTS = 500`
* `EPSILON = 1e-9`
* `MIN_LUX_THRESHOLD = 0.2`, `MAX_LUX_THRESHOLD = 500.0`
* `PLAUSIBILITY_GATE_MULTIPLIER = 2.0` ($k$)

---

## 4. Exposed Entities & Services

All entities for a zone are grouped under a single Home Assistant `DeviceInfo` (`identifiers={(DOMAIN, entry.entry_id)}`, `name=zone_name`).

1. **`binary_sensor.<zone>_lighting_needed`**
* **Device Class:** `BinarySensorDeviceClass.LIGHT` (or generic).
* **Behavior:** Gatekeeper condition for external mmWave automations. Computes $L_{\text{agg}}$ (rounded to `0.1 lx`) across available sensors (ignoring `unknown`/`unavailable`; if all sensors are unavailable, evaluates to `True`).
* **State Machine:**
* **Turn `ON`:** When `is_on == False` and $L_{\text{agg}} < L_{\text{th}}$. Immediately snapshots $L_{\text{pre\_on}} = L_{\text{agg}}$.
* **Latch:** Remains `True` unconditionally while **any** light in `zone.lights` is `on`.
* **Turn `OFF`:** Only after **all** lights in `zone.lights` have been `off` for $\ge 60\text{ s}$ **AND** $L_{\text{agg}} > L_{\text{th}} + \max(0.5,\; 0.25 \cdot L_{\text{th}})$.




2. **`switch.<zone>_adaptive_lighting`**
* **Default State:** `ON` (restored via `RestoreEntity`).
* **Behavior:** Master toggle for automatic circadian updates. Turning `OFF` halts automatic light commands and clears active overrides. Turning `ON` clears overrides and immediately applies current targets to active lights.
* **Extra State Attributes:** `solar_phase`, `target_brightness_pct`, `target_kelvin`, `learned_lux_threshold`, `active_brightness_overrides`, `active_kelvin_overrides`, `brightness_points_count`, `kelvin_points_count`.


3. **`switch.<zone>_sleep_mode`**
* **Default State:** `OFF` (restored via `RestoreEntity`).
* **Behavior:** When `ON`, sets zone target to `(sleep_brightness, sleep_kelvin)`, clears all existing manual overrides, applies the nightlight profile immediately to any active lights, and suspends all machine learning updates (`learner.py`) until turned `OFF`.


4. **`button.<zone>_resync_zone`**
* **Purpose:** Resynchronizes the zone back to autopilot without requiring lights to be turned off and on again.
* **Behavior on Press (`async_press`):**
* Cancels all pending 15s debounce timers and 120s dwell timers for the zone.
* Clears `brightness_override[id] = False`, `kelvin_override[id] = False`, and any override expiration timestamps for all lights in `zone.lights`.
* Immediately applies current coordinator `(brightness, kelvin)` targets to all currently `on` lights in the zone using a smooth `transition: 1.5s` (even if a bulb was previously in RGB/HS color mode, returning it to white circadian control).




5. **`number.<zone>_lux_threshold`**
* **Range:** `min=0.2`, `max=500.0`, `step=0.1`, `unit_of_measurement="lx"`, `mode="box"`.
* **Behavior:** Reflects live $L_{\text{th}}$ from `learner.py` and allows manual inspection or direct adjustment from dashboards; manual edits persist immediately to `.storage`.


6. **Custom Services (`services.yaml`):**
* `circadian_learner.resync_zone`: Programmatic equivalent of pressing `button.<zone>_resync_zone` for a target zone/entry.
* `circadian_learner.reset_learning`: Accepts `entry_id` (or target entity), `reset_curves` (`bool`, default `True`), `reset_lux_threshold` (`bool`, default `True`). Clears stored override points and/or resets $L_{\text{th}}$ to default, persisting to `.storage`.



---

## 5. Mathematical Engine (`coordinator.py`)

### 5.1 Normalized Seasonal Solar Phase $\phi(t) \in [0, 1)$

Computed every 60s from `sun.sun` attributes (`next_dawn`, `next_dusk`). Because Home Assistant rolls `next_dawn` / `next_dusk` forward to tomorrow the instant today's event passes, reconstruct the active interval $[t_{\text{dawn}}, t_{\text{dusk}})$ or $[t_{\text{dusk}}, t_{\text{next\_dawn}})$ around current UTC time $t$:


$$\phi(t) = \begin{cases} 0.5 \cdot \dfrac{t - t_{\text{dawn}}}{t_{\text{dusk}} - t_{\text{dawn}}}, & t \in [t_{\text{dawn}}, t_{\text{dusk}}), \\ 0.5 + 0.5 \cdot \dfrac{t - t_{\text{dusk}}}{t_{\text{next\_dawn}} - t_{\text{dusk}}}, & t \in [t_{\text{dusk}}, t_{\text{next\_dawn}}). \end{cases}$$


*(Fallback if `sun.sun` is unavailable: $\phi(t) = \text{seconds\_since\_local\_midnight} / 86400.0$.)*

### 5.2 Baseline Curves

* **Color Temperature $T_{\text{base}}(\phi)$ (Half-Sine Daytime Arch):**

$$T_{\text{base}}(\phi) = \begin{cases} T_{\min} + (T_{\max} - T_{\min}) \sin(2\pi \phi), & \phi \in [0, 0.5), \\ T_{\min}, & \phi \in [0.5, 1.0). \end{cases}$$


* **Brightness $B_{\text{base}}(\phi)$ (Raised-Cosine / Tukey Trapezoid):**
Given $0 \le \phi_1 < \phi_2 < \phi_3 < \phi_4 < 1$:

$$B_{\text{base}}(\phi) = \begin{cases} B_{\min}, & \phi \in [0, \phi_1) \cup [\phi_4, 1.0), \\ B_{\min} + \dfrac{B_{\max} - B_{\min}}{2}\!\left(1 - \cos\!\left(\pi \dfrac{\phi - \phi_1}{\phi_2 - \phi_1}\right)\right), & \phi \in [\phi_1, \phi_2), \\ B_{\max}, & \phi \in [\phi_2, \phi_3), \\ B_{\min} + \dfrac{B_{\max} - B_{\min}}{2}\!\left(1 + \cos\!\left(\pi \dfrac{\phi - \phi_3}{\phi_4 - \phi_3}\right)\right), & \phi \in [\phi_3, \phi_4). \end{cases}$$



### 5.3 Target Computation

$$T_{\text{raw}}(\phi) = \operatorname{clamp}\!\left(T_{\text{base}}(\phi) + \hat{\delta}_T(\phi),\; T_{\min},\; T_{\max}\right)$$

$$B_{\text{target}}(\phi) = \operatorname{clamp}\!\left(\operatorname{round}\!\left(B_{\base}(\phi) + \hat{\delta}_B(\phi)\right),\; 1,\; 100\right)$$


*(When `sleep_mode` is `ON`, bypass curves and output $T_{\text{raw}} = T_{\text{sleep}}$, $B_{\text{target}} = B_{\text{sleep}}$.)*

---

## 6. Bucketless Gaussian Kernel & Threshold Learner (`learner.py`)

### 6.1 Persistence Schema (`Store`)

Stored via `homeassistant.helpers.storage.Store(hass, version=1, key=f"circadian_learner.{entry_id}")`:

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

### 6.2 Curve Inference (Confidence-Damped Nadaraya–Watson Estimator)

For circular distance $d_{\circ}(\phi, \phi_i) = \min(\vert{}\phi - \phi_i\vert{},\; 1.0 - \vert{}\phi - \phi_i\vert{})$ and Gaussian kernel $K_{\sigma}(d) = \exp\!\left(-\frac{d^2}{2\sigma^2}\right)$ where $\sigma = \text{spread\_minutes} / 1440.0$:


$$W(\phi) = \sum_{i=1}^{M} w_i \, K_{\sigma}\!\left(d_{\circ}(\phi, \phi_i)\right), \qquad \hat{\delta}(\phi) = \frac{W(\phi)}{c + W(\phi)} \cdot \frac{\sum_{i=1}^{M} w_i \, K_{\sigma}\!\left(d_{\circ}(\phi, \phi_i)\right) \delta_i}{W(\phi) + \epsilon}.$$

### 6.3 Curve Recording, Local Neighborhood Decay & Dropout Pruning

1. **Noise Filters (Per Bulb, Per Axis):**
* **15s Debounce:** Rapid slider adjustments or repeated remote dimmer taps restart a 15s timer, recording the original un-overridden baseline $X_{\text{base}}(\phi_0)$ at start and capturing the final settled user value $X_{\text{user}}$.
* **120s Dwell Check:** After the 15s debounce settles, schedule a 120s verification timer. Commit the override to `learner.py` **only if** the bulb remains `on` and un-resynced for the full 120s.
* **Multi-Bulb Scaling:** In a zone with $N$ bulbs, scale $\delta_{\text{new}} = (X_{\text{user}} - X_{\text{base}}(\phi_0)) / N$.


2. **Local Decay & Pruning on Commit:**
* Decay existing points in that axis's list proportionally to proximity:

$$w_i \leftarrow w_i \cdot \left(1 - \gamma \, K_{\sigma}\!\left(d_{\circ}(\phi_{\text{new}}, \phi_i)\right)\right).$$


* Prune all points where $w_i < 0.20$ (`DROPOUT_WEIGHT_MIN`).
* Append `{"phi": round(phi_new, 5), "delta": round(delta_new, 2), "weight": 1.0}`. Cap total list at `500` highest-weight entries.



### 6.4 Gatekeeper Lux Threshold Learning

* **Pre-Turn-On Snapshot:** Capture $L_{\text{pre\_on}} = L_{\text{agg}}$ whenever `lighting_needed` transitions `OFF` $\to$ `ON` **or** whenever any zone light transitions `off` $\to$ `on` via non-human automation while no other zone light was already `on`.
* **Update Rules** with proportional margin $\Delta L(L) = \max(0.2,\; 0.15 \cdot L)$ and plausibility gate $L_{\text{gate}} = \max(L_{\text{th}} + 1.0,\; 2.0 \cdot L_{\text{th}})$:
1. **Too Dark (Upward Update):** Triggered when a human-initiated action (`is_human_action(event) == True`) turns a light `on` while `lighting_needed == OFF`, `sleep_mode == OFF`, $L_{\text{agg}} \le L_{\text{gate}}$, **and** the light satisfies the **120s dwell check**:

$$L_{\text{target}} = \min\!\left(500.0,\; L_{\text{agg}} + \Delta L(L_{\text{agg}})\right).$$


2. **Too Bright (Downward Update):** Triggered when a human-initiated action (`is_human_action(event) == True`) turns a light `off` within **180 seconds** of an automated turn-on and valid $L_{\text{pre\_on}}$ exists:

$$L_{\text{target}} = \max\!\left(0.2,\; L_{\text{pre\_on}} - \Delta L(L_{\text{pre\_on}})\right).$$


3. **EMA Step:**

$$L_{\text{th}}^{(n)} = \operatorname{round}_{0.1}\!\left(L_{\text{th}}^{(n-1)} + \alpha_{\text{lux}} \cdot \left(L_{\text{target}} - L_{\text{th}}^{(n-1)}\right)\right).$$





---

## 7. Hardware Adaptation & Event Controller (`controller.py`)

### 7.1 Hardware Dispatch Rules

* **Per-Bulb Kelvin Clamping:** Clamp $T_{\text{raw}}$ individually to each bulb's `min_color_temp_kelvin` and `max_color_temp_kelvin` attributes before sending commands and before comparing expected vs. actual states in override detection.
* **Color Mode Routing:**
* If `ColorMode.COLOR_TEMP` in `supported_color_modes`: send `color_temp_kelvin`.
* Else if RGB/HS/XY supported: convert via `color_util.color_temperature_to_rgb()` and send `rgb_color`.


* **Command Batching:** Group bulbs sharing identical `(brightness_pct, color_temp_kelvin)` into a single `light.turn_on` call (`entity_id: [...]`) to minimize Matter-over-Thread radio traffic.
* **Context & Settling Window:** Attach a unique `Context()` to every service call, record `context.id` in an expiring set, and ignore state updates for that bulb until `now + transition + 2.0s` (`settling_until[id]`).

### 7.2 Human Action Classification (`manual_triggers`)

To support physical Zigbee/Matter remotes and buttons that trigger Home Assistant automations (which assign a non-null `event.context.parent_id` to downstream `light.*` state changes):

* Subscribe via `async_track_state_change_event` to all entities configured in `manual_triggers` (plus listen on the Home Assistant event bus for `zha_event` / `esphome.*` / `mqtt` events originating from devices matching `manual_triggers` if applicable).
* Whenever any configured `manual_triggers` entity fires a state change or event, record its `event.context.id` in an expiring `human_trigger_contexts` dictionary with a `2.0s` TTL (`MANUAL_TRIGGER_TTL_SEC`).
* Define helper `is_human_action(event) -> bool`:
* Returns `True` if `event.context.parent_id is None` **OR** `event.context.parent_id` exists in `human_trigger_contexts` (and has not expired).
* Returns `False` for all presence/occupancy automations (`mmWave` triggers), ensuring automated room-vacant turn-offs never trigger downward lux threshold learning.



### 7.3 State Transition Matrix (`async_track_state_change_event`)

* **Startup Initialization:** On `async_setup_entry`, any light already in state `on` is initialized with `brightness_override[id] = True` and `kelvin_override[id] = True` so Home Assistant restarts never cause sudden brightness jumps.
* **Transition Evaluation Order:**
1. **Self-Triggered / Settling:** If `event.context.id` is in `app_context_ids` OR `now < settling_until[id]` $\to$ ignore.
2. **Transition `any` $\to$ `off`:** Clear `brightness_override[id] = False`, `kelvin_override[id] = False`, cancel pending debounce/dwell timers. If `is_human_action(event)` is `True` and `now - last_auto_on[id] <= 180s`, trigger downward lux threshold update using $L_{\text{pre\_on}}$. If all zone lights are now `off`, start 60s cooldown timer before allowing `lighting_needed` to unlatch `OFF`.
3. **Transition `off` / `unavailable` / `unknown` $\to$ `on`:**
* Clear overrides (`False`).
* Let `human = is_human_action(event)`.
* If `not human` **and** event carries explicit `brightness` or `color` attributes (e.g., movie/night scene automation) $\to$ set `brightness_override[id] = True`, `kelvin_override[id] = True` (do not overwrite, do not learn).
* Otherwise (human UI/remote turn-on or bare automation turn-on):
* If `not human`: set `last_auto_on[id] = now`.
* If `human` and `lighting_needed == OFF` and `sleep_mode == OFF`: start 120s dwell timer for upward lux threshold learning.
* If `adaptive_lighting` is `ON`: immediately apply current target (`transition: 0.5s`).




4. **Transition `on` $\to$ `on` (Attribute Change):**
* Ignore if `adaptive_lighting` is `OFF` or `not is_human_action(event)`.
* **RGB Accent Detection:** If bulb supports `COLOR_TEMP` but active `color_mode` is `hs`, `rgb`, or `xy` $\to$ set `kelvin_override[id] = True` and suppress Kelvin learning.
* **Independent Axis Override:** Compare new state against expected clamped target:
* If `|new_brightness_pct - expected_brightness_pct| > 5.0` $\to$ set `brightness_override[id] = True` and start/reset 15s debounce $\to$ 120s dwell pipeline for $\mathcal{D}_B$.
* If bulb is in `COLOR_TEMP` mode and `|new_kelvin - expected_kelvin| > 100` $\to$ set `kelvin_override[id] = True` and start/reset 15s debounce $\to$ 120s dwell pipeline for $\mathcal{D}_T$.




5. **Periodic 60s Coordinator Tick:** For each light where `state == "on"` and `adaptive_lighting` is `ON`, send updated brightness (if `not brightness_override[id]`) and/or updated Kelvin (if `not kelvin_override[id]`) with `transition: 10.0s`. If `override_timeout_min > 0` and an override has exceeded its timeout, clear that override first.