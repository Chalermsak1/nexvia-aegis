"""Reproducible 1D braking & fallback control sweep runner.

Executes nominal, delayed, ramped, power-loss, disturbance/actuator-limit, and
combined-fault scenarios using braking_fixture_1d and writes immutable raw
evidence (per-step CSV traces, per-scenario JSON summaries, campaign summary,
and campaign_manifest.json with source commit, configs, status, and SHA-256).
"""
from __future__ import annotations

import argparse
import csv
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import subprocess

from aegis.development.braking_fixture_1d import (
    ActuatorSpec,
    EpisodeResult,
    FallbackBrakeController,
    ScenarioConfig,
    export_raw_evidence,
    run_episode,
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_source_commit(repo_root: Path | None = None) -> str:
    root = repo_root or Path(__file__).resolve().parents[2]
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        if out:
            return out
    except (OSError, subprocess.CalledProcessError):
        pass

    head_file = root / ".git" / "HEAD"
    if head_file.is_file():
        head = head_file.read_text(encoding="utf-8").strip()
        if head.startswith("ref:"):
            ref = head.split(":", 1)[1].strip()
            ref_file = root / ".git" / ref
            if ref_file.is_file():
                return ref_file.read_text(encoding="utf-8").strip()
            packed = root / ".git" / "packed-refs"
            if packed.is_file():
                for line in packed.read_text(encoding="utf-8").splitlines():
                    if not line.startswith("#") and line.endswith(f" {ref}"):
                        return line.split(" ", 1)[0].strip()
        elif len(head) >= 7:
            return head
    return "UNKNOWN"


def build_scenarios() -> list[tuple[ScenarioConfig, dict]]:
    """Return ordered list of (ScenarioConfig, controller_kwargs)."""
    default_ctrl = dict(max_brake_force_n=50.0, trigger_margin_m=1.5, assumed_decel_m_s2=2.5)
    return [
        (
            ScenarioConfig(
                name="01_nominal_ideal",
                initial_velocity_m_s=5.0,
                obstacle_position_m=10.0,
                primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=5000.0, cap_n=50.0),
            ),
            default_ctrl,
        ),
        (
            ScenarioConfig(
                name="02_delay_100ms",
                initial_velocity_m_s=5.0,
                obstacle_position_m=10.0,
                primary_actuator=ActuatorSpec(delay_ticks=5, slew_n_s=5000.0, cap_n=50.0),
            ),
            default_ctrl,
        ),
        (
            ScenarioConfig(
                name="03_delay_300ms",
                initial_velocity_m_s=5.0,
                obstacle_position_m=10.0,
                primary_actuator=ActuatorSpec(delay_ticks=15, slew_n_s=5000.0, cap_n=50.0),
            ),
            default_ctrl,
        ),
        (
            ScenarioConfig(
                name="04_delay_600ms",
                initial_velocity_m_s=5.0,
                obstacle_position_m=10.0,
                primary_actuator=ActuatorSpec(delay_ticks=30, slew_n_s=5000.0, cap_n=50.0),
            ),
            default_ctrl,
        ),
        (
            ScenarioConfig(
                name="05_ramp_100n_s",
                initial_velocity_m_s=5.0,
                obstacle_position_m=10.0,
                primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=100.0, cap_n=50.0),
            ),
            default_ctrl,
        ),
        (
            ScenarioConfig(
                name="06_ramp_40n_s",
                initial_velocity_m_s=5.0,
                obstacle_position_m=10.0,
                primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=40.0, cap_n=50.0),
            ),
            default_ctrl,
        ),
        (
            ScenarioConfig(
                name="07_ramp_15n_s",
                initial_velocity_m_s=5.0,
                obstacle_position_m=10.0,
                primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=15.0, cap_n=50.0),
            ),
            default_ctrl,
        ),
        (
            ScenarioConfig(
                name="08_power_loss_backup_ok",
                initial_velocity_m_s=5.0,
                obstacle_position_m=10.0,
                primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=2000.0, cap_n=50.0),
                backup_actuator=ActuatorSpec(delay_ticks=3, slew_n_s=500.0, cap_n=35.0),
                power_loss_tick=30,
                backup_available=True,
            ),
            default_ctrl,
        ),
        (
            ScenarioConfig(
                name="09_power_loss_backup_weak",
                initial_velocity_m_s=5.0,
                obstacle_position_m=10.0,
                primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=2000.0, cap_n=50.0),
                backup_actuator=ActuatorSpec(delay_ticks=10, slew_n_s=100.0, cap_n=12.0),
                power_loss_tick=30,
                backup_available=True,
            ),
            default_ctrl,
        ),
        (
            ScenarioConfig(
                name="10_power_loss_no_backup",
                initial_velocity_m_s=5.0,
                obstacle_position_m=10.0,
                primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=2000.0, cap_n=50.0),
                backup_actuator=ActuatorSpec(delay_ticks=3, slew_n_s=500.0, cap_n=35.0),
                power_loss_tick=30,
                backup_available=False,
            ),
            default_ctrl,
        ),
        (
            ScenarioConfig(
                name="11_disturbance_15n_cap_50n",
                initial_velocity_m_s=5.0,
                obstacle_position_m=10.0,
                primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=2000.0, cap_n=50.0),
                disturbance_n=15.0,
            ),
            default_ctrl,
        ),
        (
            ScenarioConfig(
                name="12_disturbance_30n_cap_25n",
                initial_velocity_m_s=5.0,
                obstacle_position_m=10.0,
                primary_actuator=ActuatorSpec(delay_ticks=0, slew_n_s=2000.0, cap_n=25.0),
                disturbance_n=30.0,
            ),
            default_ctrl,
        ),
        (
            ScenarioConfig(
                name="13_combined_moderate",
                initial_velocity_m_s=5.0,
                obstacle_position_m=10.0,
                primary_actuator=ActuatorSpec(delay_ticks=3, slew_n_s=150.0, cap_n=45.0),
                backup_actuator=ActuatorSpec(delay_ticks=3, slew_n_s=120.0, cap_n=35.0),
                power_loss_tick=40,
                backup_available=True,
                disturbance_n=8.0,
            ),
            default_ctrl,
        ),
        (
            ScenarioConfig(
                name="14_combined_severe",
                initial_velocity_m_s=5.0,
                obstacle_position_m=10.0,
                primary_actuator=ActuatorSpec(delay_ticks=8, slew_n_s=60.0, cap_n=40.0),
                backup_actuator=ActuatorSpec(delay_ticks=8, slew_n_s=50.0, cap_n=25.0),
                power_loss_tick=40,
                backup_available=True,
                disturbance_n=15.0,
            ),
            default_ctrl,
        ),
    ]


