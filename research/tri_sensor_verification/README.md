# Standalone Research Benchmark: Tri-Sensor Self-Verification & Fault Isolation

> **Status — Run #2 (`tri_sensor_maze_v2`):** Standalone exploratory simulation benchmark (**simulation-only**; decoupled from core runtime / LIVE01; **NOT** Gate B authorized; no real-hardware validation). Original Run #1 evidence in [`logs/tri_sensor_maze_v1/`](logs/tri_sensor_maze_v1/) is preserved untouched.

## Overview

This standalone research module evaluates a three-sensor self-verification layer (`TriSensorVerifier`) operating inside the 3D subterranean maze environment (`aegis.navigation.frontier_exploration.FrontierExplorationEngine`) with **zero ground-truth leakage**. Three heterogeneous simulated localization channels (`S1_VIO`, `S2_LIDAR`, `S3_UWB`) cross-check one another across four verification layers:

1. **Layer 1A — Physical Validity & Arena Bounds Guard:** Rejects `NaN` / `Inf` / out-of-bounds readings in `0` steps (`SENSOR_BLACKOUT`).
2. **Layer 1B — Physical Step-Velocity Guard (Run #2, `bounded_braking.py`-inspired):** Rejects physically impossible single-step teleports exceeding `4.25 m/s` (`0.85 m/step + 0.50 m noise margin = 1.35 m/step`) before they enter drift accumulators (`VELOCITY_GUARD_REJECT`).
3. **Layer 2 — Cross-Channel Retimestamped-Freeze Detector:** Detects static physical readings emitted with fresh timestamps within `1` step via peer-motion consistency, and latches confirmed freeze faults permanently.
4. **Layer 3 — Pairwise Normalized Disagreement + Winsorized Deterministic Page CUSUM (Run #2):** Decouples instantaneous spike gating (`raw z > 3.2`) from the drift accumulator (`z_cusum = min(z, 3.2)`, `k = 1.65`, `h = 4.0`), eliminating CUSUM spike-poisoning on `OUTLIER_BURSTS` without regressing gradual/heavy drift onset latency. *(Scientific note: deterministic Page CUSUM reflects at zero and is **not** a nonnegative supermartingale or Ville-anytime-valid.)*
5. **Layer 4A/4B — Triangular Majority Isolation + Universal Recovery Probation Gate:** Enforces recovery probation (`4` consecutive clean steps against unquarantined peers) across **all** fusion branches, strictly excludes quarantined readings from both `display_pos` and `control_pos` (logging rejected values exclusively to `audit_quarantine_events.jsonl`), fuses healthy sensors via inverse-variance weighting, and triggers fail-closed `ABSTAIN_SAFE_STOP` when fewer than two unquarantined agreeing sensors remain.

---

## Run #2 Results (`tri_sensor_maze_v2` — 5 Seeds × 20 Scenarios × 3 Arms = 300 Maze Episodes)

### Multi-Seed Aggregate (`100 Episodes / Arm`, Mean ± 95% CI)

| Arm | Position RMSE (Mean ± 95% CI) | Maze Coverage (Mean ± 95% CI) | Total Simulation Collision Ticks | Mean Isolation | Mean Non-Probation FAR |
| --- | ---: | ---: | ---: | ---: | ---: |
| `NAIVE_AVG` | `0.6326 ± 0.1184 m` | `60.6 ± 2.3%` | `391` | `5.0%` | `0.00%` |
| `TWO_SENSOR_MIN_SIGMA` | `0.6102 ± 0.2139 m` | `59.8 ± 2.6%` | `347` | `5.0%` | `0.00%` |
| `TRI_SENSOR_VERIFIER` (Run #2) | **`0.0416 ± 0.0010 m`** | **`62.1 ± 2.2%`** | **`1`** | **`95.7%`** | **`0.08%`** |

### Run #1 vs. Run #2 Ablation (Matched Seed-0, `TRI_SENSOR_VERIFIER`)

| Scenario | Run #1 FAR | Run #2 FAR | Run #2 Probation% | Run #1 RMSE | Run #2 RMSE | Latency (V1 → V2) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `00_NOMINAL_ALL_HEALTHY` | `0.0%` | `0.0%` | `0.0%` | `0.0344 m` | `0.0344 m` | — |
| `01–03 GRADUAL_DRIFT (S1/S2/S3)` | `0.0%` | `0.0%` | `0.0%` | `0.0375–0.0540 m` | `0.0375–0.0540 m` | `5–6 → 5–6 steps` |
| `04–06 HEAVY_DRIFT (S1/S2/S3)` | `0.0%` | `0.0%` | `0.0%` | `0.0367–0.0429 m` | `0.0367–0.0429 m` | `1–2 → 1–2 steps` |
| `10_S1_VIO_OUTLIER_BURSTS` | `67.6%` | **`0.0%`** | `43.2%` | `0.0445 m` | **`0.0417 m`** | `0 → 0 steps` |
| `11_S2_LIDAR_OUTLIER_BURSTS` | `50.0%` | **`0.0%`** | `33.3%` | `0.0401 m` | **`0.0386 m`** | `6 → 6 steps` |
| `12_S3_UWB_OUTLIER_BURSTS` | `69.2%` | **`2.6%`** | `33.3%` | `0.0354 m` | `0.0354 m` | `0 → 0 steps` |
| `19_DUAL_S1_DRIFT_S2_FREEZE` | `0.0%` | `0.0%` | `0.0%` | `0.0452 m` | `0.0452 m` | `1 → 1 step` |
| **All 20 Scenarios (Seed-0 Mean FAR)** | `9.34%` | **`0.13%`** | — | `0.0413 m` | **`0.0411 m`** | **`0` Sim Coll Ticks** |

* **RMSE Reliability & Collision Semantics:** Every summary row explicitly records `estimate_count` and `abstain_steps`, reporting `"Unavailable"` whenever `estimate_count == 0`, and reports obstacle/wall overlaps as **`simulation_collision_ticks`**.
* **Preserved Run #1 & New Run #2 Artifacts:**
  * Run #1 (preserved untouched): [`logs/tri_sensor_maze_v1/`](logs/tri_sensor_maze_v1/)
  * Run #2 (300-episode multi-seed): [`logs/tri_sensor_maze_v2/RUN_02_SUMMARY.txt`](logs/tri_sensor_maze_v2/RUN_02_SUMMARY.txt), [`multi_seed_summary.csv`](logs/tri_sensor_maze_v2/multi_seed_summary.csv), [`multi_seed_episodes.csv`](logs/tri_sensor_maze_v2/multi_seed_episodes.csv), [`audit_quarantine_events.jsonl`](logs/tri_sensor_maze_v2/audit_quarantine_events.jsonl), [`figures/`](logs/tri_sensor_maze_v2/figures/) (5× 300-DPI PNGs including `fig5_run1_vs_run2_ablation.png`), and [`dashboard.html`](logs/tri_sensor_maze_v2/dashboard.html).
* **No-Overwrite & Provenance:** All repeat runs default to a fresh timestamped folder and raise `FileExistsError` if a target run folder already exists, recording planner SHA-256, verifier SHA-256, git commit, dependency versions, and per-scenario multi-seed schedules in `experiment_config.json`.

---

## Remaining Known Limitations (For Run #3 & Run #4)

1. **Recovery Probation Availability Trade-off on `OUTLIER_BURSTS`:** Non-probation FAR dropped from `50.0%–69.2%` to `0.0%–2.6%`, while legitimate 4-step recovery probation holds recently spiked channels out of fusion for `33%–43%` of clean ticks (2 healthy peers continue navigating safely).
2. **Single Multi-Seed Collision Tick:** Across 100 multi-seed episodes, `TRI_SENSOR_VERIFIER` recorded `1` total `simulation_collision_ticks` (in `12_S3_UWB_OUTLIER_BURSTS`) vs. `391` (`NAIVE_AVG`) and `347` (`TWO_SENSOR_MIN_SIGMA`).
3. **Gradual Drift Onset Latency (`5–6` steps):** Noise-floor detectability trade-off for slow `0.030 m/step` linear drift.
4. **Common-Mode Simultaneous Drift & Covariance Export:** Correlated drift across ≥2 sensors in the same direction and exporting `cov_p / uncertainty_radius_m` into `v9/robust_tube_clbf.py` remain planned for Run #3 / Run #4.

---

## Reproduction Steps (from Repository Root)

```bash
# 1. Run standalone unit tests (25 tests: Winsorized CUSUM, velocity guard, universal probation, no-overwrite, Unavailable RMSE)
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:. uv run pytest -v -p no:cacheprovider \
  research/tri_sensor_verification/tests/test_tri_sensor_verifier.py

# 2. Re-run the full 5-seed x 20-scenario x 3-arm (300-episode) benchmark into a NEW timestamped folder (never overwrites Run #1 or Run #2)
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:. uv run python -m research.tri_sensor_verification.maze_experiment_runner

# 3. Regenerate 300-DPI figures (including fig5 Run #1 vs Run #2 ablation) and interactive 5-tab HTML dashboard
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:. uv run python -m research.tri_sensor_verification.plot_results
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:. uv run python -m research.tri_sensor_verification.build_dashboard
```
