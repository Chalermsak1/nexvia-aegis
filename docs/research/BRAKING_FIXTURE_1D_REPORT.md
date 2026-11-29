# NEXVIA AEGIS — 1D Braking & Fallback Control Study Report

> **SIMULATION-ONLY DISCLAIMER:** All experiments, metrics, and pass/fail boundaries in this report come **exclusively from an exploratory 1D software simulation** (`braking_fixture_1d.py`). **This is NOT real-hardware or physical-robot testing.** Release remains **BLOCKED · `GATE_B_NOT_AUTHORIZED`**. Passing simulation cases must never be interpreted as real-world safety certification or hardware validation.

## 1. Architecture & Integrity Contract

This study implements a minimal closed-loop 1D simulation and fallback braking fixture in [braking_fixture_1d.py](../../src/aegis/development/braking_fixture_1d.py), reusing the repository's existing `DelayedSlewBrake` actuator model from [dynamic_braking.py](../../src/aegis/development/dynamic_braking.py).

Three strict engineering contracts are enforced in code and verified by automated tests ([test_braking_fixture_1d.py](../../tests/test_braking_fixture_1d.py)):

1. **No Hidden-State Leakage to the Controller:** `FallbackBrakeController` receives only `SensorObservation` (`tick`, `timestamp_s`, `measured_position_m`, `measured_velocity_m_s`, `obstacle_position_m`). It has no access to plant true state, actual actuator force, power-loss status, backup availability, or external disturbance.
2. **Physical Outcome & Exact Contact Kinematics:**
   - Issuing a brake command never counts as a safe stop.
   - `physically_stopped` is recomputed fresh at the end of every tick from the actual end-of-tick motion state (never latched from an initial zero-velocity state). An episode is labeled `SAFE_PHYSICAL_STOP` only if `min_clearance_m > 0` throughout the entire trajectory and the plant reaches rest (`|v| <= 1e-3 m/s`) with available braking force at least equal to the opposing disturbance (`|F_disturbance| <= |F_brake|`).
   - Every trace row explicitly separates **start-of-tick** (`tick_start_time_s`, `start_position_m`, `start_velocity_m_s`, `distance_to_obstacle_start_m`) from **end-of-tick** (`tick_end_time_s`, `end_position_m`, `end_velocity_m_s`, `distance_to_obstacle_end_m`).
   - On collision, the simulator analytically solves $p_0 + v_0 \tau + \frac{1}{2} a \tau^2 = x_{\text{obs}}$ for the earliest contact time $\tau \in [0, \Delta t]$, terminating the tick at exact contact (`impact_time_s`, `impact_velocity_m_s`, `end_position_m = obstacle_position_m`, `min_clearance_m = 0.0`) rather than reporting post-penetration overshoot values.
3. **Evidence Integrity & Path Safety:**
   - Scenario names are strictly validated (`^[A-Za-z0-9_-]+$`) and output paths are verified to stay inside the target directory (blocking path traversal such as `../`).
   - All CSV/JSON/manifest files are created with OS-level exclusive creation (`open(..., "x")`) so existing evidence cannot be silently overwritten.
   - Each campaign writes [`campaign_manifest.json`](../../results/research_development/braking_fixture_1d/run_02/campaign_manifest.json) recording `source_commit`, full scenario & controller configurations, campaign status, and SHA-256 hashes + byte sizes of every generated evidence file.

## 2. Model Assumptions & Limitations

### Declared Assumptions
- **1D Point-Mass Kinematics:** Motion is constrained to the $+x$ axis with fixed mass $m = 10\,\text{kg}$, initial velocity $v_0 = 5.0\,\text{m/s}$, initial position $x_0 = 0.0\,\text{m}$, and a static obstacle at $x_{\text{obs}} = 10.0\,\text{m}$.
- **Discrete Control Loop:** Fixed sample interval $\Delta t = 0.02\,\text{s}$ (`max_ticks = 250`, 5.0 s horizon), with exact constant-acceleration integration and analytical zero-crossing/contact detection inside each tick.
- **Actuator Model (`DelayedSlewBrake`):**
  - Pure FIFO tick delay (`delay_ticks` $\times \Delta t$).
  - Linear force slew-rate limit (`slew_n_s` in N/s) and symmetric force saturation (`cap_n` in N).
  - Power loss immediately drops primary brake force to `0 N` and flushes queued commands.
- **Backup Actuator Handoff:** When configured and `backup_available=True`, the independent backup `DelayedSlewBrake` begins accepting brake requests upon primary power loss, subject to its own delay, slew rate, and force cap.
- **Static Braking Hold:** Braking force opposes forward motion and cannot accelerate the vehicle backward; once stopped, it holds rest if and only if $|F_{\text{brake}}| \ge |F_{\text{disturbance}}|$.