def run_campaign(output_dir: Path) -> list[dict]:
    output_dir.mkdir(parents=True, exist_ok=True)
    summary_csv = output_dir / "campaign_summary.csv"
    summary_json = output_dir / "campaign_summary.json"
    manifest_json = output_dir / "campaign_manifest.json"
    for reserved in (summary_csv, summary_json, manifest_json):
        if reserved.exists():
            raise FileExistsError(f"Refusing to overwrite existing campaign artifact: {reserved}")

    rows: list[dict] = []
    scenario_entries: list[dict] = []
    evidence_paths: list[Path] = []

    for cfg, ctrl_kwargs in build_scenarios():
        ctrl = FallbackBrakeController(**ctrl_kwargs)
        res: EpisodeResult = run_episode(cfg, ctrl)
        csv_path, json_path = export_raw_evidence(res, output_dir)
        evidence_paths.extend((csv_path, json_path))

        scenario_entries.append(
            {
                "name": cfg.name,
                "config": asdict(cfg),
                "controller": dict(ctrl_kwargs),
                "outcome": res.outcome,
                "physically_stopped": res.physically_stopped,
                "collided": res.collided,
            }
        )
        rows.append(
            {
                "scenario": res.scenario,
                "outcome": res.outcome,
                "physically_stopped": res.physically_stopped,
                "collided": res.collided,
                "delay_ticks": cfg.primary_actuator.delay_ticks,
                "slew_n_s": cfg.primary_actuator.slew_n_s,
                "cap_n": cfg.primary_actuator.cap_n,
                "power_loss_tick": cfg.power_loss_tick,
                "backup_available": cfg.backup_available if cfg.backup_actuator else False,
                "disturbance_n": cfg.disturbance_n,
                "brake_cmd_time_s": res.brake_cmd_time_s,
                "brake_engage_time_s": res.brake_engage_time_s,
                "stop_time_s": res.stop_time_s,
                "stopping_distance_m": res.stopping_distance_m,
                "impact_time_s": res.impact_time_s,
                "impact_velocity_m_s": res.impact_velocity_m_s,
                "max_actual_brake_force_n": res.max_actual_brake_force_n,
                "min_clearance_m": res.min_clearance_m,
                "final_velocity_m_s": res.final_velocity_m_s,
                "step_count": len(res.steps),
            }
        )

    with summary_csv.open("x", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    with summary_json.open("x", encoding="utf-8") as handle:
        json.dump(rows, handle, indent=2)

    evidence_paths.extend((summary_csv, summary_json))
    evidence_hashes = [
        {
            "filename": path.name,
            "size_bytes": path.stat().st_size,
            "sha256": _sha256_file(path),
        }
        for path in sorted(evidence_paths, key=lambda p: p.name)
    ]

    passed = sum(1 for r in rows if r["outcome"] == "SAFE_PHYSICAL_STOP")
    collided = sum(1 for r in rows if r["outcome"] == "COLLISION")
    horizon_exceeded = len(rows) - passed - collided

    manifest = {
        "schema_version": "braking_fixture_1d_manifest_v1",
        "simulation_only": True,
        "hardware_validation": False,
        "gate_b": "GATE_B_NOT_AUTHORIZED",
        "source_commit": _resolve_source_commit(),
        "status": "COMPLETED",
        "counts": {
            "total_scenarios": len(rows),
            "safe_physical_stop": passed,
            "collision": collided,
            "horizon_exceeded": horizon_exceeded,
        },
        "scenarios": scenario_entries,
        "evidence_files": evidence_hashes,
    }
    with manifest_json.open("x", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2)

    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Run 1D braking fault sweep and export raw evidence.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("results/research_development/braking_fixture_1d/run_02"),
        help="Previously unused directory for raw evidence output.",
    )
    args = parser.parse_args()
    rows = run_campaign(args.output_dir)
    passed = sum(1 for r in rows if r["outcome"] == "SAFE_PHYSICAL_STOP")
    failed = len(rows) - passed
    print(f"Completed {len(rows)} scenarios -> {passed} SAFE_PHYSICAL_STOP, {failed} FAILED/COLLISION")
    print(f"Raw evidence & manifest written to: {args.output_dir}")


if __name__ == "__main__":
    main()
