"""
Automated Pytest Suite for Tri-Sensor Self-Verification Research (Run #2).

Verifies:
  1. Nominal operation uses all 3 sensors with 0 false quarantines.
  2. Single-sensor Heavy Drift, Sudden Bias, Retimestamped Freeze, and Blackout
     are isolated & excluded for EVERY sensor (S1_VIO, S2_LIDAR, S3_UWB).
  3. Faulty sensor values NEVER leak into display_pos or control_pos once quarantined.
  4. Dual simultaneous sensor failure triggers FAIL-CLOSED abstention (display_pos is None).
  5. Run #2 Winsorized Page CUSUM eliminates CUSUM Spike-Poisoning on both large (2.4 m)
     and medium (0.75 m) outlier spikes without losing gradual-drift detection.
  6. Run #2 Physical Step-Velocity Guard rejects implausible jumps on onset without
     blocking clean recovery ticks right after transient spikes.
  7. CEO PR #13 Review Invariant: Universal Recovery Probation Gate prevents any
     previously quarantined sensor from re-entering display_pos/control_pos early
     across ALL fusion branches (all-3-agree, single-fault, borderline, two-valid).
  8. CEO PR #13 Review Invariant: No-overwrite guard raises FileExistsError on existing run dir,
     and zero-estimate RMSE reports None ("Unavailable") instead of 0.0.
"""

from __future__ import annotations

from pathlib import Path
import numpy as np
import pytest

from research.tri_sensor_verification.sensor_suite import (
    DEFAULT_TRI_SENSORS,
    FaultInjectionSpec,
    FaultType,
    SensorReading,
    TriSensorSimulator,
)
from research.tri_sensor_verification.tri_sensor_verifier import TriSensorVerifier, VerifierConfig


SENSOR_IDS = tuple(s.sensor_id for s in DEFAULT_TRI_SENSORS)


def _make_readings(
    step: int,
    positions: dict[str, list[float]],
    sigmas: dict[str, float] | None = None,
) -> dict[str, SensorReading]:
    default_sigmas = {"S1_VIO": 0.030, "S2_LIDAR": 0.035, "S3_UWB": 0.045}
    sig = sigmas or default_sigmas
    return {
        sid: SensorReading(
            sensor_id=sid,
            step=step,
            timestamp_s=round(step * 0.20, 4),
            position=np.asarray(positions[sid], dtype=np.float64),
            nominal_sigma=sig[sid],
            metadata_fresh=True,
        )
        for sid in SENSOR_IDS
    }


def _run_trajectory_test(faults, steps=35, seed=101, config=None):
    sim = TriSensorSimulator(DEFAULT_TRI_SENSORS, faults=faults, seed=seed)
    verifier = TriSensorVerifier(SENSOR_IDS, config or VerifierConfig())
    outputs = []
    pos = np.array([-3.0, -3.0, 1.0], dtype=np.float64)
    for k in range(steps):
        pos = pos + np.array([0.16, 0.10, 0.0])
        readings = sim.sample(k, pos)
        out = verifier.verify_and_fuse(readings)
        outputs.append((pos.copy(), readings, out))
    return outputs


def test_nominal_uses_all_three_sensors_without_false_quarantine():
    trace = _run_trajectory_test(faults=[], steps=35, seed=7)
    errors = []
    quarantines = 0
    for pos, _, out in trace:
        assert out.trusted is True
        assert out.display_pos is not None
        assert len(out.used_sensors) == 3
        errors.append(float(np.linalg.norm(out.display_pos - pos)))
        if out.quarantined_sensors:
            quarantines += 1
    assert np.sqrt(np.mean(np.square(errors))) < 0.06
    assert quarantines == 0


@pytest.mark.parametrize("target_sid", SENSOR_IDS)
@pytest.mark.parametrize("fault_type", [
    FaultType.HEAVY_DRIFT,
    FaultType.SUDDEN_BIAS,
    FaultType.RETIMESTAMPED_FREEZE,
    FaultType.SENSOR_BLACKOUT,
])
def test_every_sensor_fault_is_isolated_and_excluded_from_display(target_sid, fault_type):
    spec = FaultInjectionSpec(
        sensor_id=target_sid,
        fault_type=fault_type,
        start_step=10,
        drift_rate_per_step=(0.09, -0.06, 0.01),
        drift_accel_per_step2=(0.005, 0.0, 0.0),
        bias_vector=(1.2, -0.9, 0.1),
    )
    trace = _run_trajectory_test(faults=[spec], steps=35, seed=42)

    late_trace = trace[16:]
    for pos, _, out in late_trace:
        assert out.trusted is True
        assert target_sid in out.quarantined_sensors
        assert target_sid not in out.used_sensors
        assert out.display_pos is not None
        assert float(np.linalg.norm(out.display_pos - pos)) < 0.18


