"""Tests for the 1D braking & fallback control test fixture."""
from __future__ import annotations

import hashlib
import json
import math
import pytest

from aegis.development.braking_fixture_1d import (
    ActuatorSpec,
    EpisodeResult,
    FallbackBrakeController,
    ScenarioConfig,
    SensorObservation,
    export_raw_evidence,
    run_episode,
)


def test_nominal_safe_physical_stop():
    cfg = ScenarioConfig(
        name="nominal",
        initial_velocity_m_s=5.0,
        obstacle_position_m=10.0,
        primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=5000.0, cap_n=50.0),
    )
    ctrl = FallbackBrakeController(max_brake_force_n=50.0, trigger_margin_m=1.0, assumed_decel_m_s2=3.0)
    res = run_episode(cfg, ctrl)

    assert res.outcome == "SAFE_PHYSICAL_STOP"
    assert res.physically_stopped is True
    assert res.collided is False
    assert res.impact_time_s is None
    assert res.impact_velocity_m_s is None
    assert res.min_clearance_m > 0.0
    assert res.brake_cmd_time_s is not None
    assert res.brake_engage_time_s == res.brake_cmd_time_s
    assert res.stopping_distance_m is not None and res.stopping_distance_m > 0.0
    # Verify explicit start/end tick state consistency.
    first = res.steps[0]
    assert first.tick_start_time_s == 0.0
    assert first.tick_end_time_s == pytest.approx(cfg.dt_s)
    assert first.start_position_m == 0.0
    assert first.end_position_m > first.start_position_m
    assert res.steps[-1].physically_stopped_at_end is True


def test_start_at_rest_with_disturbance_no_brake_far_obstacle_must_not_report_safe_stop():
    """Regression: starting at v=0 under disturbance with no brake must move, not claim SAFE_PHYSICAL_STOP."""
    cfg = ScenarioConfig(
        name="rest_disturbed_no_brake",
        dt_s=0.02,
        max_ticks=25,
        mass_kg=10.0,
        initial_position_m=0.0,
        initial_velocity_m_s=0.0,
        obstacle_position_m=100.0,
        primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=1000.0, cap_n=50.0),
        disturbance_n=10.0,
    )
    res = run_episode(cfg, lambda _obs: 0.0)

    assert res.outcome == "HORIZON_EXCEEDED_NOT_STOPPED"
    assert res.outcome != "SAFE_PHYSICAL_STOP"
    assert res.physically_stopped is False
    assert res.collided is False
    assert res.final_position_m > 0.0
    assert res.final_velocity_m_s == pytest.approx(0.5, abs=1e-9)
    assert len(res.steps) == 25
    assert all(s.physically_stopped_at_end is False for s in res.steps)


def test_collision_records_exact_contact_time_and_impact_velocity():
    """On collision, record analytical contact time and impact velocity at x == obstacle, not post-penetration."""
    # Constant velocity v=5 m/s, zero brake, zero disturbance, obstacle at x=1.03 m, dt=0.02 s
    # Exact contact occurs mid-tick at t = 1.03 / 5.0 = 0.206 s (inside tick 10: [0.20, 0.22]).
    cfg = ScenarioConfig(
        name="exact_contact_const_vel",
        dt_s=0.02,
        max_ticks=50,
        initial_position_m=0.0,
        initial_velocity_m_s=5.0,
        obstacle_position_m=1.03,
        disturbance_n=0.0,
    )
    res = run_episode(cfg, lambda _obs: 0.0)

    assert res.outcome == "COLLISION"
    assert res.collided is True
    assert res.physically_stopped is False
    assert res.impact_time_s == pytest.approx(0.206, abs=1e-9)
    assert res.impact_velocity_m_s == pytest.approx(5.0, abs=1e-9)
    assert res.final_position_m == pytest.approx(1.03, abs=1e-9)
    assert res.min_clearance_m == 0.0
    last = res.steps[-1]
    assert last.tick == 10
    assert last.tick_start_time_s == pytest.approx(0.20)
    assert last.tick_end_time_s == pytest.approx(0.206, abs=1e-9)
    assert last.end_position_m == pytest.approx(1.03, abs=1e-9)
    assert last.impact_time_s == pytest.approx(0.206, abs=1e-9)
    assert last.impact_velocity_m_s == pytest.approx(5.0, abs=1e-9)

    # Accelerating case: x0=0, v0=0, a=2 m/s^2 (F=20N, m=10kg), obstacle at x=1.0 m -> t=1.0 s, v=2.0 m/s
    cfg_acc = ScenarioConfig(
        name="exact_contact_accel",
        dt_s=0.03,
        max_ticks=100,
        mass_kg=10.0,
        initial_position_m=0.0,
        initial_velocity_m_s=0.0,
        obstacle_position_m=1.0,
        disturbance_n=20.0,
    )
    res_acc = run_episode(cfg_acc, lambda _obs: 0.0)
    assert res_acc.outcome == "COLLISION"
    assert res_acc.impact_time_s == pytest.approx(1.0, abs=1e-9)
    assert res_acc.impact_velocity_m_s == pytest.approx(2.0, abs=1e-9)
    assert res_acc.final_position_m == pytest.approx(1.0, abs=1e-9)


