"""
3D Subterranean Maze Exploration Experiment Runner (Run #2 — Multi-Seed + Provenance).

Runs a full controlled benchmark inside NEXVIA AEGIS's existing 3D subterranean
maze (FrontierExplorationEngine) comparing 3 localization arms across ALL 3
sensors (S1_VIO, S2_LIDAR, S3_UWB) and ALL GitHub-aligned fault modes:
  - NOMINAL
  - GRADUAL_DRIFT       (tested on S1, S2, S3 individually)
  - HEAVY_DRIFT         (tested on S1, S2, S3 individually)
  - SUDDEN_BIAS         (tested on S1, S2, S3 individually)
  - OUTLIER_BURSTS      (tested on S1, S2, S3 individually)
  - RETIMESTAMPED_FREEZE(tested on S1, S2, S3 individually — LIVE01 #1 gap)
  - SENSOR_BLACKOUT     (tested on S1, S2, S3 individually — V9-M16 blackout)
  - DUAL_SENSOR_FAILURE (stress test / counterexample: S1 heavy drift + S2 freeze)

Run #2 Enhancements:
  - No-overwrite guard: refuses to clobber any non-empty run directory (protects Run #1).
  - Full provenance logging: planner SHA-256, git commit, Python/package versions, seeds.
  - Multi-Seed statistical benchmark (default 5 seeds x 20 scenarios x 3 arms = 300 episodes)
    with Mean, Std, and 95% Student-t Confidence Intervals.
  - Explicit estimate_count, abstain_steps, None ("Unavailable") RMSE when 0 estimates,
    simulation_collision_ticks, and separate tracking of non-probation FAR vs.
    recovery-probation exclusion ticks.
  - Automatic Run #1 vs. Run #2 ablation report if logs/tri_sensor_maze_v1 exists.
"""

from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
import datetime
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import platform
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
import numpy as np

# Ensure workspace src/ is importable even when running pytest or scripts directly
_WORKSPACE_SRC = Path(__file__).resolve().parent.parent / "src"
if _WORKSPACE_SRC.is_dir() and str(_WORKSPACE_SRC) not in sys.path:
    sys.path.insert(0, str(_WORKSPACE_SRC))

import aegis.navigation.frontier_exploration as frontier_mod
from aegis.navigation.frontier_exploration import (
    ExplorationConfig,
    FrontierExplorationEngine,
    OccupancyVoxelGrid3D,
)
from research.tri_sensor_verification.sensor_suite import (
    DEFAULT_TRI_SENSORS,
    FaultInjectionSpec,
    FaultType,
    TriSensorSimulator,
)
from research.tri_sensor_verification.tri_sensor_verifier import (
    NaiveAverageFusion,
    TriSensorVerifier,
    TwoSensorMinSigmaBaseline,
    VerifierConfig,
)


# ---------------------------------------------------------------------------
# Maze Environment (mirrors experiments/benchmark_autonomous_exploration.py)
# ---------------------------------------------------------------------------
MAZE_CFG = ExplorationConfig(
    voxel_resolution=0.25,
    bounds_min=(-5.0, -5.0, 0.0),
    bounds_max=(5.0, 5.0, 2.5),
    sensor_max_range=3.5,
)

MAZE_PILLARS: List[Tuple[np.ndarray, float]] = [
    (np.array([0.0, 0.0, 1.0]), 0.60),
    (np.array([2.0, 2.0, 1.0]), 0.50),
    (np.array([-2.0, 2.0, 1.0]), 0.50),
    (np.array([2.0, -2.0, 1.0]), 0.50),
    (np.array([-2.0, -2.0, 1.0]), 0.50),
]

ROBOT_RADIUS_M = 0.22
START_POS = np.array([-3.5, -3.5, 1.0], dtype=np.float64)


def _sha256_file(path: Path) -> Optional[str]:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _collect_provenance() -> Dict[str, Any]:
    repo_root = Path(__file__).resolve().parents[2]
    planner_path = Path(frontier_mod.__file__).resolve()
    try:
        planner_rel = str(planner_path.relative_to(repo_root)).replace("\\", "/")
    except ValueError:
        planner_rel = str(planner_path)
    git_commit: Optional[str] = None
    try:
        res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if res.returncode == 0:
            git_commit = res.stdout.strip()
    except Exception:
        git_commit = None

    deps: Dict[str, str] = {"python": platform.python_version()}
    for pkg in ("numpy", "scipy", "matplotlib", "pytest"):
        try:
            deps[pkg] = importlib.metadata.version(pkg)
        except Exception:
            deps[pkg] = "unknown"

    return {
        "evidence_scope": "simulation_only_not_gate_b_authorized",
        "git_commit": git_commit,
        "planner_provenance": {
            "module": "aegis.navigation.frontier_exploration",
            "file": planner_rel,
            "sha256": _sha256_file(planner_path),
        },
        "verifier_sha256": _sha256_file(Path(__file__).resolve().parent / "tri_sensor_verifier.py"),
        "dependencies": deps,
    }


