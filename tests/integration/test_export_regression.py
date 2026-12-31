# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Golden exports: ``export-track`` on RED001's stable period must keep giving the same tracks.

Each variant below is exported through the command line, as a published track is, and its
bundle compared column by column (``io.bundle_diff``) with the golden bundle checked in under
``tests/data/golden_exports/<variant>/``. A change to any column beyond the tolerances below,
a lost column, a changed sample count, or a changed pipeline step fails the test. New columns
are allowed (an export may gain one); a changed column is not.

A change that is meant to alter exports regenerates the goldens and says so in its commit:

    BIOLOGGER_UPDATE_GOLDEN=1 pytest tests/integration/test_export_regression.py

The tolerances absorb the float32 noise between platforms and library versions (a few units
in the last place of positions about 1 km from the origin), not a change of method: moving
the depth estimator, the pitch projection or the placement changes these columns by meters
or degrees.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from biologger_sim.io.bundle_diff import bundle_dir, diff_bundles, problems

DATA = Path(__file__).resolve().parents[1] / "data"
STABLE_CSV = DATA / "stable_period" / "RED001_20220812_19A0564_stable_period.csv"
GOLDEN = DATA / "golden_exports"
UPDATE = os.environ.get("BIOLOGGER_UPDATE_GOLDEN") == "1"

# Each variant: (track model, pitch_projection, depth algorithm, strict_r_parity).
VARIANTS: dict[str, tuple[str, bool, str, bool]] = {
    "dr": ("dead_reckoning", False, "acausal_interpolate", False),
    "pin": ("fix_pinned", False, "acausal_interpolate", False),
    "pin_pp": ("fix_pinned", True, "acausal_interpolate", False),
    "pin_fused": ("fix_pinned", False, "pitch_fused", False),
    "pin_pp_fused": ("fix_pinned", True, "pitch_fused", False),
    # strict_r_parity puts the R recipe back whatever else is configured.
    "pin_pp_fused_strict": ("fix_pinned", True, "pitch_fused", True),
    # The input has a recording gap (GAPS), across which interpolated depth must not blend.
    "pin_gap": ("fix_pinned", False, "acausal_interpolate", False),
}
# Records cut from the input to make a gap: 250 s at 16 Hz, from 25.5 m to 38 m.
GAPS = {"pin_gap": slice(8000, 12000)}
CSV_HEADER_LINES = 4

# Largest absolute difference allowed per column; others take DEFAULT_ATOL.
ATOL = {
    "t": 1e-3,
    "east_m": 0.02,
    "north_m": 0.02,
    "Depth": 2e-3,
    "depth_m": 2e-3,
    "heading_deg": 1e-2,
    "pitch_deg": 1e-2,
    "roll_deg": 1e-2,
    "roll_unwrapped_deg": 1e-2,
    "roll_rate_dps": 1e-2,
}
DEFAULT_ATOL = 1e-3
# Pipeline-step parameters compared exactly; float ones to this relative tolerance.
PARAM_RTOL = 1e-3


def _input(variant: str, tmp: Path) -> Path:
    """The stable period's CSV, or a copy in ``tmp`` without the variant's cut records."""
    if variant not in GAPS:
        return STABLE_CSV
    lines = STABLE_CSV.read_text().splitlines(keepends=True)
    header, records = lines[:CSV_HEADER_LINES], lines[CSV_HEADER_LINES:]
    del records[GAPS[variant]]
    path = tmp / STABLE_CSV.name
    path.write_text("".join(header + records))
    return path


def _config(variant: str, input_file: Path = STABLE_CSV) -> dict[str, Any]:
    model, pp, depth, strict = VARIANTS[variant]
    return {
        "mode": "LAB",
        "simulation": {
            "meta_file": str(DATA / "biologger_meta.csv"),
            "entities": [
                {
                    "sim_id": f"red001_stable_{variant}",
                    "tag_id": "RED001_20220812",
                    "sampling_rate_hz": 16.0,
                    "clock_source": "fixed_frequency",
                    "input_file": str(input_file),
                    "strict_r_parity": strict,
                    "calibration": {"sensor_signs": "negated"},
                    "depth_estimation": {"algorithm": depth},
                    "dead_reckoning": {"track_model": model, "pitch_projection": pp},
                }
            ],
        },
    }