def test_delayed_braking_increases_stopping_distance_and_can_collide():
    ctrl_fast = FallbackBrakeController(max_brake_force_n=50.0, trigger_margin_m=1.0, assumed_decel_m_s2=4.0)
    res_zero = run_episode(
        ScenarioConfig(
            name="delay_0",
            initial_velocity_m_s=6.0,
            obstacle_position_m=10.0,
            primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=5000.0, cap_n=50.0),
        ),
        ctrl_fast,
    )

    ctrl_delayed = FallbackBrakeController(max_brake_force_n=50.0, trigger_margin_m=1.0, assumed_decel_m_s2=4.0)
    res_small_delay = run_episode(
        ScenarioConfig(
            name="delay_5",
            initial_velocity_m_s=6.0,
            obstacle_position_m=10.0,
            primary_actuator=ActuatorSpec(delay_ticks=5, slew_n_s=5000.0, cap_n=50.0),
        ),
        ctrl_delayed,
    )
    assert res_small_delay.brake_engage_time_s > res_small_delay.brake_cmd_time_s
    assert res_small_delay.stopping_distance_m > res_zero.stopping_distance_m

    ctrl_extreme = FallbackBrakeController(max_brake_force_n=50.0, trigger_margin_m=0.5, assumed_decel_m_s2=4.5)
    res_collide = run_episode(
        ScenarioConfig(
            name="delay_extreme",
            initial_velocity_m_s=6.0,
            obstacle_position_m=6.0,
            primary_actuator=ActuatorSpec(delay_ticks=30, slew_n_s=5000.0, cap_n=50.0),
        ),
        ctrl_extreme,
    )
    assert res_collide.outcome == "COLLISION"
    assert res_collide.collided is True
    assert res_collide.physically_stopped is False
    assert res_collide.impact_time_s is not None
    assert res_collide.impact_velocity_m_s is not None and res_collide.impact_velocity_m_s > 0.0


def test_ramped_braking_gradual_force_buildup():
    ctrl_step = FallbackBrakeController(max_brake_force_n=50.0, trigger_margin_m=2.0, assumed_decel_m_s2=2.5)
    res_step = run_episode(
        ScenarioConfig(
            name="instant_slew",
            initial_velocity_m_s=5.0,
            obstacle_position_m=12.0,
            primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=5000.0, cap_n=50.0),
        ),
        ctrl_step,
    )

    ctrl_ramp = FallbackBrakeController(max_brake_force_n=50.0, trigger_margin_m=2.0, assumed_decel_m_s2=2.5)
    res_ramp = run_episode(
        ScenarioConfig(
            name="slow_ramp",
            initial_velocity_m_s=5.0,
            obstacle_position_m=12.0,
            primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=40.0, cap_n=50.0),
        ),
        ctrl_ramp,
    )
    assert res_ramp.outcome == "SAFE_PHYSICAL_STOP"
    assert res_ramp.stopping_distance_m > res_step.stopping_distance_m
    brake_forces = [abs(s.actual_brake_force_n) for s in res_ramp.steps if s.commanded_brake_force_n < 0.0]
    assert brake_forces[0] < 50.0
    assert brake_forces[1] > brake_forces[0]


def test_power_loss_with_backup_vs_unavailable_backup():
    base_kwargs = dict(
        initial_velocity_m_s=5.0,
        obstacle_position_m=10.0,
        primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=2000.0, cap_n=50.0),
        backup_actuator=ActuatorSpec(delay_ticks=2, slew_n_s=1000.0, cap_n=35.0),
        power_loss_tick=5,
    )

    res_with_backup = run_episode(
        ScenarioConfig(name="power_loss_backup_ok", backup_available=True, **base_kwargs),
        FallbackBrakeController(max_brake_force_n=50.0, trigger_margin_m=2.0, assumed_decel_m_s2=2.0),
    )
    assert res_with_backup.outcome == "SAFE_PHYSICAL_STOP"
    assert any(s.backup_engaged for s in res_with_backup.steps)

    res_no_backup = run_episode(
        ScenarioConfig(name="power_loss_no_backup", backup_available=False, **base_kwargs),
        FallbackBrakeController(max_brake_force_n=50.0, trigger_margin_m=2.0, assumed_decel_m_s2=2.0),
    )
    assert res_no_backup.outcome == "COLLISION"
    assert res_no_backup.physically_stopped is False