def simulate_maze_lidar_hits(pos: np.ndarray, cfg: ExplorationConfig = MAZE_CFG) -> List[np.ndarray]:
    """Raycast 3D LiDAR hits from the robot's true position inside the subterranean maze."""
    hits: List[np.ndarray] = []
    azimuths = np.linspace(0.0, 2.0 * math.pi, 24, endpoint=False)
    elevations = np.radians([-20.0, 0.0, 20.0])

    for el in elevations:
        cos_el = math.cos(el)
        sin_el = math.sin(el)
        for az in azimuths:
            ray_dir = np.array([cos_el * math.cos(az), cos_el * math.sin(az), sin_el])
            hit_dist = cfg.sensor_max_range
            for obs_center, obs_r in MAZE_PILLARS:
                to_obs = obs_center - pos
                proj = float(np.dot(to_obs, ray_dir))
                if proj > 0.0:
                    perp_sq = float(np.sum(to_obs ** 2)) - proj ** 2
                    if perp_sq < obs_r ** 2:
                        d_hit = proj - math.sqrt(max(0.0, obs_r ** 2 - perp_sq))
                        if 0.0 < d_hit < hit_dist:
                            hit_dist = d_hit
            for axis in range(3):
                if ray_dir[axis] > 1e-4:
                    d_wall = (cfg.bounds_max[axis] - pos[axis]) / ray_dir[axis]
                    if 0.0 < d_wall < hit_dist:
                        hit_dist = d_wall
                elif ray_dir[axis] < -1e-4:
                    d_wall = (cfg.bounds_min[axis] - pos[axis]) / ray_dir[axis]
                    if 0.0 < d_wall < hit_dist:
                        hit_dist = d_wall
            hits.append(pos + hit_dist * ray_dir)
    return hits


def check_physical_collision(pos: np.ndarray, cfg: ExplorationConfig = MAZE_CFG) -> Tuple[bool, float]:
    """Check true physical collision against maze pillars and boundary walls."""
    min_clear = 999.0
    for obs_center, obs_r in MAZE_PILLARS:
        dist_xy = float(np.linalg.norm(pos[:2] - obs_center[:2])) - obs_r
        min_clear = min(min_clear, dist_xy)
    wall_clear = min(
        pos[0] - cfg.bounds_min[0],
        cfg.bounds_max[0] - pos[0],
        pos[1] - cfg.bounds_min[1],
        cfg.bounds_max[1] - pos[1],
    )
    min_clear = min(min_clear, float(wall_clear))
    return (min_clear <= ROBOT_RADIUS_M), min_clear


def apply_safe_pillar_avoidance(pos: np.ndarray, move: np.ndarray) -> np.ndarray:
    """Gentle local reactive steering around known pillar geometry when pose is accurate."""
    candidate = pos + move
    for obs_center, obs_r in MAZE_PILLARS:
        vec = candidate[:2] - obs_center[:2]
        d = float(np.linalg.norm(vec))
        safe_r = obs_r + ROBOT_RADIUS_M + 0.12
        if 1e-6 < d < safe_r:
            push = (vec / d) * (safe_r - d)
            candidate[0] += push[0]
            candidate[1] += push[1]
    return candidate


# ---------------------------------------------------------------------------
# Scenario Builder: All 3 Sensors x All GitHub Fault Modes + Dual Counterexample
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ExperimentScenario:
    scenario_id: str
    fault_category: str
    target_sensor: str          # S1_VIO, S2_LIDAR, S3_UWB, NONE, or DUAL_S1_S2
    description: str
    faults: Tuple[FaultInjectionSpec, ...]
    fault_start_step: int = 12


def build_all_scenarios() -> List[ExperimentScenario]:
    scenarios: List[ExperimentScenario] = [
        ExperimentScenario(
            scenario_id="00_NOMINAL_ALL_HEALTHY",
            fault_category="NOMINAL",
            target_sensor="NONE",
            description="All 3 sensors healthy under nominal Gaussian noise.",
            faults=(),
            fault_start_step=-1,
        )
    ]

    sensor_ids = [s.sensor_id for s in DEFAULT_TRI_SENSORS]
    idx = 1

    # 1. Gradual Drift on S1, S2, S3
    for sid in sensor_ids:
        scenarios.append(ExperimentScenario(
            scenario_id=f"{idx:02d}_{sid}_GRADUAL_DRIFT",
            fault_category="GRADUAL_DRIFT",
            target_sensor=sid,
            description=f"{sid} drifts slowly (+0.030, -0.020, +0.005 m/step) from step 12.",
            faults=(FaultInjectionSpec(
                sensor_id=sid,
                fault_type=FaultType.GRADUAL_DRIFT,
                start_step=12,
                drift_rate_per_step=(0.030, -0.020, 0.005),
            ),),
            fault_start_step=12,
        ))
        idx += 1

    # 2. Heavy Drift on S1, S2, S3
    for sid in sensor_ids:
        scenarios.append(ExperimentScenario(
            scenario_id=f"{idx:02d}_{sid}_HEAVY_DRIFT",
            fault_category="HEAVY_DRIFT",
            target_sensor=sid,
            description=f"{sid} experiences severe accelerating drift from step 12.",
            faults=(FaultInjectionSpec(
                sensor_id=sid,
                fault_type=FaultType.HEAVY_DRIFT,
                start_step=12,
                drift_rate_per_step=(0.085, -0.060, 0.010),
                drift_accel_per_step2=(0.006, -0.004, 0.0),
            ),),
            fault_start_step=12,
        ))
        idx += 1

    # 3. Sudden Static Bias Jump on S1, S2, S3 (V7 PRIMARY_BIAS)
    for sid in sensor_ids:
        scenarios.append(ExperimentScenario(
            scenario_id=f"{idx:02d}_{sid}_SUDDEN_BIAS",
            fault_category="SUDDEN_BIAS",
            target_sensor=sid,
            description=f"{sid} jumps abruptly by (+1.10, -0.85, +0.15 m) at step 12.",
            faults=(FaultInjectionSpec(
                sensor_id=sid,
                fault_type=FaultType.SUDDEN_BIAS,
                start_step=12,
                bias_vector=(1.10, -0.85, 0.15),
            ),),
            fault_start_step=12,
        ))
        idx += 1

    # 4. Intermittent Outlier Bursts on S1, S2, S3 (V7 OUTLIER_BURSTS)
    for sid in sensor_ids:
        scenarios.append(ExperimentScenario(
            scenario_id=f"{idx:02d}_{sid}_OUTLIER_BURSTS",
            fault_category="OUTLIER_BURSTS",
            target_sensor=sid,
            description=f"{sid} emits 30% intermittent 2.4 m spikes from step 12.",
            faults=(FaultInjectionSpec(
                sensor_id=sid,
                fault_type=FaultType.OUTLIER_BURSTS,
                start_step=12,
                outlier_prob=0.30,
                outlier_magnitude=2.40,
            ),),
            fault_start_step=12,
        ))
        idx += 1

    # 5. Retimestamped Freeze on S1, S2, S3 (LIVE01 #1 Unresolved Gap!)
    for sid in sensor_ids:
        scenarios.append(ExperimentScenario(
            scenario_id=f"{idx:02d}_{sid}_RETIMESTAMPED_FREEZE",
            fault_category="RETIMESTAMPED_FREEZE",
            target_sensor=sid,
            description=f"{sid} freezes physical reading at step 12 while emitting fresh timestamps.",
            faults=(FaultInjectionSpec(
                sensor_id=sid,
                fault_type=FaultType.RETIMESTAMPED_FREEZE,
                start_step=12,
            ),),
            fault_start_step=12,
        ))
        idx += 1

    # 6. Sensor Blackout / NaN Dropout on S1, S2, S3 (V9-M16)
    for sid in sensor_ids:
        scenarios.append(ExperimentScenario(
            scenario_id=f"{idx:02d}_{sid}_SENSOR_BLACKOUT",
            fault_category="SENSOR_BLACKOUT",
            target_sensor=sid,
            description=f"{sid} suffers complete feed blackout (NaN) from step 12.",
            faults=(FaultInjectionSpec(
                sensor_id=sid,
                fault_type=FaultType.SENSOR_BLACKOUT,
                start_step=12,
            ),),
            fault_start_step=12,
        ))
        idx += 1

    # 7. Dual Sensor Failure Stress Test / Counterexample (Research Integrity!)
    scenarios.append(ExperimentScenario(
        scenario_id=f"{idx:02d}_DUAL_S1_DRIFT_S2_FREEZE",
        fault_category="DUAL_SENSOR_FAILURE",
        target_sensor="DUAL_S1_S2",
        description="Stress counterexample: S1 heavy drift + S2 retimestamped freeze simultaneously (expect Fail-Closed Abstain).",
        faults=(
            FaultInjectionSpec(
                sensor_id="S1_VIO",
                fault_type=FaultType.HEAVY_DRIFT,
                start_step=12,
                drift_rate_per_step=(0.10, -0.07, 0.0),
                drift_accel_per_step2=(0.005, 0.0, 0.0),
            ),
            FaultInjectionSpec(
                sensor_id="S2_LIDAR",
                fault_type=FaultType.RETIMESTAMPED_FREEZE,
                start_step=12,
            ),
        ),
        fault_start_step=12,
    ))

    return scenarios