def test_dual_sensor_failure_triggers_fail_closed_abstention():
    faults = [
        FaultInjectionSpec(
            sensor_id="S1_VIO",
            fault_type=FaultType.HEAVY_DRIFT,
            start_step=10,
            drift_rate_per_step=(0.12, -0.08, 0.0),
        ),
        FaultInjectionSpec(
            sensor_id="S2_LIDAR",
            fault_type=FaultType.RETIMESTAMPED_FREEZE,
            start_step=10,
        ),
    ]
    trace = _run_trajectory_test(faults=faults, steps=30, seed=99)
    abstain_count = sum(
        1
        for _, _, out in trace[14:]
        if (not out.trusted and out.display_pos is None and out.action == "ABSTAIN_SAFE_STOP")
    )
    assert abstain_count == len(trace[14:])


# ---------------------------------------------------------------------------
# Run #2 Specific Tests: Winsorized Page CUSUM & Physical Step-Velocity Guard
# ---------------------------------------------------------------------------

def test_winsorized_cusum_prevents_spike_poisoning_on_medium_outliers():
    """
    A 0.75 m outlier spike passes Layer 1B Velocity Guard (<= 1.35 m) and enters Layer 3.
    Winsorized Page CUSUM must isolate the spike instantaneously WITHOUT poisoning CUSUM
    into persistent CUSUM_DRIFT false alarms on subsequent clean ticks.
    """
    cfg = VerifierConfig(enable_velocity_guard=False, enable_winsorized_cusum=True, cusum_winsorize_cap=3.2)
    verifier = TriSensorVerifier(SENSOR_IDS, cfg)

    # Warm-up clean ticks
    for k in range(5):
        p = [0.2 * k, 0.0, 1.0]
        out = verifier.verify_and_fuse(_make_readings(k, {"S1_VIO": p, "S2_LIDAR": p, "S3_UWB": p}))
        assert out.mode == "HEALTHY_3"

    # Step 5: single 0.75 m spike on S1_VIO (z ~ 9.4 >> 3.2)
    p5 = [1.0, 0.0, 1.0]
    out_spike = verifier.verify_and_fuse(
        _make_readings(5, {"S1_VIO": [1.75, 0.0, 1.0], "S2_LIDAR": p5, "S3_UWB": p5})
    )
    assert out_spike.trusted is True
    assert "S1_VIO" in out_spike.quarantined_sensors
    assert "S1_VIO" not in out_spike.used_sensors
    # CUSUM must NOT exceed alarm threshold h=4.0 from a single spike!
    assert out_spike.pairwise_cusum["S1_VIO_vs_S2_LIDAR"] <= cfg.cusum_alarm_h
    assert out_spike.pairwise_cusum["S1_VIO_vs_S3_UWB"] <= cfg.cusum_alarm_h

    # Steps 6..9: 4 clean recovery steps -> probation (1/4, 2/4, 3/4) then recovered on step 9!
    for idx, k in enumerate(range(6, 10), start=1):
        pk = [0.2 * k, 0.0, 1.0]
        out_k = verifier.verify_and_fuse(_make_readings(k, {"S1_VIO": pk, "S2_LIDAR": pk, "S3_UWB": pk}))
        assert out_k.trusted is True
        if idx < cfg.recovery_confirm_steps:
            assert out_k.quarantined_sensors["S1_VIO"].startswith("RECOVERY_PROBATION")
            assert "S1_VIO" not in out_k.used_sensors
        else:
            assert "S1_VIO" in out_k.used_sensors
            assert out_k.mode == "HEALTHY_3"