### Known Limitations (Not Modeled Here)
- **No Hardware / Real-World Physics:** No real actuators, brake hydraulics/electromechanics, tire-road friction saturation, wheel slip, pitch/load transfer, or 3D multibody contact dynamics.
- **Constant Disturbance Only:** External disturbance $F_{\text{disturbance}}$ is modeled as a constant forward force per episode, not time-varying gusts or grade profiles.
- **No Sensor Staleness / Packet Drop in This Sweep:** Although `SensorObservation` supports additive bias, this baseline sweep isolates actuator, power-loss, and disturbance faults (sensor-staleness and frozen-sensor faults remain separate open research tracks).
- **One-Way Latched Fallback:** Once `FallbackBrakeController` latches braking (`assumed_decel = 2.5 m/s^2`, `trigger_margin = 1.5 m`), return-to-nominal reauthorization is not implemented.

## 3. Experimental Results (Raw Evidence — `run_02`)

All 14 scenarios were executed via [run_braking_study_1d.py](../../scripts/research/run_braking_study_1d.py). Immutable raw per-step CSV traces, per-scenario JSON summaries, campaign summary, and SHA-256 manifest are stored in [`results/research_development/braking_fixture_1d/run_02/`](../../results/research_development/braking_fixture_1d/run_02/).

- **Manifest:** [`campaign_manifest.json`](../../results/research_development/braking_fixture_1d/run_02/campaign_manifest.json) (`status: COMPLETED`, `simulation_only: true`, `hardware_validation: false`, 30 hashed evidence files)
- **Summary:** [`campaign_summary.json`](../../results/research_development/braking_fixture_1d/run_02/campaign_summary.json) (**8 `SAFE_PHYSICAL_STOP`, 6 `COLLISION`**)

| Scenario | Delay (ticks / s) | Slew (N/s) | Cap (N) | Power Loss / Backup | Disturb (N) | Cmd Time (s) | Engage Time (s) | Stop Dist (m) | Impact Time (s) | Impact Vel (m/s) | Max Brake (N) | Min Clearance (m) | Outcome |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `01_nominal_ideal` | 0 / 0.00 | 5000 | 50 | None | 0 | 0.70 | 0.70 | 2.50 | — | — | 50.0 | +4.00 | **SAFE_PHYSICAL_STOP** |
| `02_delay_100ms` | 5 / 0.10 | 5000 | 50 | None | 0 | 0.70 | 0.80 | 3.00 | — | — | 50.0 | +3.50 | **SAFE_PHYSICAL_STOP** |
| `03_delay_300ms` | 15 / 0.30 | 5000 | 50 | None | 0 | 0.70 | 1.00 | 4.00 | — | — | 50.0 | +2.50 | **SAFE_PHYSICAL_STOP** |
| `04_delay_600ms` | 30 / 0.60 | 5000 | 50 | None | 0 | 0.70 | 1.30 | 5.50 | — | — | 50.0 | +1.00 | **SAFE_PHYSICAL_STOP** |
| `05_ramp_100n_s` | 0 / 0.00 | 100 | 50 | None | 0 | 0.70 | 0.70 | 3.65 | — | — | 50.0 | +2.85 | **SAFE_PHYSICAL_STOP** |
| `06_ramp_40n_s` | 0 / 0.00 | 40 | 50 | None | 0 | 0.70 | 0.70 | 5.25 | — | — | 50.0 | +1.25 | **SAFE_PHYSICAL_STOP** |
| `07_ramp_15n_s` | 0 / 0.00 | 15 | 50 | None | 0 | 0.70 | 0.70 | — | 2.158 | 3.383 | 21.9 | 0.00 | **COLLISION** |
| `08_power_loss_backup_ok` | 0 / 0.00 | 2000 | 50 | tick 30 / 35N backup | 0 | 0.70 | 0.76 | 4.00 | — | — | 35.0 | +2.50 | **SAFE_PHYSICAL_STOP** |
| `09_power_loss_backup_weak` | 0 / 0.00 | 2000 | 50 | tick 30 / 12N backup | 0 | 0.70 | 0.90 | — | 2.182 | 3.521 | 12.0 | 0.00 | **COLLISION** |
| `10_power_loss_no_backup` | 0 / 0.00 | 2000 | 50 | tick 30 / unavailable | 0 | 0.70 | — | — | 2.000 | 5.000 | 0.0 | 0.00 | **COLLISION** |
| `11_disturbance_15n_cap_50n` | 0 / 0.00 | 2000 | 50 | None | 15 | 0.42 | 0.42 | 4.56 | — | — | 50.0 | +3.21 | **SAFE_PHYSICAL_STOP** |
| `12_disturbance_30n_cap_25n` | 0 / 0.00 | 2000 | 25 | None | 30 | 0.30 | 0.30 | — | 1.642 | 6.571 | 25.0 | 0.00 | **COLLISION** |
| `13_combined_moderate` | 3 / 0.06 | 150 | 45 | tick 40 / 35N backup | 8 | 0.52 | 0.58 | — | 2.298 | 1.885 | 35.0 | 0.00 | **COLLISION** |
| `14_combined_severe` | 8 / 0.16 | 60 | 40 | tick 40 / 25N backup | 15 | 0.42 | 0.58 | — | 1.672 | 6.170 | 25.0 | 0.00 | **COLLISION** |