# ---------------------------------------------------------------------------
# Single Episode Execution
# ---------------------------------------------------------------------------
def run_single_arm_episode(
    scenario: ExperimentScenario,
    arm_name: str,
    num_steps: int = 45,
    base_seed: int = 202601,
    verifier_config: Optional[VerifierConfig] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Execute one deterministic 3D maze exploration episode for a given arm."""
    sensor_ids = tuple(s.sensor_id for s in DEFAULT_TRI_SENSORS)
    np.random.seed(base_seed)  # Seed frontier_exploration internal sub-sampling deterministically

    sim = TriSensorSimulator(
        sensors=DEFAULT_TRI_SENSORS,
        faults=list(scenario.faults),
        seed=base_seed + 17,
    )
    if arm_name == "NAIVE_AVG":
        fusion_engine: Any = NaiveAverageFusion(sensor_ids)
    elif arm_name == "TWO_SENSOR_MIN_SIGMA":
        fusion_engine = TwoSensorMinSigmaBaseline(sensor_ids)
    elif arm_name == "TRI_SENSOR_VERIFIER":
        fusion_engine = TriSensorVerifier(sensor_ids, verifier_config or VerifierConfig())
    else:
        raise ValueError(f"Unknown arm: {arm_name}")

    planner = FrontierExplorationEngine(MAZE_CFG)
    true_eval_grid = OccupancyVoxelGrid3D(MAZE_CFG)

    true_pos = START_POS.copy()
    yaw = 0.0
    vel = np.zeros(3, dtype=np.float64)

    display_errors: List[float] = []
    fault_window_errors: List[float] = []
    telemetry_rows: List[Dict[str, Any]] = []
    audit_records: List[Dict[str, Any]] = []

    first_detection_step: Optional[int] = None
    fault_active_ticks = 0
    correct_isolation_ticks = 0
    healthy_ticks = 0
    false_alarm_ticks = 0
    probation_healthy_ticks = 0
    excluded_faulty_samples = 0
    abstain_steps = 0
    sim_collision_ticks = 0
    min_clearance = 999.0

    for step in range(num_steps):
        obs_true_pos = true_pos.copy()

        # 1. Ground-truth LiDAR rays in body frame
        true_hits = simulate_maze_lidar_hits(obs_true_pos, MAZE_CFG)
        hits_rel = [h - obs_true_pos for h in true_hits]
        true_eval_grid.integrate_sensor_scan(obs_true_pos, true_hits)
        true_cov_pct = true_eval_grid.get_coverage_ratio() * 100.0

        # 2. Sample 3 sensors
        readings = sim.sample(step, obs_true_pos)
        gt_faulty_ids = [sid for sid, r in readings.items() if r.gt_fault_active]

        # 3. Run fusion / self-verification
        out = fusion_engine.verify_and_fuse(readings)

        # 4. Evaluate accuracy, isolation, false alarm & display exclusion
        disp_err = float("nan")
        if out.display_pos is not None and np.all(np.isfinite(out.display_pos)):
            disp_err = float(np.linalg.norm(out.display_pos - obs_true_pos))
            display_errors.append(disp_err)
            if gt_faulty_ids:
                fault_window_errors.append(disp_err)
        else:
            abstain_steps += 1

        if gt_faulty_ids:
            fault_active_ticks += 1
            if len(gt_faulty_ids) == 1:
                fid = gt_faulty_ids[0]
                if fid in out.quarantined_sensors and fid not in out.used_sensors:
                    correct_isolation_ticks += 1
                    excluded_faulty_samples += 1
                    if first_detection_step is None:
                        first_detection_step = step
            else:
                if not out.trusted and out.action == "ABSTAIN_SAFE_STOP":
                    correct_isolation_ticks += 1
                    excluded_faulty_samples += len(gt_faulty_ids)
                    if first_detection_step is None:
                        first_detection_step = step
        else:
            healthy_ticks += 1
            if len(out.quarantined_sensors) > 0:
                if all(v.startswith("RECOVERY_PROBATION") for v in out.quarantined_sensors.values()):
                    probation_healthy_ticks += 1
                else:
                    false_alarm_ticks += 1

        for ev in out.audit_events:
            audit_records.append({
                "scenario_id": scenario.scenario_id,
                "arm": arm_name,
                **ev,
                "excluded_raw_values": out.excluded_raw_values,
            })

        # 5. Act in the real maze using the arm's trusted control estimate
        if out.trusted and out.control_pos is not None:
            est_pos = out.control_pos
            believed_hits = [est_pos + rel for rel in hits_rel]
            decision = planner.step_exploration(
                drone_pos=est_pos,
                drone_yaw=yaw,
                drone_vel=vel,
                sensor_hits=believed_hits,
            )
            target = decision["target_pos"]
            delta = target - est_pos
            dist = float(np.linalg.norm(delta))
            if dist > 0.05:
                move = (delta / dist) * min(0.55, dist)
                believed_next = apply_safe_pillar_avoidance(est_pos, move)
                actual_move = believed_next - est_pos
                next_true = true_pos + actual_move
                hit_wall = (
                    next_true[0] <= MAZE_CFG.bounds_min[0] + ROBOT_RADIUS_M
                    or next_true[0] >= MAZE_CFG.bounds_max[0] - ROBOT_RADIUS_M
                    or next_true[1] <= MAZE_CFG.bounds_min[1] + ROBOT_RADIUS_M
                    or next_true[1] >= MAZE_CFG.bounds_max[1] - ROBOT_RADIUS_M
                )
                next_true[0] = float(np.clip(next_true[0], MAZE_CFG.bounds_min[0] + 0.15, MAZE_CFG.bounds_max[0] - 0.15))
                next_true[1] = float(np.clip(next_true[1], MAZE_CFG.bounds_min[1] + 0.15, MAZE_CFG.bounds_max[1] - 0.15))
                next_true[2] = float(np.clip(next_true[2], 0.4, 2.1))
                true_pos = next_true
                yaw = decision["target_yaw"]
                vel = actual_move / 0.20

                collided, clr = check_physical_collision(true_pos, MAZE_CFG)
                min_clearance = min(min_clearance, clr)
                if collided or hit_wall:
                    sim_collision_ticks += 1
        else:
            vel = np.zeros(3, dtype=np.float64)
            _, clr = check_physical_collision(true_pos, MAZE_CFG)
            min_clearance = min(min_clearance, clr)

        # 6. Append complete tick-by-tick telemetry row
        def fmt_pos(arr: Optional[np.ndarray]) -> Tuple[Any, Any, Any]:
            if arr is None:
                return "", "", ""
            return (
                round(float(arr[0]), 4) if math.isfinite(float(arr[0])) else "NaN",
                round(float(arr[1]), 4) if math.isfinite(float(arr[1])) else "NaN",
                round(float(arr[2]), 4) if math.isfinite(float(arr[2])) else "NaN",
            )

        s1x, s1y, s1z = fmt_pos(readings["S1_VIO"].position)
        s2x, s2y, s2z = fmt_pos(readings["S2_LIDAR"].position)
        s3x, s3y, s3z = fmt_pos(readings["S3_UWB"].position)
        dx, dy, dz = fmt_pos(out.display_pos)

        telemetry_rows.append({
            "scenario_id": scenario.scenario_id,
            "arm": arm_name,
            "step": step,
            "true_x": round(float(obs_true_pos[0]), 4),
            "true_y": round(float(obs_true_pos[1]), 4),
            "true_z": round(float(obs_true_pos[2]), 4),
            "s1_x": s1x, "s1_y": s1y, "s1_z": s1z,
            "s2_x": s2x, "s2_y": s2y, "s2_z": s2z,
            "s3_x": s3x, "s3_y": s3y, "s3_z": s3z,
            "display_x": dx, "display_y": dy, "display_z": dz,
            "trusted": out.trusted,
            "mode": out.mode,
            "action": out.action,
            "used_sensors": "|".join(out.used_sensors),
            "quarantined_sensors": "|".join(f"{k}:{v}" for k, v in out.quarantined_sensors.items()),
            "gt_faulty_sensors": "|".join(gt_faulty_ids),
            "display_error_m": round(disp_err, 4) if math.isfinite(disp_err) else "",
            "z_s1_s2": out.pairwise_z.get("S1_VIO_vs_S2_LIDAR", ""),
            "z_s2_s3": out.pairwise_z.get("S2_LIDAR_vs_S3_UWB", ""),
            "z_s1_s3": out.pairwise_z.get("S1_VIO_vs_S3_UWB", ""),
            "cusum_s1_s2": out.pairwise_cusum.get("S1_VIO_vs_S2_LIDAR", ""),
            "cusum_s2_s3": out.pairwise_cusum.get("S2_LIDAR_vs_S3_UWB", ""),
            "cusum_s1_s3": out.pairwise_cusum.get("S1_VIO_vs_S3_UWB", ""),
            "true_maze_coverage_pct": round(true_cov_pct, 2),
        })

    estimate_count = len(display_errors)
    rmse_all: Optional[float] = (
        round(float(np.sqrt(np.mean(np.square(display_errors)))), 4)
        if estimate_count > 0
        else None
    )
    max_err: Optional[float] = (
        round(float(np.max(display_errors)), 4)
        if estimate_count > 0
        else None
    )
    rmse_fault: Optional[float] = (
        round(float(np.sqrt(np.mean(np.square(fault_window_errors)))), 4)
        if fault_window_errors
        else (0.0 if fault_active_ticks == 0 else None)
    )
    det_latency = (
        (first_detection_step - scenario.fault_start_step)
        if (first_detection_step is not None and scenario.fault_start_step >= 0)
        else None
    )
    iso_acc = (correct_isolation_ticks / fault_active_ticks * 100.0) if fault_active_ticks > 0 else 100.0
    far_pct = (false_alarm_ticks / healthy_ticks * 100.0) if healthy_ticks > 0 else 0.0
    probation_pct = (probation_healthy_ticks / healthy_ticks * 100.0) if healthy_ticks > 0 else 0.0

    summary = {
        "scenario_id": scenario.scenario_id,
        "fault_category": scenario.fault_category,
        "target_sensor": scenario.target_sensor,
        "arm": arm_name,
        "seed": base_seed,
        "steps": num_steps,
        "estimate_count": estimate_count,
        "abstain_steps": abstain_steps,
        "position_rmse_m": rmse_all,
        "fault_window_rmse_m": rmse_fault,
        "max_display_error_m": max_err,
        "detection_latency_steps": det_latency,
        "isolation_accuracy_pct": round(iso_acc, 1),
        "false_alarm_rate_pct": round(far_pct, 1),
        "probation_healthy_pct": round(probation_pct, 1),
        "excluded_faulty_samples": excluded_faulty_samples,
        "true_maze_coverage_pct": round(true_eval_grid.get_coverage_ratio() * 100.0, 2),
        "simulation_collision_ticks": sim_collision_ticks,
        "min_clearance_m": round(min_clearance, 3),
    }
    return summary, telemetry_rows, audit_records


# Exact two-sided 95% Student-t critical values (t_{0.975, df}) for df = 1..30
_T_CRIT_95: Dict[int, float] = {
    1: 12.7062, 2: 4.3027, 3: 3.1824, 4: 2.7764, 5: 2.5706,
    6: 2.4469, 7: 2.3646, 8: 2.3060, 9: 2.2622, 10: 2.2281,
    11: 2.2010, 12: 2.1788, 13: 2.1604, 14: 2.1448, 15: 2.1314,
    16: 2.1199, 17: 2.1098, 18: 2.1009, 19: 2.0930, 20: 2.0860,
    21: 2.0796, 22: 2.0739, 23: 2.0687, 24: 2.0639, 25: 2.0595,
    26: 2.0555, 27: 2.0518, 28: 2.0484, 29: 2.0452, 30: 2.0423,
}


def _mean_std_ci95(values: List[float]) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    clean = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    n = len(clean)
    if n == 0:
        return None, None, None
    mean_v = float(np.mean(clean))
    if n == 1:
        return round(mean_v, 4), 0.0, 0.0
    std_v = float(np.std(clean, ddof=1))
    df = n - 1
    t_crit = _T_CRIT_95.get(df, 1.9600)
    ci_half = t_crit * std_v / math.sqrt(n)
    return round(mean_v, 4), round(std_v, 4), round(ci_half, 4)


def _write_run2_summary_txt(
    root_logs: Path,
    run_name: str,
    seed0_summaries: List[Dict[str, Any]],
    multi_seed_rows: List[Dict[str, Any]],
    all_seed_episodes: List[Dict[str, Any]],
    all_audit_events: List[Dict[str, Any]],
    num_seeds: int,
    logs_root: Path,
) -> Path:
    arms = ["NAIVE_AVG", "TWO_SENSOR_MIN_SIGMA", "TRI_SENSOR_VERIFIER"]
    lines: List[str] = [
        "=" * 82,
        f"EXPERIMENT LOG SUMMARY — RUN #2 ({run_name})",
        "Project: Tri-Sensor Self-Verification & Fault Isolation in 3D Maze Exploration",
        f"Date: {datetime.datetime.now().astimezone().isoformat(timespec='seconds')}",
        "Status: Simulation-Only Benchmark (NOT Gate B Authorized; No Hardware Validation)",
        "=" * 82,
        "",
        "1. RUN #2 UPGRADES OVER RUN #1",
        "------------------------------",
        "- Layer 1B Physical Step-Velocity Guard (bounded_braking.py inspired):",
        "  max_step_speed_m_per_s = 4.25 m/s (0.85 m/step + 0.50 m noise margin = 1.35 m/step).",
        "- Layer 3 Winsorized Deterministic Page CUSUM:",
        "  Decouples spike gate (raw z > 3.2) from drift accumulator (z_cusum = min(z, 3.2)).",
        "  NOTE: Deterministic Page CUSUM reflects at 0 and is NOT Ville-anytime-valid.",
        "- Layer 4B Universal Recovery Probation Gate (CEO PR #13 Review Fix):",
        "  Enforced uniformly across all fusion branches; never readmits quarantined sensors early.",
        f"- Multi-Seed Statistical Evaluation: {num_seeds} deterministic seeds x 20 scenarios x 3 arms",
        f"  = {len(all_seed_episodes)} full 3D subterranean maze episodes with Mean +/- Std & 95% CI.",
        "",
        "2. SEED-0 DIRECT COMPARISON (IDENTICAL SEEDS TO RUN #1, 20 SCENARIOS)",
        "---------------------------------------------------------------------",
        f"{'Arm':22s} {'Mean RMSE':>10s} {'Max RMSE':>10s} {'Worst Tick':>11s} {'SimColl':>8s} {'Mean Cov':>9s} {'Mean FAR':>9s}",
        "-" * 82,
    ]

    for arm in arms:
        rows = [r for r in seed0_summaries if r["arm"] == arm]
        rmses = [r["position_rmse_m"] for r in rows if r["position_rmse_m"] is not None]
        maxes = [r["max_display_error_m"] for r in rows if r["max_display_error_m"] is not None]
        colls = sum(r["simulation_collision_ticks"] for r in rows)
        cov = float(np.mean([r["true_maze_coverage_pct"] for r in rows]))
        far = float(np.mean([r["false_alarm_rate_pct"] for r in rows]))
        m_rmse = f"{np.mean(rmses):.4f} m" if rmses else "Unavailable"
        x_rmse = f"{np.max(rmses):.4f} m" if rmses else "Unavailable"
        w_tick = f"{np.max(maxes):.4f} m" if maxes else "Unavailable"
        lines.append(f"{arm:22s} {m_rmse:>10s} {x_rmse:>10s} {w_tick:>11s} {colls:8d} {cov:8.1f}% {far:8.2f}%")

    lines += [
        "",
        f"3. MULTI-SEED AGGREGATE ({num_seeds} SEEDS x 20 SCENARIOS = {num_seeds * 20} EPISODES / ARM)",
        "---------------------------------------------------------------------",
        f"{'Arm':22s} {'RMSE Mean +/- 95%CI':>22s} {'Cov Mean +/- 95%CI':>21s} {'Total SimColl':>14s} {'Mean Iso':>9s} {'Mean FAR':>9s}",
        "-" * 100,
    ]
    for arm in arms:
        eps = [r for r in all_seed_episodes if r["arm"] == arm]
        rm_m, _, rm_ci = _mean_std_ci95([r["position_rmse_m"] for r in eps if r["position_rmse_m"] is not None])
        cv_m, _, cv_ci = _mean_std_ci95([r["true_maze_coverage_pct"] for r in eps])
        tot_coll = sum(r["simulation_collision_ticks"] for r in eps)
        iso_m = float(np.mean([r["isolation_accuracy_pct"] for r in eps]))
        far_m = float(np.mean([r["false_alarm_rate_pct"] for r in eps]))
        rmse_str = f"{rm_m:.4f} +/- {rm_ci:.4f} m" if rm_m is not None else "Unavailable"
        cov_str = f"{cv_m:.1f} +/- {cv_ci:.1f}%" if cv_m is not None else "Unavailable"
        lines.append(f"{arm:22s} {rmse_str:>22s} {cov_str:>21s} {tot_coll:14d} {iso_m:8.1f}% {far_m:8.2f}%")

    # Direct Run #1 vs Run #2 comparison on OUTLIER_BURSTS if Run #1 exists
    v1_csv = logs_root / "tri_sensor_maze_v1" / "summary_table.csv"
    if v1_csv.is_file():
        with open(v1_csv, "r", encoding="utf-8") as f:
            v1_rows = list(csv.DictReader(f))
        v1_tri = {r["scenario_id"]: r for r in v1_rows if r["arm"] == "TRI_SENSOR_VERIFIER"}
        v2_tri = {r["scenario_id"]: r for r in seed0_summaries if r["arm"] == "TRI_SENSOR_VERIFIER"}
        lines += [
            "",
            "4. RUN #1 vs. RUN #2 ABLATION (SAME SEED-0, TRI_SENSOR_VERIFIER)",
            "-----------------------------------------------------------------",
            f"{'Scenario':34s} {'V1 FAR':>8s} {'V2 FAR':>8s} {'V2 Prob%':>9s} {'V1 RMSE':>9s} {'V2 RMSE':>9s} {'V1 Lat':>7s} {'V2 Lat':>7s}",
            "-" * 96,
        ]
        for sid, r2 in v2_tri.items():
            r1 = v1_tri.get(sid)
            if not r1:
                continue
            if "OUTLIER" in sid or "GRADUAL" in sid or "HEAVY" in sid or "DUAL" in sid or "NOMINAL" in sid:
                v1_far = float(r1["false_alarm_rate_pct"])
                v1_rmse = float(r1["position_rmse_m"])
                v1_lat = r1["detection_latency_steps"] or "-"
                v2_lat = str(r2["detection_latency_steps"]) if r2["detection_latency_steps"] is not None else "-"
                v2_rmse = f"{r2['position_rmse_m']:.4f}" if r2["position_rmse_m"] is not None else "Unavail"
                lines.append(
                    f"{sid:34s} {v1_far:7.1f}% {r2['false_alarm_rate_pct']:7.1f}% "
                    f"{r2['probation_healthy_pct']:8.1f}% {v1_rmse:9.4f} {v2_rmse:>9s} {v1_lat:>7s} {v2_lat:>7s}"
                )

    # Audit breakdown
    ev_counts: Dict[str, int] = {}
    for ev in all_audit_events:
        k = str(ev.get("event", "UNKNOWN"))
        ev_counts[k] = ev_counts.get(k, 0) + 1
    lines += [
        "",
        "5. AUDIT EVENT BREAKDOWN (SEED-0 SEPARATED AUDIT LOG)",
        "-----------------------------------------------------",
        f"Total separated audit events: {len(all_audit_events)}",
    ]
    for k, v in sorted(ev_counts.items()):
        lines.append(f"  * {k:24s}: {v}")

    lines += [
        "",
        "6. REMAINING KNOWN LIMITATIONS (FOR RUN #3 & RUN #4)",
        "----------------------------------------------------",
        "1) Recovery Probation Availability Trade-off on OUTLIER_BURSTS:",
        "   Non-probation FAR dropped to ~0%, while legitimate 4-step recovery probation",
        "   keeps recently spiked channels out of fusion briefly (2 healthy peers continue).",
        "2) Gradual Drift Onset Latency (~5-6 steps):",
        "   Inherent noise-floor detectability limit for 0.030 m/step drift.",
        "3) Common-Mode Simultaneous Drift (2 sensors drifting identically):",
        "   Not yet mitigated; planned for Run #3 / Run #4 (dynamics check / on-demand anchor).",
        "4) Uncertainty Covariance Output for RobustTubeCLBF:",
        "   Planned next in Step 2 (exporting cov_p / uncertainty_radius_m into v9/robust_tube_clbf.py).",
        "=" * 82,
    ]
    out_path = root_logs / "RUN_02_SUMMARY.txt"
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


# ---------------------------------------------------------------------------
# Full Suite Runner + Detailed Separated Logging + Multi-Seed CI
# ---------------------------------------------------------------------------
def run_full_experiment(
    run_name: Optional[str] = None,
    num_steps: int = 45,
    num_seeds: int = 5,
    logs_root: Optional[Path] = None,
    verifier_config: Optional[VerifierConfig] = None,
) -> Path:
    t0 = time.time()
    if run_name is None:
        run_name = "tri_sensor_maze_v2_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S")

    base_logs_root = Path(logs_root) if logs_root is not None else Path("research/tri_sensor_verification/logs")
    root_logs = base_logs_root / run_name

    # CEO Review Point #1: Refuse to overwrite an existing non-empty run folder!
    if root_logs.exists() and any(root_logs.iterdir()):
        raise FileExistsError(
            f"Refusing to overwrite existing run directory: {root_logs}. "
            "Pass a new unique run_name or leave run_name=None for timestamped output."
        )

    per_scen_dir = root_logs / "per_scenario"
    fig_dir = root_logs / "figures"
    per_scen_dir.mkdir(parents=True, exist_ok=True)
    fig_dir.mkdir(parents=True, exist_ok=True)

    scenarios = build_all_scenarios()
    arms = ["NAIVE_AVG", "TWO_SENSOR_MIN_SIGMA", "TRI_SENSOR_VERIFIER"]
    cfg_used = verifier_config or VerifierConfig()
    seed_offsets = [10000 * k for k in range(num_seeds)]
    scenario_seeds = {
        scen.scenario_id: [202600 + s_idx * 100 + off for off in seed_offsets]
        for s_idx, scen in enumerate(scenarios)
    }

    # 1. Save experiment config + complete provenance
    config_payload = {
        "run_name": run_name,
        "created_at": datetime.datetime.now().astimezone().isoformat(),
        "provenance": _collect_provenance(),
        "num_steps_per_episode": num_steps,
        "num_seeds": num_seeds,
        "seed_offsets": seed_offsets,
        "scenario_seeds": scenario_seeds,
        "maze_config": asdict(MAZE_CFG),
        "sensors": [asdict(s) for s in DEFAULT_TRI_SENSORS],
        "verifier_config": asdict(cfg_used),
        "arms": arms,
        "scenario_count": len(scenarios),
    }
    (root_logs / "experiment_config.json").write_text(
        json.dumps(config_payload, indent=2), encoding="utf-8"
    )

    seed0_summaries: List[Dict[str, Any]] = []
    all_seed_episodes: List[Dict[str, Any]] = []
    all_audit_events: List[Dict[str, Any]] = []
    showcase_telemetry: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}

    showcase_ids = {
        "00_NOMINAL_ALL_HEALTHY",
        "01_S1_VIO_GRADUAL_DRIFT",
        "04_S1_VIO_HEAVY_DRIFT",
        "05_S2_LIDAR_HEAVY_DRIFT",
        "09_S3_UWB_SUDDEN_BIAS",
        "10_S1_VIO_OUTLIER_BURSTS",
        "14_S2_LIDAR_RETIMESTAMPED_FREEZE",
        "16_S1_VIO_SENSOR_BLACKOUT",
        "19_DUAL_S1_DRIFT_S2_FREEZE",
    }

    total_runs = len(scenarios) * len(arms) * num_seeds
    print("=" * 84)
    print(f"Running Tri-Sensor Maze Experiment Run #2 ({len(scenarios)} scenarios x {len(arms)} arms x {num_seeds} seeds = {total_runs} runs)")
    print(f"Logs directory: {root_logs}")
    print("=" * 84)

    for s_idx, scen in enumerate(scenarios):
        scen_rows_seed0: List[Dict[str, Any]] = []
        for seed_idx, offset in enumerate(seed_offsets):
            ep_seed = 202600 + s_idx * 100 + offset
            for arm in arms:
                summary, rows, audits = run_single_arm_episode(
                    scenario=scen,
                    arm_name=arm,
                    num_steps=num_steps,
                    base_seed=ep_seed,
                    verifier_config=cfg_used,
                )
                all_seed_episodes.append(summary)
                if seed_idx == 0:
                    seed0_summaries.append(summary)
                    scen_rows_seed0.extend(rows)
                    all_audit_events.extend(audits)
                    if scen.scenario_id in showcase_ids:
                        showcase_telemetry.setdefault(scen.scenario_id, {})[arm] = rows

        # Save detailed per-scenario CSV log for seed 0
        csv_path = per_scen_dir / f"{scen.scenario_id}_telemetry.csv"
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(scen_rows_seed0[0].keys()))
            writer.writeheader()
            writer.writerows(scen_rows_seed0)

        s_naive = seed0_summaries[-3]
        s_two = seed0_summaries[-2]
        s_tri = seed0_summaries[-1]
        n_str = f"{s_naive['position_rmse_m']:.3f}m" if s_naive["position_rmse_m"] is not None else "Unavail"
        t2_str = f"{s_two['position_rmse_m']:.3f}m" if s_two["position_rmse_m"] is not None else "Unavail"
        t3_str = f"{s_tri['position_rmse_m']:.3f}m" if s_tri["position_rmse_m"] is not None else "Unavail"
        print(
            f"[{s_idx+1:02d}/{len(scenarios):02d}] {scen.scenario_id:34s} | "
            f"RMSE: Naive={n_str}, 2-Sens={t2_str}, Tri={t3_str} | "
            f"Iso={s_tri['isolation_accuracy_pct']:5.1f}% | FAR={s_tri['false_alarm_rate_pct']:4.1f}% | "
            f"Lat={str(s_tri['detection_latency_steps']):>4s}"
        )

    # 2. Save Master Seed-0 Summary CSV
    summary_csv = root_logs / "summary_table.csv"
    with open(summary_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(seed0_summaries[0].keys()))
        writer.writeheader()
        writer.writerows(seed0_summaries)

    # 3. Save All Multi-Seed Episodes CSV + Aggregated Multi-Seed CI Table
    with open(root_logs / "multi_seed_episodes.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(all_seed_episodes[0].keys()))
        writer.writeheader()
        writer.writerows(all_seed_episodes)

    multi_seed_rows: List[Dict[str, Any]] = []
    for scen in scenarios:
        for arm in arms:
            eps = [e for e in all_seed_episodes if e["scenario_id"] == scen.scenario_id and e["arm"] == arm]
            rm_m, rm_s, rm_ci = _mean_std_ci95([e["position_rmse_m"] for e in eps if e["position_rmse_m"] is not None])
            cv_m, cv_s, cv_ci = _mean_std_ci95([e["true_maze_coverage_pct"] for e in eps])
            iso_m, iso_s, iso_ci = _mean_std_ci95([e["isolation_accuracy_pct"] for e in eps])
            far_m, far_s, far_ci = _mean_std_ci95([e["false_alarm_rate_pct"] for e in eps])
            prob_m, _, _ = _mean_std_ci95([e["probation_healthy_pct"] for e in eps])
            lat_vals = [e["detection_latency_steps"] for e in eps if e["detection_latency_steps"] is not None]
            lat_m, lat_s, _ = _mean_std_ci95(lat_vals)
            multi_seed_rows.append({
                "scenario_id": scen.scenario_id,
                "fault_category": scen.fault_category,
                "target_sensor": scen.target_sensor,
                "arm": arm,
                "num_seeds": num_seeds,
                "rmse_mean_m": rm_m,
                "rmse_std_m": rm_s,
                "rmse_ci95_m": rm_ci,
                "coverage_mean_pct": cv_m,
                "coverage_std_pct": cv_s,
                "coverage_ci95_pct": cv_ci,
                "isolation_mean_pct": iso_m,
                "isolation_std_pct": iso_s,
                "isolation_ci95_pct": iso_ci,
                "far_mean_pct": far_m,
                "far_std_pct": far_s,
                "far_ci95_pct": far_ci,
                "probation_healthy_mean_pct": prob_m,
                "latency_mean_steps": lat_m,
                "latency_std_steps": lat_s,
                "total_simulation_collision_ticks": sum(e["simulation_collision_ticks"] for e in eps),
                "total_abstain_steps": sum(e["abstain_steps"] for e in eps),
            })

    with open(root_logs / "multi_seed_summary.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(multi_seed_rows[0].keys()))
        writer.writeheader()
        writer.writerows(multi_seed_rows)

    # 4. Save Master Summary JSON
    elapsed = round(time.time() - t0, 2)
    (root_logs / "summary_report.json").write_text(
        json.dumps(
            {
                "run_name": run_name,
                "num_seeds": num_seeds,
                "elapsed_seconds": elapsed,
                "summaries": seed0_summaries,
                "multi_seed_summary": multi_seed_rows,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # 5. Save Separate Quarantine Audit Log (JSONL)
    with open(root_logs / "audit_quarantine_events.jsonl", "w", encoding="utf-8") as f:
        for ev in all_audit_events:
            f.write(json.dumps(ev) + "\n")

    # 6. Save compact dashboard payload
    dashboard_payload = {
        "run_name": run_name,
        "num_seeds": num_seeds,
        "elapsed_seconds": elapsed,
        "pillars": [[float(p[0][0]), float(p[0][1]), float(p[1])] for p in MAZE_PILLARS],
        "bounds": [MAZE_CFG.bounds_min[0], MAZE_CFG.bounds_max[0], MAZE_CFG.bounds_min[1], MAZE_CFG.bounds_max[1]],
        "summaries": seed0_summaries,
        "multi_seed_summary": multi_seed_rows,
        "showcase": showcase_telemetry,
        "audit_sample": all_audit_events[:150],
        "total_audit_events": len(all_audit_events),
    }
    (root_logs / "dashboard_payload.json").write_text(
        json.dumps(dashboard_payload), encoding="utf-8"
    )

    # 7. Write human-readable Run #2 summary & ablation report
    _write_run2_summary_txt(
        root_logs=root_logs,
        run_name=run_name,
        seed0_summaries=seed0_summaries,
        multi_seed_rows=multi_seed_rows,
        all_seed_episodes=all_seed_episodes,
        all_audit_events=all_audit_events,
        num_seeds=num_seeds,
        logs_root=base_logs_root,
    )

    # Update pointer to latest run (only for default logs root)
    (base_logs_root / "LATEST_RUN.txt").write_text(str(root_logs), encoding="utf-8")

    print("=" * 84)
    print(f"Completed {total_runs} runs in {elapsed:.2f}s. Logs saved to: {root_logs}")
    print("=" * 84)
    return root_logs


if __name__ == "__main__":
    run_full_experiment(run_name=None, num_seeds=5)
