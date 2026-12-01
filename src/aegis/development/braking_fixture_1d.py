"""Minimal 1D braking & fallback control test fixture.

Separates plant true state from controller observations to prevent hidden-state
leakage, reuses DelayedSlewBrake for actuator delay/ramp/cap/power-loss, and
verifies physical stopping outcomes including exact inter-sample impact/stop
kinematics.
"""
from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
import re
from typing import Callable

from .bounded_braking import scalar
from .dynamic_braking import DelayedSlewBrake

_SCENARIO_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def validate_scenario_name(name: str) -> str:
    """Ensure scenario names cannot escape output directories."""
    if not isinstance(name, str) or not _SCENARIO_NAME_RE.fullmatch(name):
        raise ValueError(
            f"Invalid scenario name {name!r}: only ASCII letters, digits, '_' and '-' are allowed"
        )
    return name


def _safe_child_path(output_dir: Path, filename: str) -> Path:
    base = output_dir.resolve()
    candidate = (base / filename).resolve()
    if candidate.parent != base:
        raise ValueError(f"Refusing path outside output directory: {filename!r}")
    return candidate


@dataclass(frozen=True)
class SensorObservation:
    """Only interface exposed to controllers (no true plant/fault state)."""

    tick: int
    timestamp_s: float
    measured_position_m: float
    measured_velocity_m_s: float
    obstacle_position_m: float


@dataclass(frozen=True)
class ActuatorSpec:
    delay_ticks: int
    slew_n_s: float
    cap_n: float


@dataclass(frozen=True)
class ScenarioConfig:
    name: str
    dt_s: float = 0.02
    max_ticks: int = 250
    mass_kg: float = 10.0
    initial_position_m: float = 0.0
    initial_velocity_m_s: float = 5.0
    obstacle_position_m: float = 10.0
    primary_actuator: ActuatorSpec = ActuatorSpec(delay_ticks=0, slew_n_s=1000.0, cap_n=50.0)
    backup_actuator: ActuatorSpec | None = None
    power_loss_tick: int | None = None
    backup_available: bool = True
    disturbance_n: float = 0.0
    position_noise_m: float = 0.0
    velocity_noise_m_s: float = 0.0
    stop_velocity_eps_m_s: float = 1e-3

    def __post_init__(self) -> None:
        validate_scenario_name(self.name)


@dataclass(frozen=True)
class StepRecord:
    tick: int
    tick_start_time_s: float
    tick_end_time_s: float
    start_position_m: float
    start_velocity_m_s: float
    end_position_m: float
    end_velocity_m_s: float
    distance_to_obstacle_start_m: float
    distance_to_obstacle_end_m: float
    segment_min_clearance_m: float
    observed_position_start_m: float
    observed_velocity_start_m_s: float
    commanded_brake_force_n: float
    primary_force_n: float
    backup_force_n: float
    actual_brake_force_n: float
    primary_powered: bool
    backup_engaged: bool
    disturbance_n: float
    collided: bool
    impact_time_s: float | None
    impact_velocity_m_s: float | None
    physically_stopped_at_end: bool


@dataclass(frozen=True)
class EpisodeResult:
    scenario: str
    outcome: str
    physically_stopped: bool
    collided: bool
    brake_cmd_time_s: float | None
    brake_engage_time_s: float | None
    stop_time_s: float | None
    stopping_distance_m: float | None
    impact_time_s: float | None
    impact_velocity_m_s: float | None
    min_clearance_m: float
    final_position_m: float
    final_velocity_m_s: float
    max_actual_brake_force_n: float
    steps: tuple[StepRecord, ...]


class FallbackBrakeController:
    """Observation-only braking controller with conservative stopping trigger.

    Decides solely from SensorObservation; has zero access to plant internals,
    actual brake force, power state, or disturbance.
    """

    def __init__(self, *, max_brake_force_n: float, trigger_margin_m: float = 0.5,
                 assumed_decel_m_s2: float = 2.0):
        self.max_brake_force_n = scalar(max_brake_force_n, "max_brake_force_n", positive=True)
        self.trigger_margin_m = scalar(trigger_margin_m, "trigger_margin_m")
        self.assumed_decel_m_s2 = scalar(assumed_decel_m_s2, "assumed_decel_m_s2", positive=True)
        self.latched = False

    def compute_brake_command(self, obs: SensorObservation) -> float:
        if not isinstance(obs, SensorObservation):
            raise TypeError("controller only accepts SensorObservation")
        v = max(0.0, obs.measured_velocity_m_s)
        clearance = obs.obstacle_position_m - obs.measured_position_m
        est_stop_dist = (v * v) / (2.0 * self.assumed_decel_m_s2)
        if self.latched or clearance <= est_stop_dist + self.trigger_margin_m:
            self.latched = True
            return -self.max_brake_force_n if v > 0.0 else 0.0
        return 0.0