def test_disturbance_and_actuator_saturation_can_prevent_stop():
    cfg = ScenarioConfig(
        name="insufficient_brake_under_disturbance",
        initial_velocity_m_s=4.0,
        obstacle_position_m=10.0,
        primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=2000.0, cap_n=25.0),
        disturbance_n=30.0,
    )
    ctrl = FallbackBrakeController(max_brake_force_n=80.0, trigger_margin_m=5.0, assumed_decel_m_s2=2.0)
    res = run_episode(cfg, ctrl)

    assert res.max_actual_brake_force_n <= 25.0 + 1e-9
    assert res.outcome == "COLLISION"
    assert res.physically_stopped is False


def test_controller_receives_only_observation_no_hidden_state():
    seen_types = []

    def inspecting_controller(obs):
        seen_types.append(type(obs))
        assert not hasattr(obs, "true_position_m")
        assert not hasattr(obs, "actual_brake_force_n")
        assert not hasattr(obs, "primary_powered")
        assert not hasattr(obs, "disturbance_n")
        return -50.0

    res = run_episode(ScenarioConfig(name="contract_check", max_ticks=5), inspecting_controller)
    assert seen_types and all(t is SensorObservation for t in seen_types)
    assert res.outcome == "HORIZON_EXCEEDED_NOT_STOPPED"
    assert res.physically_stopped is False


@pytest.mark.parametrize("bad_name", ["", "../escape", "sub/dir", "sub\\dir", "bad name", "a.b"])
def test_invalid_scenario_name_rejected_for_path_traversal_safety(bad_name, tmp_path):
    with pytest.raises(ValueError):
        ScenarioConfig(name=bad_name)

    fake_result = EpisodeResult(
        scenario=bad_name,
        outcome="COLLISION",
        physically_stopped=False,
        collided=True,
        brake_cmd_time_s=None,
        brake_engage_time_s=None,
        stop_time_s=None,
        stopping_distance_m=None,
        impact_time_s=0.0,
        impact_velocity_m_s=1.0,
        min_clearance_m=0.0,
        final_position_m=1.0,
        final_velocity_m_s=1.0,
        max_actual_brake_force_n=0.0,
        steps=(),
    )
    with pytest.raises(ValueError):
        export_raw_evidence(fake_result, tmp_path)


def test_export_raw_evidence_writes_csv_and_json_exclusively(tmp_path):
    res = run_episode(
        ScenarioConfig(name="evidence_export"),
        FallbackBrakeController(max_brake_force_n=50.0, trigger_margin_m=2.0, assumed_decel_m_s2=2.5),
    )
    csv_path, json_path = export_raw_evidence(res, tmp_path)
    assert csv_path.exists() and json_path.exists()
    summary = json.loads(json_path.read_text(encoding="utf-8"))
    assert summary["outcome"] == "SAFE_PHYSICAL_STOP"
    assert summary["step_count"] == len(res.steps)
    with pytest.raises(FileExistsError):
        export_raw_evidence(res, tmp_path)


def test_campaign_runner_writes_manifest_with_valid_sha256_and_blocks_overwrite(tmp_path):
    from scripts.research.run_braking_study_1d import run_campaign

    rows = run_campaign(tmp_path)
    assert len(rows) == 14
    outcomes = {r["outcome"] for r in rows}
    assert "SAFE_PHYSICAL_STOP" in outcomes
    assert "COLLISION" in outcomes

    manifest_path = tmp_path / "campaign_manifest.json"
    assert manifest_path.exists()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["simulation_only"] is True
    assert manifest["hardware_validation"] is False
    assert manifest["status"] == "COMPLETED"
    assert len(manifest["source_commit"]) >= 7
    assert len(manifest["scenarios"]) == 14
    assert len(manifest["evidence_files"]) == 14 * 2 + 2

    for entry in manifest["evidence_files"]:
        file_path = tmp_path / entry["filename"]
        assert file_path.is_file()
        assert file_path.stat().st_size == entry["size_bytes"]
        actual_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
        assert actual_hash == entry["sha256"]

    with pytest.raises(FileExistsError):
        run_campaign(tmp_path)