def _export(config: dict[str, Any], tmp: Path) -> subprocess.CompletedProcess[str]:
    cfg = tmp / "config.yaml"
    cfg.write_text(yaml.safe_dump(config))
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "biologger_sim",
            "export-track",
            "--config",
            str(cfg),
            "--out",
            str(tmp / "out"),
        ],
        capture_output=True,
        text=True,
        cwd=tmp,
        timeout=600,
    )


def _close(a: Any, b: Any) -> bool:
    if isinstance(a, float) or isinstance(b, float):
        if not isinstance(a, int | float) or not isinstance(b, int | float):
            return False
        return abs(a - b) <= PARAM_RTOL * max(abs(a), abs(b), 1e-9)
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_close(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_close(x, y) for x, y in zip(a, b, strict=True))
    return bool(a == b)


@pytest.fixture(scope="module", autouse=True)
def _needs_data() -> None:
    if not STABLE_CSV.exists():
        pytest.skip(f"Input file not found: {STABLE_CSV}")


@pytest.mark.parametrize("variant", sorted(VARIANTS))
def test_export_matches_golden(variant: str, tmp_path: Path) -> None:
    run = _export(_config(variant, _input(variant, tmp_path)), tmp_path)
    assert run.returncode == 0, run.stderr[-2000:]
    new = bundle_dir(tmp_path / "out")
    golden = GOLDEN / variant
    if UPDATE:
        shutil.rmtree(golden, ignore_errors=True)
        golden.mkdir(parents=True)
        # The columns and metadata only: track.geojson is derived from them.
        shutil.copy2(new / "track.json", golden / "track.json")
        shutil.copytree(new / "samples", golden / "samples")
        pytest.skip(f"golden {variant} rewritten")
    assert (golden / "track.json").exists(), f"no golden for {variant}; see the module doc"
    diff = diff_bundles(golden, new)
    assert not problems(diff, ATOL, DEFAULT_ATOL), problems(diff, ATOL, DEFAULT_ATOL)
    changed = {step: pair for step, pair in diff.steps.items() if not _close(pair[0], pair[1])}
    assert not changed, json.dumps(changed, indent=1, default=str)[:4000]


def test_strict_parity_exports_the_r_recipe() -> None:
    meta = json.loads((GOLDEN / "pin_pp_fused_strict" / "track.json").read_text())
    steps = {s["step"]: s for s in meta["pipeline"]}
    assert steps["depth"]["method"] == "acausal_interpolate"
    assert steps["dead_reckoning"]["params"]["pitch_projection"] is False


def test_fused_variants_use_the_filter() -> None:
    for variant in ("pin_fused", "pin_pp_fused"):
        meta = json.loads((GOLDEN / variant / "track.json").read_text())
        depth = next(s for s in meta["pipeline"] if s["step"] == "depth")
        assert (depth["method"], depth["status"]) == ("pitch_fused", "applied"), variant
        assert depth["params"]["depth_readings"] == "raw"


def test_gap_variant_splits_depth_at_the_gap() -> None:
    meta = json.loads((GOLDEN / "pin_gap" / "track.json").read_text())
    depth = next(s for s in meta["pipeline"] if s["step"] == "depth")
    assert depth["method"] == "acausal_interpolate"
    assert depth["params"]["stretches"] == 2


def test_export_fails_without_a_bundle(tmp_path: Path) -> None:
    # An entity whose input is missing is skipped by the pipeline; the export must not
    # succeed with nothing written.
    config = _config("dr")
    config["simulation"]["entities"][0]["input_file"] = str(tmp_path / "missing.csv")
    run = _export(config, tmp_path)
    assert run.returncode == 2
    assert "No track exported for 1 of 1 entities" in run.stderr + run.stdout
    assert not (tmp_path / "out").exists() or not any((tmp_path / "out").rglob("track.json"))