def _segment_max_position(p0: float, v0: float, acc: float, dt: float) -> float:
    candidates = [p0, p0 + v0 * dt + 0.5 * acc * dt * dt]
    if acc < 0.0:
        t_peak = -v0 / acc
        if 0.0 < t_peak < dt:
            candidates.append(p0 + v0 * t_peak + 0.5 * acc * t_peak * t_peak)
    return max(candidates)


def _first_impact_dt(p0: float, v0: float, acc: float, dt: float, obs_pos: float) -> float:
    """Exact earliest tau in [0, dt] where p0 + v0*tau + 0.5*acc*tau^2 == obs_pos."""
    d = obs_pos - p0
    if d <= 0.0:
        return 0.0
    if abs(acc) <= 1e-15:
        if v0 <= 0.0:
            return dt
        return min(dt, max(0.0, d / v0))
    disc = max(0.0, v0 * v0 + 2.0 * acc * d)
    sqrt_disc = math.sqrt(disc)
    roots = [(-v0 - sqrt_disc) / acc, (-v0 + sqrt_disc) / acc]
    valid = [min(dt, max(0.0, r)) for r in roots if -1e-12 <= r <= dt + 1e-12]
    if not valid:
        return dt
    return min(valid)


def run_episode(
    config: ScenarioConfig,
    controller: FallbackBrakeController | Callable[[SensorObservation], float],
) -> EpisodeResult:
    validate_scenario_name(config.name)
    dt = scalar(config.dt_s, "dt_s", positive=True)
    mass = scalar(config.mass_kg, "mass_kg", positive=True)
    if config.max_ticks <= 0:
        raise ValueError("max_ticks must be positive")

    primary = DelayedSlewBrake(
        delay_ticks=config.primary_actuator.delay_ticks,
        slew_n_s=config.primary_actuator.slew_n_s,
        cap_n=config.primary_actuator.cap_n,
        dt_seconds=dt,
    )
    backup = (
        DelayedSlewBrake(
            delay_ticks=config.backup_actuator.delay_ticks,
            slew_n_s=config.backup_actuator.slew_n_s,
            cap_n=config.backup_actuator.cap_n,
            dt_seconds=dt,
        )
        if config.backup_actuator is not None
        else None
    )

    compute = (
        controller.compute_brake_command
        if isinstance(controller, FallbackBrakeController)
        else controller
    )

    p = float(config.initial_position_m)
    v = float(config.initial_velocity_m_s)
    obs_p_limit = float(config.obstacle_position_m)
    min_clearance = max(0.0, obs_p_limit - p)
    collided = p >= obs_p_limit
    physically_stopped = False

    brake_cmd_time: float | None = None
    brake_cmd_pos: float | None = None
    brake_engage_time: float | None = None
    stop_time: float | None = None
    impact_time: float | None = 0.0 if collided else None
    impact_velocity: float | None = v if collided else None
    max_brake_mag = 0.0
    records: list[StepRecord] = []

    if not collided:
        for tick in range(config.max_ticks):
            t_start = tick * dt
            p_start = p
            v_start = v

            obs = SensorObservation(
                tick=tick,
                timestamp_s=t_start,
                measured_position_m=p_start + config.position_noise_m,
                measured_velocity_m_s=v_start + config.velocity_noise_m_s,
                obstacle_position_m=obs_p_limit,
            )
            cmd_force = float(compute(obs))
            if not math.isfinite(cmd_force):
                raise ValueError("controller returned non-finite force")
            if brake_cmd_time is None and cmd_force < 0.0:
                brake_cmd_time = t_start
                brake_cmd_pos = p_start

            primary_powered = config.power_loss_tick is None or tick < config.power_loss_tick
            primary_force = primary.step((cmd_force, 0.0, 0.0), tick=tick, powered=primary_powered)[0]

            backup_engaged = False
            backup_force = 0.0
            if backup is not None:
                backup_req = cmd_force if (not primary_powered and config.backup_available) else 0.0
                backup_powered = (not primary_powered) and config.backup_available
                backup_force = backup.step((backup_req, 0.0, 0.0), tick=tick, powered=backup_powered)[0]
                backup_engaged = abs(backup_force) > 1e-12

            total_brake = primary_force + backup_force
            if brake_engage_time is None and total_brake < -1e-9:
                brake_engage_time = t_start
            max_brake_mag = max(max_brake_mag, abs(total_brake))

            step_impact_time: float | None = None
            step_impact_vel: float | None = None

            # Static braking holds only when already at rest and available braking
            # force is at least as large as the opposing disturbance.
            if abs(v_start) <= config.stop_velocity_eps_m_s and abs(config.disturbance_n) <= abs(total_brake):
                p_end = p_start
                v_end = 0.0
                t_end = t_start + dt
                seg_max_p = p_start
                step_stop_time = t_start
            else:
                acc = (total_brake + config.disturbance_n) / mass
                # Determine motion duration (truncating at zero-velocity if braking stops motion).
                if v_start > 0.0 and acc < 0.0 and v_start + acc * dt <= 0.0:
                    motion_dt = -v_start / acc
                    p_cand = p_start + v_start * motion_dt + 0.5 * acc * motion_dt * motion_dt
                    v_cand = 0.0
                    seg_max_p = max(p_start, p_cand)
                else:
                    motion_dt = dt
                    p_cand = p_start + v_start * dt + 0.5 * acc * dt * dt
                    v_cand = v_start + acc * dt
                    seg_max_p = _segment_max_position(p_start, v_start, acc, dt)

                if seg_max_p >= obs_p_limit:
                    tau_impact = _first_impact_dt(p_start, v_start, acc, motion_dt, obs_p_limit)
                    collided = True
                    step_impact_time = t_start + tau_impact
                    step_impact_vel = v_start + acc * tau_impact
                    impact_time = step_impact_time
                    impact_velocity = step_impact_vel
                    t_end = step_impact_time
                    p_end = obs_p_limit
                    v_end = step_impact_vel
                    seg_max_p = obs_p_limit
                    step_stop_time = None
                else:
                    p_end = p_cand
                    v_end = v_cand
                    t_end = t_start + motion_dt
                    step_stop_time = t_end if v_end == 0.0 else None

            seg_min_clearance = max(0.0, obs_p_limit - seg_max_p)
            min_clearance = min(min_clearance, seg_min_clearance)

            p, v = p_end, v_end
            # Recompute stopped state strictly from end-of-tick physical state.
            physically_stopped = (
                not collided
                and abs(v) <= config.stop_velocity_eps_m_s
                and abs(config.disturbance_n) <= abs(total_brake)
            )
            if physically_stopped and stop_time is None:
                stop_time = step_stop_time if step_stop_time is not None else t_end

            records.append(
                StepRecord(
                    tick=tick,
                    tick_start_time_s=t_start,
                    tick_end_time_s=t_end,
                    start_position_m=p_start,
                    start_velocity_m_s=v_start,
                    end_position_m=p_end,
                    end_velocity_m_s=v_end,
                    distance_to_obstacle_start_m=obs_p_limit - p_start,
                    distance_to_obstacle_end_m=obs_p_limit - p_end,
                    segment_min_clearance_m=seg_min_clearance,
                    observed_position_start_m=obs.measured_position_m,
                    observed_velocity_start_m_s=obs.measured_velocity_m_s,
                    commanded_brake_force_n=cmd_force,
                    primary_force_n=primary_force,
                    backup_force_n=backup_force,
                    actual_brake_force_n=total_brake,
                    primary_powered=primary_powered,
                    backup_engaged=backup_engaged,
                    disturbance_n=config.disturbance_n,
                    collided=collided,
                    impact_time_s=step_impact_time,
                    impact_velocity_m_s=step_impact_vel,
                    physically_stopped_at_end=physically_stopped,
                )
            )
            if collided or physically_stopped:
                break

    stopping_distance = (
        (p - brake_cmd_pos) if (physically_stopped and brake_cmd_pos is not None) else None
    )
    if collided:
        outcome = "COLLISION"
    elif physically_stopped:
        outcome = "SAFE_PHYSICAL_STOP"
    else:
        outcome = "HORIZON_EXCEEDED_NOT_STOPPED"

    return EpisodeResult(
        scenario=config.name,
        outcome=outcome,
        physically_stopped=physically_stopped,
        collided=collided,
        brake_cmd_time_s=brake_cmd_time,
        brake_engage_time_s=brake_engage_time,
        stop_time_s=stop_time,
        stopping_distance_m=stopping_distance,
        impact_time_s=impact_time,
        impact_velocity_m_s=impact_velocity,
        min_clearance_m=min_clearance,
        final_position_m=p,
        final_velocity_m_s=v,
        max_actual_brake_force_n=max_brake_mag,
        steps=tuple(records),
    )


def export_raw_evidence(result: EpisodeResult, output_dir: Path) -> tuple[Path, Path]:
    """Atomically write per-step CSV and summary JSON without overwriting."""
    scenario = validate_scenario_name(result.scenario)
    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path = _safe_child_path(output_dir, f"{scenario}_trace.csv")
    json_path = _safe_child_path(output_dir, f"{scenario}_summary.json")

    fieldnames = list(StepRecord.__dataclass_fields__.keys())
    with csv_path.open("x", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for step in result.steps:
            writer.writerow(asdict(step))

    summary = asdict(result)
    summary.pop("steps")
    summary["step_count"] = len(result.steps)
    with json_path.open("x", encoding="utf-8") as handle:
        json.dump(summary, handle, indent=2)
    return csv_path, json_path