def test_unwinsorized_legacy_cusum_demonstrates_spike_poisoning_contrast():
    """Verify the Run #1 bug reproduces when Winsorization & Velocity Guard are disabled."""
    cfg_v1 = VerifierConfig(enable_velocity_guard=False, enable_winsorized_cusum=False)
    verifier = TriSensorVerifier(SENSOR_IDS, cfg_v1)
    p0 = [0.0, 0.0, 1.0]
    verifier.verify_and_fuse(_make_readings(0, {"S1_VIO": p0, "S2_LIDAR": p0, "S3_UWB": p0}))

    # Single 2.4 m spike poisons Run #1 CUSUM above alarm threshold h=4.0
    out_spike = verifier.verify_and_fuse(
        _make_readings(1, {"S1_VIO": [2.4, 0.0, 1.0], "S2_LIDAR": p0, "S3_UWB": p0})
    )
    assert out_spike.pairwise_cusum["S1_VIO_vs_S2_LIDAR"] > cfg_v1.cusum_alarm_h


def test_velocity_guard_rejects_teleport_and_allows_clean_next_tick_probation():
    """
    Layer 1B Velocity Guard must reject a 2.4 m teleport jump immediately on onset,
    emit VELOCITY_GUARD_REJECT, and NOT poison vel_ref_positions so the clean return
    tick enters RECOVERY_PROBATION cleanly rather than triggering a second velocity fault.
    """
    verifier = TriSensorVerifier(SENSOR_IDS, VerifierConfig())
    for k in range(4):
        p = [0.2 * k, 0.0, 1.0]
        verifier.verify_and_fuse(_make_readings(k, {"S1_VIO": p, "S2_LIDAR": p, "S3_UWB": p}))

    # Step 4: S1_VIO teleports +2.4 m
    p4 = [0.8, 0.0, 1.0]
    out_jump = verifier.verify_and_fuse(
        _make_readings(4, {"S1_VIO": [3.2, 0.0, 1.0], "S2_LIDAR": p4, "S3_UWB": p4})
    )
    assert out_jump.trusted is True
    assert out_jump.quarantined_sensors["S1_VIO"] == "STEP_VELOCITY_EXCEEDED"
    assert "S1_VIO" not in out_jump.used_sensors
    assert any(ev["event"] == "VELOCITY_GUARD_REJECT" for ev in out_jump.audit_events)

    # Step 5: S1_VIO returns to true pose [1.0, 0.0, 1.0] -> must pass Velocity Guard into probation
    p5 = [1.0, 0.0, 1.0]
    out_clean = verifier.verify_and_fuse(
        _make_readings(5, {"S1_VIO": p5, "S2_LIDAR": p5, "S3_UWB": p5})
    )
    assert out_clean.trusted is True
    assert out_clean.quarantined_sensors["S1_VIO"] == "RECOVERY_PROBATION(1/4)"
    assert "S1_VIO" not in out_clean.used_sensors


def test_winsorized_cusum_preserves_gradual_drift_detection():
    """Winsorizing z at 3.2 must NOT degrade slow gradual drift isolation."""
    spec = FaultInjectionSpec(
        sensor_id="S1_VIO",
        fault_type=FaultType.GRADUAL_DRIFT,
        start_step=10,
        drift_rate_per_step=(0.030, -0.020, 0.005),
    )
    trace = _run_trajectory_test(faults=[spec], steps=35, seed=42)
    # Must isolate within 8 steps of onset and remain excluded
    for pos, _, out in trace[18:]:
        assert out.trusted is True
        assert "S1_VIO" in out.quarantined_sensors
        assert "S1_VIO" not in out.used_sensors
        assert float(np.linalg.norm(out.display_pos - pos)) < 0.15


def test_outlier_bursts_zero_non_probation_false_alarms():
    """Across all 3 sensors under 30% 2.4 m OUTLIER_BURSTS, Run #2 achieves 0% non-probation FAR."""
    for target_sid in SENSOR_IDS:
        spec = FaultInjectionSpec(
            sensor_id=target_sid,
            fault_type=FaultType.OUTLIER_BURSTS,
            start_step=10,
            outlier_prob=0.30,
            outlier_magnitude=2.40,
        )
        trace = _run_trajectory_test(faults=[spec], steps=45, seed=2026)
        non_probation_far = 0
        for _, readings, out in trace:
            if not readings[target_sid].gt_fault_active:
                if out.quarantined_sensors and not all(
                    v.startswith("RECOVERY_PROBATION") for v in out.quarantined_sensors.values()
                ):
                    non_probation_far += 1
        assert non_probation_far == 0, f"Unexpected non-probation false alarms on {target_sid}: {non_probation_far}"


# ---------------------------------------------------------------------------
# CEO PR #13 Review Tests: Universal Recovery Probation Gate Across ALL Branches
# ---------------------------------------------------------------------------