## 4. Pass / Fail Boundary Analysis

### Where the Simulation Succeeds (8/14)
- **Nominal & Bounded Delay (`01`–`04`):** Because the fallback controller triggers conservatively at $t = 0.70\,\text{s}$ ($6.50\,\text{m}$ remaining clearance) using `assumed_decel = 2.5 m/s^2` while the actual actuator delivers $5.0\,\text{m/s}^2$, it absorbs up to `600 ms` of pure delay (`04_delay_600ms` stops with `+1.00 m` clearance). Each additional `100 ms` of delay adds `0.50 m` of coasting distance ($v_0 \cdot \Delta \tau$).
- **Moderate Force Ramping (`05`–`06`):** Slew rates of `100 N/s` and `40 N/s` extend stopping distance from `2.50 m` to `3.65 m` and `5.25 m`, respectively, while still stopping safely before the obstacle.
- **Power Loss with Capable Backup (`08`):** Losing primary power at tick 30 (before braking starts) is survivable when an independent `35 N` backup engages with `60 ms` delay (`+2.50 m` clearance).
- **Sub-Cap Disturbance (`11`):** Under a constant `+15 N` forward disturbance, the vehicle accelerates earlier, causing the observation-only controller to trigger braking earlier (`t = 0.42 s`) and stop safely with `+3.21 m` clearance because net deceleration ($-3.5\,\text{m/s}^2$) remains strictly negative.

### Where the Simulation Fails (6/14)
- **Severe Force Ramp Limit (`07_ramp_15n_s`):** At `15 N/s`, braking force only reaches `21.9 N` before contact; impact occurs at `t = 2.158 s` with `v = 3.383 m/s`.
- **Weak or Unavailable Backup on Power Loss (`09`, `10`):** A `12 N` delayed backup (`09`) impacts at `t = 2.182 s` (`v = 3.521 m/s`), and an unavailable backup (`10`) impacts unbraked at exact `t = 2.000 s` (`v = 5.000 m/s`) despite a valid brake command at `t = 0.70 s`.
- **Disturbance Exceeding Actuator Cap (`12_disturbance_30n_cap_25n`):** Forward disturbance (`30 N`) exceeds the saturated actuator cap (`25 N`), leaving positive net force (`+5 N`) and causing impact at `t = 1.642 s` (`v = 6.571 m/s`).
- **Combined Moderate Faults (`13_combined_moderate`, `14_combined_severe`) — Key Counterexample:** Although each individual parameter in `13_combined_moderate` (`60 ms` delay, `150 N/s` ramp, `8 N` disturbance, `35 N` backup) is survivable on its own, **combining all four faults** causes mid-braking force drop at tick 40 (`t = 0.80 s`) and contact at `t = 2.298 s` (`v = 1.885 m/s`). Passing single-fault tests independently does not establish joint-fault safety.

## 5. Verification & Reproduction

Verified test execution (`Python 3.14.2`, `pytest 9.2.0`):
```powershell
$env:PYTHONDONTWRITEBYTECODE="1"; $env:PYTHONPATH="src;."
python -m pytest -v -p no:cacheprovider \
  tests/test_braking_fixture_1d.py \
  tests/test_bounded_braking.py \
  tests/test_dynamic_braking.py \
  tests/test_dual_source_braking.py \
  tests/test_stopping_capability_1d.py \
  tests/test_held_force_motion_1d.py
```
- **Observed Result:** `138 passed` (16/16 tests in `test_braking_fixture_1d.py` + 122/122 existing pure-Python braking/stopping tests).

Generate a fresh immutable raw-evidence campaign (must use a previously unused directory):
```powershell
$env:PYTHONDONTWRITEBYTECODE="1"; $env:PYTHONPATH="src;."
python -m scripts.research.run_braking_study_1d --output-dir results/research_development/braking_fixture_1d/run_03
```

---

> **Final Scope Statement:** All findings above are **strictly 1D simulation results** under idealized point-mass kinematics and declared actuator bounds. They are **not** hardware-in-the-loop or real-robot test results and do **not** authorize deployment or Gate B (`GATE_B_NOT_AUTHORIZED`).
