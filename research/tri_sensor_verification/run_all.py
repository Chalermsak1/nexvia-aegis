"""
One-Click Experiment Runner for VS Code (Run #2 — Multi-Seed + No-Overwrite).

Runs the entire pipeline in order:
  1. Unit tests (pytest -v)
  2. 20-scenario x 3-arm x 5-seed (300 episodes) 3D maze exploration benchmark
  3. Generates 5 high-resolution (300 DPI) PNG plots (including Run #1 vs Run #2 ablation)
  4. Builds the interactive 5-Tab HTML dashboard (use --open to launch in browser)
"""

from __future__ import annotations

import argparse
from pathlib import Path
import os
import sys
import webbrowser
import pytest

# Ensure workspace root and src/ are always on sys.path even when clicking Run in VS Code
ROOT = Path(__file__).resolve().parents[2]
for p in (str(ROOT), str(ROOT / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

from research.tri_sensor_verification.maze_experiment_runner import run_full_experiment
from research.tri_sensor_verification.plot_results import generate_all_plots
from research.tri_sensor_verification.build_dashboard import build_dashboard


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Tri-Sensor Self-Verification Benchmark (Run #2).")
    parser.add_argument("--run-name", default=None, help="Output folder under research/tri_sensor_verification/logs/ (never overwrites).")
    parser.add_argument("--num-seeds", type=int, default=5, help="Deterministic seeds per scenario (default: 5).")
    parser.add_argument("--open", action="store_true", help="Open HTML dashboard in browser when complete.")
    args = parser.parse_args()

    print("\n[1/4] Running pytest unit tests...")
    exit_code = pytest.main(["-v", str(ROOT / "research" / "tri_sensor_verification" / "tests" / "test_tri_sensor_verifier.py")])
    if exit_code != 0:
        raise SystemExit(exit_code)

    print(f"\n[2/4] Running 20-scenario x 3-arm x {args.num_seeds}-seed 3D Maze Experiment...")
    run_dir = run_full_experiment(run_name=args.run_name, num_seeds=args.num_seeds)

    print("\n[3/4] Generating 300-DPI PNG plots...")
    generate_all_plots(str(run_dir))

    print("\n[4/4] Building Interactive 5-Tab Dashboard...")
    dash_path = build_dashboard(str(run_dir))
    resolved = dash_path.resolve()
    if args.open:
        if hasattr(os, "startfile"):
            os.startfile(str(resolved))
        else:
            webbrowser.open(resolved.as_uri())
    print(f"\nALL DONE! Dashboard saved at: {resolved}")


if __name__ == "__main__":
    main()