def test_universal_probation_blocks_early_readmission_in_two_valid_branch():
    """
    If S1_VIO is under quarantine/probation and S3_UWB suffers a blackout (leaving only
    2 valid sensors: S1_VIO and S2_LIDAR), Layer 4B MUST NOT readmit S1_VIO early —
    it must fail closed (ABSTAIN_SAFE_STOP) because verified quorum < 2!
    """
    verifier = TriSensorVerifier(SENSOR_IDS, VerifierConfig())
    for k in range(3):
        p = [0.1 * k, 0.0, 1.0]
        verifier.verify_and_fuse(_make_readings(k, {"S1_VIO": p, "S2_LIDAR": p, "S3_UWB": p}))

    # Step 3: S1_VIO spikes -> quarantined
    p3 = [0.3, 0.0, 1.0]
    out3 = verifier.verify_and_fuse(_make_readings(3, {"S1_VIO": [2.8, 0.0, 1.0], "S2_LIDAR": p3, "S3_UWB": p3}))
    assert "S1_VIO" in out3.quarantined_sensors

    # Step 4: S1_VIO returns clean (probation 1/4), BUT S3_UWB drops out (NaN)!
    p4 = [0.4, 0.0, 1.0]
    out4 = verifier.verify_and_fuse(
        _make_readings(4, {"S1_VIO": p4, "S2_LIDAR": p4, "S3_UWB": [np.nan, np.nan, np.nan]})
    )
    assert out4.trusted is False
    assert out4.action == "ABSTAIN_SAFE_STOP"
    assert out4.display_pos is None
    assert out4.control_pos is None
    assert "S1_VIO" not in out4.used_sensors


def test_universal_probation_blocks_early_readmission_in_single_fault_branch():
    """
    If S1_VIO is quarantined and on the next tick S3_UWB spikes (single-fault isolation
    branch picks [S1_VIO, S2_LIDAR] as candidates), Layer 4B MUST block S1_VIO from
    re-entering early and fail closed!
    """
    verifier = TriSensorVerifier(SENSOR_IDS, VerifierConfig(enable_velocity_guard=False))
    for k in range(3):
        p = [0.1 * k, 0.0, 1.0]
        verifier.verify_and_fuse(_make_readings(k, {"S1_VIO": p, "S2_LIDAR": p, "S3_UWB": p}))

    # Step 3: S1_VIO spikes (0.75 m) -> quarantined
    p3 = [0.3, 0.0, 1.0]
    verifier.verify_and_fuse(_make_readings(3, {"S1_VIO": [1.05, 0.0, 1.0], "S2_LIDAR": p3, "S3_UWB": p3}))

    # Step 4: S1_VIO agrees with S2_LIDAR, while S3_UWB spikes -> Layer 4A nominates [S1_VIO, S2_LIDAR]
    # Layer 4B must keep S1_VIO in probation (1/4) -> only 1 verified sensor -> FAIL CLOSED!
    p4 = [0.4, 0.0, 1.0]
    out4 = verifier.verify_and_fuse(_make_readings(4, {"S1_VIO": p4, "S2_LIDAR": p4, "S3_UWB": [1.2, 0.0, 1.0]}))
    assert out4.trusted is False
    assert out4.action == "ABSTAIN_SAFE_STOP"
    assert out4.display_pos is None
    assert "S1_VIO" not in out4.used_sensors


def test_universal_probation_blocks_latched_freeze_permanently():
    """A latched RETIMESTAMPED_FREEZE sensor must stay excluded even if it later matches peers."""
    verifier = TriSensorVerifier(SENSOR_IDS, VerifierConfig(latch_freeze_fault=True))
    p = [0.0, 0.0, 1.0]
    verifier.verify_and_fuse(_make_readings(0, {"S1_VIO": p, "S2_LIDAR": p, "S3_UWB": p}))
    # Steps 1 & 2: S2 & S3 move while S1 stays frozen at [0, 0, 1]
    verifier.verify_and_fuse(_make_readings(1, {"S1_VIO": p, "S2_LIDAR": [0.2, 0.0, 1.0], "S3_UWB": [0.2, 0.0, 1.0]}))
    out2 = verifier.verify_and_fuse(_make_readings(2, {"S1_VIO": p, "S2_LIDAR": [0.4, 0.0, 1.0], "S3_UWB": [0.4, 0.0, 1.0]}))
    assert out2.quarantined_sensors["S1_VIO"] == "RETIMESTAMPED_FREEZE"

    # Steps 3..8: Robot returns to [0, 0, 1] so frozen S1 appears to agree with peers again!
    for k in range(3, 9):
        out_k = verifier.verify_and_fuse(_make_readings(k, {"S1_VIO": p, "S2_LIDAR": p, "S3_UWB": p}))
        assert "S1_VIO" not in out_k.used_sensors
        assert out_k.quarantined_sensors["S1_VIO"] == "RETIMESTAMPED_FREEZE"


