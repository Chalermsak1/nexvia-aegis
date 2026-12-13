"""
Self-Verifying Tri-Sensor Cross-Check, Fault Isolation & Quarantine Engine (Run #2).

Core research goal (CEO assignment):
  - 3 sensors observe the same physical environment simultaneously.
  - Sensors cross-check one another automatically without ground truth.
  - Detect gradual drift, heavy drift, sudden bias, outlier spikes,
    retimestamped freeze (fresh metadata + stale physical value), and blackout.
  - Quarantine faulty sensor(s) and STRICTLY EXCLUDE faulty readings from both:
      (a) display_pos  (operator / UI display output)
      (b) control_pos  (navigation / mapping operational output)
    while logging rejected values separately for auditability.
  - Fail-Closed (ABSTAIN_SAFE_STOP) when >= 2 sensors disagree or fail so no
    unverified majority exists.

Run #2 Upgrades (tri_sensor_maze_v2):
  1. Layer 1B — Physical Step-Velocity Guard (inspired by bounded_braking.py):
     Rejects physically impossible single-step position jumps using a trusted
     kinematic reference (step displacement > v_max * dt * elapsed_steps + margin)
     without corrupting the reference position on transient spikes.
  2. Layer 3 — Winsorized Deterministic Page CUSUM:
     Decouples instantaneous spike gating (raw z > spike_z_threshold) from the
     cumulative drift accumulator (z_cusum = min(z, cusum_winsorize_cap)),
     eliminating Run #1's CUSUM Spike-Poisoning on OUTLIER_BURSTS while
     preserving full sensitivity to gradual and heavy drift.
  3. Layer 4B — Universal Recovery Probation Gate (CEO PR #13 Review Fix):
     Enforces recovery probation uniformly across ALL fusion branches
     (all-3-agree, single-fault isolation, borderline single-pair, two-valid)
     so a quarantined sensor can never re-enter display_pos/control_pos early.

Scientific Integrity Note (aligned with NEXVIA CORE cusum_monitor.py):
  The pairwise drift accumulator below uses deterministic Page's CUSUM
  S_k = max(0, S_{k-1} + (z_cusum_k - k_allow)). Because it reflects at zero,
  it is NOT a nonnegative supermartingale and must NEVER be described as
  Ville-anytime-valid. All results remain strictly simulation-only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
import math
import numpy as np

from research.tri_sensor_verification.sensor_suite import SensorReading


@dataclass(frozen=True)
class VerifierConfig:
    """Tunable parameters for TriSensorVerifier (Run #2)."""
    # Layer 1A: Arena physical bounds for fail-closed sanity check
    bounds_min: Tuple[float, float, float] = (-5.5, -5.5, -0.5)
    bounds_max: Tuple[float, float, float] = (5.5, 5.5, 3.5)

    # Layer 1B: Physical Step-Velocity Guard (inspired by bounded_braking.py)
    enable_velocity_guard: bool = True
    max_step_speed_m_per_s: float = 4.25     # Physical robot speed bound (4.25 m/s * 0.20s = 0.85 m/step)
    step_dt_s: float = 0.20                  # Nominal tick period [s]
    velocity_noise_margin_m: float = 0.50    # Conservative 3D sensor noise slack (~5 sigma + avoidance)

    # Layer 2: Retimestamped-Freeze detector (LIVE01 #1 vulnerability mitigation)
    freeze_eps_m: float = 1e-4               # Max step delta considered "physically frozen"
    peer_motion_eps_m: float = 0.08          # Minimum peer displacement confirming robot moved
    freeze_consecutive_steps: int = 2        # Steps frozen while peers move before quarantine

    # Layer 3: Pairwise Normalized Disagreement + Winsorized Deterministic Page CUSUM
    # Under nominal Gaussian noise in 3D, E[||e_i - e_j|| / sqrt(3*(s_i^2+s_j^2))] ~ 0.92
    spike_z_threshold: float = 3.2
    enable_winsorized_cusum: bool = True
    cusum_winsorize_cap: float = 3.2         # Caps z fed into Page CUSUM to prevent spike-poisoning
    cusum_allowance_k: float = 1.65          # Slack above nominal expected z (~0.92)
    cusum_alarm_h: float = 4.0               # Cumulative alarm threshold for slow/heavy drift
    cusum_max_cap: float = 40.0              # Cap to prevent unbounded growth

    # Layer 4B: Universal Hysteresis Recovery Probation Gate
    enable_recovery: bool = True
    recovery_z_threshold: float = 2.0
    recovery_confirm_steps: int = 4          # Consecutive clean steps required to re-admit
    latch_freeze_fault: bool = True          # Keep frozen sensors quarantined once confirmed


@dataclass
class VerificationOutput:
    """Output emitted at every tick — strictly separates trusted vs. quarantined data."""
    step: int
    trusted: bool
    mode: str                                     # HEALTHY_3, DEGRADED_2_ISOLATED, FAIL_CLOSED_ABSTAIN
    action: str                                   # CONTINUE or ABSTAIN_SAFE_STOP
    display_pos: Optional[np.ndarray]             # Shown to user/UI (NEVER includes faulty sensor!)
    control_pos: Optional[np.ndarray]             # Used by controller/map (NEVER includes faulty sensor!)
    used_sensors: List[str] = field(default_factory=list)
    quarantined_sensors: Dict[str, str] = field(default_factory=dict)
    excluded_raw_values: Dict[str, List[Optional[float]]] = field(default_factory=dict)
    pairwise_z: Dict[str, float] = field(default_factory=dict)
    pairwise_cusum: Dict[str, float] = field(default_factory=dict)
    audit_events: List[Dict[str, object]] = field(default_factory=list)


class TriSensorVerifier:
    """
    Self-verifying 3-sensor cross-checker with:
      - Layer 1A: Physical validity & arena bounds guard
      - Layer 1B: Physical step-velocity plausibility guard
      - Layer 2:  Retimestamped-freeze detector
      - Layer 3:  Pairwise normalized disagreement + Winsorized deterministic Page CUSUM
      - Layer 4A: Triangular majority fault isolation
      - Layer 4B: Universal recovery probation gate + inverse-variance fusion + fail-closed abstention
    """

    def __init__(self, sensor_ids: Tuple[str, str, str], config: Optional[VerifierConfig] = None) -> None:
        if len(sensor_ids) != 3:
            raise ValueError("TriSensorVerifier requires exactly 3 sensor IDs.")
        self.sensor_ids = sensor_ids
        self.cfg = config or VerifierConfig()
        self.pairs: Tuple[Tuple[str, str], ...] = (
            (sensor_ids[0], sensor_ids[1]),
            (sensor_ids[1], sensor_ids[2]),
            (sensor_ids[0], sensor_ids[2]),
        )
        self.reset()

    def reset(self) -> None:
        self.cusum: Dict[str, float] = {f"{a}_vs_{b}": 0.0 for a, b in self.pairs}
        self.prev_positions: Dict[str, np.ndarray] = {}
        self.vel_ref_positions: Dict[str, np.ndarray] = {}
        self.vel_ref_steps: Dict[str, int] = {}
        self.freeze_counters: Dict[str, int] = {sid: 0 for sid in self.sensor_ids}
        self.quarantined_reason: Dict[str, str] = {}
        self.clean_streak: Dict[str, int] = {sid: 0 for sid in self.sensor_ids}

    def _is_physically_valid(self, r: SensorReading) -> Tuple[bool, str]:
        if r.position is None or len(r.position) != 3:
            return False, "INVALID_SHAPE"
        if not bool(np.all(np.isfinite(r.position))):
            return False, "BLACKOUT_OR_NAN"
        b_min = np.asarray(self.cfg.bounds_min, dtype=np.float64)
        b_max = np.asarray(self.cfg.bounds_max, dtype=np.float64)
        if np.any(r.position < b_min) or np.any(r.position > b_max):
            return False, "OUT_OF_ARENA_BOUNDS"
        return True, "OK"

    @staticmethod
    def _normalized_pair_z(ra: SensorReading, rb: SensorReading) -> float:
        diff_norm = float(np.linalg.norm(ra.position - rb.position))
        denom = math.sqrt(3.0 * (ra.nominal_sigma ** 2 + rb.nominal_sigma ** 2))
        return diff_norm / max(denom, 1e-9)

    @staticmethod
    def _inverse_variance_fuse(readings: List[SensorReading]) -> np.ndarray:
        weights = np.array([1.0 / max(r.nominal_sigma ** 2, 1e-9) for r in readings], dtype=np.float64)
        weights /= np.sum(weights)
        fused = np.zeros(3, dtype=np.float64)
        for w, r in zip(weights, readings):
            fused += w * r.position
        return fused

    def verify_and_fuse(self, readings: Dict[str, SensorReading]) -> VerificationOutput:
        step = next(iter(readings.values())).step
        audit_events: List[Dict[str, object]] = []

        # --- Layer 1A: Physical Validity Guard (NaN / Inf / Bounds) ---
        valid_ids: List[str] = []
        instant_rejected: Dict[str, str] = {}
        for sid in self.sensor_ids:
            r = readings[sid]
            ok, reason = self._is_physically_valid(r)
            if ok:
                valid_ids.append(sid)
            else:
                instant_rejected[sid] = reason
                self.quarantined_reason[sid] = reason
                self.clean_streak[sid] = 0
                audit_events.append({
                    "step": step,
                    "event": "PHYSICAL_REJECT",
                    "sensor_id": sid,
                    "reason": reason,
                })

        # --- Layer 1B: Physical Step-Velocity Plausibility Guard ---
        # Reject physically implausible jumps without polluting vel_ref_positions
        # so clean recovery ticks right after an outlier spike pass naturally.
        vel_rejected_ids: set[str] = set()
        if self.cfg.enable_velocity_guard:
            max_step_move = self.cfg.max_step_speed_m_per_s * self.cfg.step_dt_s
            for sid in list(valid_ids):
                if sid in self.vel_ref_positions:
                    elapsed_steps = max(1, step - self.vel_ref_steps[sid])
                    allowed_jump = max_step_move * elapsed_steps + self.cfg.velocity_noise_margin_m
                    jump_m = float(np.linalg.norm(readings[sid].position - self.vel_ref_positions[sid]))
                    if jump_m > allowed_jump:
                        reason = "STEP_VELOCITY_EXCEEDED"
                        instant_rejected[sid] = reason
                        self.quarantined_reason[sid] = reason
                        self.clean_streak[sid] = 0
                        valid_ids.remove(sid)
                        vel_rejected_ids.add(sid)
                        audit_events.append({
                            "step": step,
                            "event": "VELOCITY_GUARD_REJECT",
                            "sensor_id": sid,
                            "reason": reason,
                            "jump_m": round(jump_m, 4),
                            "allowed_m": round(allowed_jump, 4),
                        })

        # --- Layer 2: Retimestamped-Freeze Detector ---
        # Detect sensor whose physical output does not change while peers genuinely move.
        step_deltas: Dict[str, float] = {}
        for sid in valid_ids:
            if sid in self.prev_positions:
                step_deltas[sid] = float(np.linalg.norm(readings[sid].position - self.prev_positions[sid]))

        for sid in list(valid_ids):
            if sid in step_deltas:
                peer_deltas = [step_deltas[p] for p in valid_ids if p != sid and p in step_deltas]
                peers_moving = len(peer_deltas) >= 1 and float(np.median(peer_deltas)) >= self.cfg.peer_motion_eps_m
                if step_deltas[sid] <= self.cfg.freeze_eps_m and peers_moving:
                    self.freeze_counters[sid] += 1
                else:
                    self.freeze_counters[sid] = 0

                if self.freeze_counters[sid] >= self.cfg.freeze_consecutive_steps:
                    reason = "RETIMESTAMPED_FREEZE"
                    instant_rejected[sid] = reason
                    self.quarantined_reason[sid] = reason
                    self.clean_streak[sid] = 0
                    valid_ids.remove(sid)
                    audit_events.append({
                        "step": step,
                        "event": "FREEZE_DETECTED",
                        "sensor_id": sid,
                        "reason": reason,
                        "delta_m": round(step_deltas[sid], 6),
                    })
                elif self.cfg.latch_freeze_fault and self.quarantined_reason.get(sid) == "RETIMESTAMPED_FREEZE":
                    instant_rejected[sid] = "RETIMESTAMPED_FREEZE"
                    valid_ids.remove(sid)

        # Update raw previous positions for Layer 2 freeze detection
        # (Kinematic vel_ref_positions is updated AFTER Layer 4 only for non-quarantined readings
        # so Layer-3-rejected medium spikes never corrupt the velocity reference!)
        for sid in self.sensor_ids:
            if np.all(np.isfinite(readings[sid].position)):
                self.prev_positions[sid] = readings[sid].position.copy()

        # --- Layer 3: Pairwise Normalized Disagreement + Winsorized Deterministic Page CUSUM ---
        pairwise_z: Dict[str, float] = {}
        pair_bad: Dict[Tuple[str, str], bool] = {}
        pair_reason: Dict[Tuple[str, str], str] = {}

        for a, b in self.pairs:
            key = f"{a}_vs_{b}"
            if a in valid_ids and b in valid_ids:
                z = self._normalized_pair_z(readings[a], readings[b])
                pairwise_z[key] = round(z, 4)

                # Winsorized input to deterministic Page CUSUM prevents single-tick spike poisoning
                # (Deterministic Page CUSUM reflects at zero and is NOT Ville-anytime-valid)
                z_cusum = min(z, self.cfg.cusum_winsorize_cap) if self.cfg.enable_winsorized_cusum else z
                s_new = max(0.0, self.cusum[key] + (z_cusum - self.cfg.cusum_allowance_k))
                self.cusum[key] = min(self.cfg.cusum_max_cap, s_new)

                is_spike = z > self.cfg.spike_z_threshold
                is_drift = self.cusum[key] > self.cfg.cusum_alarm_h
                pair_bad[(a, b)] = is_spike or is_drift
                if is_spike and is_drift:
                    pair_reason[(a, b)] = "DRIFT_AND_SPIKE"
                elif is_drift:
                    pair_reason[(a, b)] = "CUSUM_DRIFT"
                elif is_spike:
                    pair_reason[(a, b)] = "INSTANT_DISAGREEMENT"
                else:
                    pair_reason[(a, b)] = "OK"
            else:
                pairwise_z[key] = float("nan")
                pair_bad[(a, b)] = True
                pair_reason[(a, b)] = "SENSOR_UNAVAILABLE"

        # --- Layer 4A: Tri-Sensor Majority Consensus Selection ---
        candidate_used: List[str] = []
        active_quarantine: Dict[str, str] = dict(instant_rejected)
        already_abstained = False

        if len(valid_ids) == 3:
            s0, s1, s2 = self.sensor_ids
            bad_01 = pair_bad[(s0, s1)]
            bad_12 = pair_bad[(s1, s2)]
            bad_02 = pair_bad[(s0, s2)]

            if not bad_01 and not bad_12 and not bad_02:
                candidate_used = [s0, s1, s2]

            elif bad_01 and bad_02 and not bad_12:
                reason = pair_reason[(s0, s1)] if pair_reason[(s0, s1)] != "OK" else pair_reason[(s0, s2)]
                self.quarantined_reason[s0] = reason
                self.clean_streak[s0] = 0
                active_quarantine[s0] = reason
                candidate_used = [s1, s2]
                audit_events.append({"step": step, "event": "QUARANTINE_ISOLATED", "sensor_id": s0, "reason": reason})

            elif bad_01 and bad_12 and not bad_02:
                reason = pair_reason[(s0, s1)] if pair_reason[(s0, s1)] != "OK" else pair_reason[(s1, s2)]
                self.quarantined_reason[s1] = reason
                self.clean_streak[s1] = 0
                active_quarantine[s1] = reason
                candidate_used = [s0, s2]
                audit_events.append({"step": step, "event": "QUARANTINE_ISOLATED", "sensor_id": s1, "reason": reason})

            elif bad_02 and bad_12 and not bad_01:
                reason = pair_reason[(s0, s2)] if pair_reason[(s0, s2)] != "OK" else pair_reason[(s1, s2)]
                self.quarantined_reason[s2] = reason
                self.clean_streak[s2] = 0
                active_quarantine[s2] = reason
                candidate_used = [s0, s1]
                audit_events.append({"step": step, "event": "QUARANTINE_ISOLATED", "sensor_id": s2, "reason": reason})

            elif (bad_01 + bad_12 + bad_02) == 1:
                good_pairs = [
                    (p, pairwise_z[f"{p[0]}_vs_{p[1]}"])
                    for p in self.pairs
                    if not pair_bad[p]
                ]
                best_pair = min(good_pairs, key=lambda item: item[1])[0]
                odd_one = [s for s in self.sensor_ids if s not in best_pair][0]
                active_quarantine[odd_one] = "BORDERLINE_EXCLUDED"
                candidate_used = list(best_pair)

            else:
                for sid in self.sensor_ids:
                    active_quarantine[sid] = "NO_MAJORITY_CONSENSUS"
                candidate_used = []
                already_abstained = True
                audit_events.append({
                    "step": step,
                    "event": "FAIL_CLOSED_ABSTAIN",
                    "reason": "ALL_PAIRS_DISAGREE",
                })

        elif len(valid_ids) == 2:
            a, b = valid_ids[0], valid_ids[1]
            pair_key = (a, b) if (a, b) in pair_bad else (b, a)
            if not pair_bad[pair_key]:
                candidate_used = [a, b]
            else:
                for sid in valid_ids:
                    active_quarantine[sid] = "DUAL_FAULT_NO_QUORUM"
                candidate_used = []
                already_abstained = True
                audit_events.append({
                    "step": step,
                    "event": "FAIL_CLOSED_ABSTAIN",
                    "reason": "DUAL_FAULT_NO_QUORUM",
                })
        else:
            for sid in valid_ids:
                active_quarantine[sid] = "INSUFFICIENT_QUORUM"
            candidate_used = []
            already_abstained = True
            audit_events.append({
                "step": step,
                "event": "FAIL_CLOSED_ABSTAIN",
                "reason": "INSUFFICIENT_QUORUM",
            })

        # --- Layer 4B: Universal Recovery Probation Gate (Applied to ALL Fusion Branches) ---
        # Guarantees that NO previously quarantined sensor can re-enter display_pos/control_pos
        # without completing recovery_confirm_steps consecutive clean observations against active peers.
        used_sensors: List[str] = []
        for sid in candidate_used:
            if sid not in self.quarantined_reason:
                used_sensors.append(sid)
                continue

            q_reason = self.quarantined_reason[sid]
            if self.cfg.latch_freeze_fault and q_reason == "RETIMESTAMPED_FREEZE":
                self.clean_streak[sid] = 0
                active_quarantine[sid] = q_reason
                continue

            # Check pairwise agreement strictly against other candidate peers on this tick
            peer_zs = [
                pairwise_z[f"{a}_vs_{b}"]
                for a, b in self.pairs
                if sid in (a, b)
                and (b if a == sid else a) in candidate_used
                and math.isfinite(pairwise_z[f"{a}_vs_{b}"])
            ]
            if self.cfg.enable_recovery and len(peer_zs) >= 1 and all(z <= self.cfg.recovery_z_threshold for z in peer_zs):
                self.clean_streak[sid] += 1
                if self.clean_streak[sid] >= self.cfg.recovery_confirm_steps:
                    old_r = self.quarantined_reason.pop(sid)
                    self.clean_streak[sid] = 0
                    used_sensors.append(sid)
                    audit_events.append({
                        "step": step,
                        "event": "SENSOR_RECOVERED",
                        "sensor_id": sid,
                        "previous_reason": old_r,
                    })
                else:
                    active_quarantine[sid] = f"RECOVERY_PROBATION({self.clean_streak[sid]}/{self.cfg.recovery_confirm_steps})"
            else:
                self.clean_streak[sid] = 0
                active_quarantine[sid] = q_reason

        # If recovery probation reduced the verified quorum below 2, fail closed!
        if len(used_sensors) < 2 and not already_abstained:
            for sid in used_sensors:
                active_quarantine[sid] = "PROBATION_INSUFFICIENT_QUORUM"
            used_sensors = []
            audit_events.append({
                "step": step,
                "event": "FAIL_CLOSED_ABSTAIN",
                "reason": "PROBATION_INSUFFICIENT_QUORUM",
            })

        # Update kinematic velocity reference ONLY for readings that passed verification
        # (or clean probation readings that agreed with healthy peers)
        for sid in self.sensor_ids:
            if (
                sid in valid_ids
                and sid not in vel_rejected_ids
                and (
                    sid in used_sensors
                    or str(active_quarantine.get(sid, "")).startswith("RECOVERY_PROBATION")
                )
            ):
                self.vel_ref_positions[sid] = readings[sid].position.copy()
                self.vel_ref_steps[sid] = step

        # --- Final Output Packaging (Strictly Exclude Quarantined Values) ---
        excluded_raw: Dict[str, List[Optional[float]]] = {}
        for sid in active_quarantine:
            pos = readings[sid].position
            excluded_raw[sid] = [
                round(float(v), 5) if math.isfinite(float(v)) else None
                for v in pos
            ]

        if len(used_sensors) >= 2:
            fused = self._inverse_variance_fuse([readings[s] for s in used_sensors])
            mode = "HEALTHY_3" if len(used_sensors) == 3 else "DEGRADED_2_ISOLATED"
            return VerificationOutput(
                step=step,
                trusted=True,
                mode=mode,
                action="CONTINUE",
                display_pos=fused.copy(),
                control_pos=fused.copy(),
                used_sensors=used_sensors,
                quarantined_sensors=active_quarantine,
                excluded_raw_values=excluded_raw,
                pairwise_z=pairwise_z,
                pairwise_cusum={k: round(v, 4) for k, v in self.cusum.items()},
                audit_events=audit_events,
            )

        # Fail-closed: NEVER display or feed corrupted sensor values!
        return VerificationOutput(
            step=step,
            trusted=False,
            mode="FAIL_CLOSED_ABSTAIN",
            action="ABSTAIN_SAFE_STOP",
            display_pos=None,
            control_pos=None,
            used_sensors=[],
            quarantined_sensors=active_quarantine,
            excluded_raw_values=excluded_raw,
            pairwise_z=pairwise_z,
            pairwise_cusum={k: round(v, 4) for k, v in self.cusum.items()},
            audit_events=audit_events,
        )


# ---------------------------------------------------------------------------
# Comparison Baselines (for fair scientific A/B/C benchmarking)
# ---------------------------------------------------------------------------

class NaiveAverageFusion:
    """Arm A: Blindly averages all finite sensor readings without self-verification."""

    def __init__(self, sensor_ids: Tuple[str, str, str]) -> None:
        self.sensor_ids = sensor_ids

    def reset(self) -> None:
        pass

    def verify_and_fuse(self, readings: Dict[str, SensorReading]) -> VerificationOutput:
        step = next(iter(readings.values())).step
        finite = [readings[s] for s in self.sensor_ids if np.all(np.isfinite(readings[s].position))]
        if not finite:
            return VerificationOutput(
                step=step, trusted=False, mode="NAIVE_NO_DATA", action="ABSTAIN_SAFE_STOP",
                display_pos=None, control_pos=None,
            )
        avg = np.mean([r.position for r in finite], axis=0)
        return VerificationOutput(
            step=step, trusted=True, mode="NAIVE_AVG", action="CONTINUE",
            display_pos=avg.copy(), control_pos=avg.copy(),
            used_sensors=[r.sensor_id for r in finite],
        )


class TwoSensorMinSigmaBaseline:
    """
    Arm B: Replicates the limitation of src/aegis/sensing.py (SensorArbitrator).
    Compares primary (S1_VIO) vs verifier (S2_LIDAR); on mismatch falls back to
    the sensor with smaller nominal sigma (S1_VIO). Works when S2 fails, but
    fails catastrophically whenever S1_VIO itself drifts or freezes!
    """

    def __init__(self, sensor_ids: Tuple[str, str, str], mismatch_z: float = 3.2) -> None:
        self.sensor_ids = sensor_ids
        self.mismatch_z = mismatch_z

    def reset(self) -> None:
        pass

    def verify_and_fuse(self, readings: Dict[str, SensorReading]) -> VerificationOutput:
        step = next(iter(readings.values())).step
        r1 = readings[self.sensor_ids[0]]
        r2 = readings[self.sensor_ids[1]]
        ok1 = bool(np.all(np.isfinite(r1.position)))
        ok2 = bool(np.all(np.isfinite(r2.position)))

        if ok1 and ok2:
            diff = float(np.linalg.norm(r1.position - r2.position))
            denom = math.sqrt(3.0 * (r1.nominal_sigma ** 2 + r2.nominal_sigma ** 2))
            if diff / max(denom, 1e-9) > self.mismatch_z:
                # Mirror sensing.py: pick sensor with smaller nominal sigma (r1)
                chosen = r1 if r1.nominal_sigma <= r2.nominal_sigma else r2
                return VerificationOutput(
                    step=step, trusted=True, mode="TWO_SENSOR_FALLBACK_MIN_SIGMA",
                    action="CONTINUE", display_pos=chosen.position.copy(),
                    control_pos=chosen.position.copy(), used_sensors=[chosen.sensor_id],
                )
            w1 = 1.0 / (r1.nominal_sigma ** 2)
            w2 = 1.0 / (r2.nominal_sigma ** 2)
            fused = (w1 * r1.position + w2 * r2.position) / (w1 + w2)
            return VerificationOutput(
                step=step, trusted=True, mode="TWO_SENSOR_FUSED",
                action="CONTINUE", display_pos=fused.copy(),
                control_pos=fused.copy(), used_sensors=[r1.sensor_id, r2.sensor_id],
            )
        if ok1:
            return VerificationOutput(
                step=step, trusted=True, mode="TWO_SENSOR_SINGLE_S1", action="CONTINUE",
                display_pos=r1.position.copy(), control_pos=r1.position.copy(), used_sensors=[r1.sensor_id],
            )
        if ok2:
            return VerificationOutput(
                step=step, trusted=True, mode="TWO_SENSOR_SINGLE_S2", action="CONTINUE",
                display_pos=r2.position.copy(), control_pos=r2.position.copy(), used_sensors=[r2.sensor_id],
            )
        return VerificationOutput(
            step=step, trusted=False, mode="TWO_SENSOR_LOST", action="ABSTAIN_SAFE_STOP",
            display_pos=None, control_pos=None,
        )