def test_universal_probation_blocks_early_readmission_in_borderline_branch():
    """
    If S1_VIO is under probation and on a borderline single-pair disagreement tick
    (only S2 vs S3 slightly exceeds threshold, nominating [S1_VIO, S2_LIDAR]),
    Layer 4B must still enforce recovery probation on S1_VIO.
    """
    verifier = TriSensorVerifier(SENSOR_IDS, VerifierConfig(enable_velocity_guard=False))
    p = [0.0, 0.0, 1.0]
    verifier.verify_and_fuse(_make_readings(0, {"S1_VIO": p, "S2_LIDAR": p, "S3_UWB": p}))
    # Step 1: S1_VIO spikes -> quarantined
    verifier.verify_and_fuse(_make_readings(1, {"S1_VIO": [0.8, 0.0, 1.0], "S2_LIDAR": p, "S3_UWB": p}))
    # Step 2: Borderline geometry where S2=[0,0,1], S1=[0.18,0,1], S3=[0.36,0,1]
    # z(S2,S3) = 0.36 / sqrt(3*(0.035^2+0.045^2)) = 3.65 > 3.2 (bad)
    # z(S1,S2) = 0.18 / sqrt(3*(0.030^2+0.035^2)) = 2.25 <= 3.2 (ok)
    # z(S1,S3) = 0.18 / sqrt(3*(0.030^2+0.045^2)) = 1.92 <= 3.2 (ok)
    # Only 1 bad pair -> borderline branch picks [S1_VIO, S3_UWB], but S1_VIO is under quarantine!
    out2 = verifier.verify_and_fuse(
        _make_readings(2, {"S1_VIO": [0.18, 0.0, 1.0], "S2_LIDAR": [0.0, 0.0, 1.0], "S3_UWB": [0.36, 0.0, 1.0]})
    )
    assert out2.trusted is False
    assert out2.action == "ABSTAIN_SAFE_STOP"
    assert "S1_VIO" not in out2.used_sensors


def test_no_overwrite_guard_protects_existing_run_directory(tmp_path: Path):
    """Verify runner refuses to overwrite an existing non-empty run directory."""
    from research.tri_sensor_verification.maze_experiment_runner import run_full_experiment

    existing = tmp_path / "existing_run"
    existing.mkdir()
    (existing / "sentinel.txt").write_text("do-not-overwrite", encoding="utf-8")

    with pytest.raises(FileExistsError):
        run_full_experiment(run_name="existing_run", logs_root=tmp_path, num_steps=5, num_seeds=1)


def test_zero_estimate_episode_reports_unavailable_rmse():
    """Verify episodes with 0 valid estimates report None (Unavailable) instead of 0.0 RMSE."""
    from research.tri_sensor_verification.maze_experiment_runner import ExperimentScenario, run_single_arm_episode

    all_blackout = ExperimentScenario(
        scenario_id="99_ALL_BLACKOUT_TEST",
        fault_category="ALL_BLACKOUT",
        target_sensor="ALL",
        description="All 3 sensors blacked out from step 0.",
        faults=(
            FaultInjectionSpec(sensor_id="S1_VIO", fault_type=FaultType.SENSOR_BLACKOUT, start_step=0),
            FaultInjectionSpec(sensor_id="S2_LIDAR", fault_type=FaultType.SENSOR_BLACKOUT, start_step=0),
            FaultInjectionSpec(sensor_id="S3_UWB", fault_type=FaultType.SENSOR_BLACKOUT, start_step=0),
        ),
        fault_start_step=0,
    )
    summary, _, _ = run_single_arm_episode(all_blackout, "TRI_SENSOR_VERIFIER", num_steps=5, base_seed=42)
    assert summary["estimate_count"] == 0
    assert summary["abstain_steps"] == 5
    assert summary["position_rmse_m"] is None
    assert summary["max_display_error_m"] is None


if __name__ == "__main__":
    raise SystemExit(pytest.main(["-v", __file__]))
