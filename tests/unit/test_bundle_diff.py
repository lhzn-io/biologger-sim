# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""io.bundle_diff and the diff-bundles command: the reproducibility check for exports."""

import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from biologger_sim.core.georef import GeoFix, GeoReference
from biologger_sim.io.bundle_diff import diff_bundles, problems
from biologger_sim.io.track_bundle import Provenance, write_bundle

T0 = 1_700_000_000.0


def _write(path: Path, north_shift: float = 0.0, extra: bool = False) -> Path:
    n = 40
    s = np.arange(n) / 4.0
    rows = pd.DataFrame(
        {
            "timestamp": T0 + s,
            "pseudo_x": s + north_shift,
            "pseudo_y": np.zeros(n),
            "Depth": np.linspace(5.0, 9.0, n),
            "heading_degrees": np.zeros(n),
        }
    )
    if extra:
        rows["depth_rate_m_s"] = np.full(n, 0.4)
    prov = Provenance(deployment_id="SYN001", sim_id="syn", run_id="r1")
    write_bundle(path, rows, GeoReference(start=GeoFix(T0, 10.0, -30.0)), prov, rate_hz=1.0)
    return path


def test_identical_bundles(tmp_path: Path) -> None:
    a, b = _write(tmp_path / "a"), _write(tmp_path / "b")
    diff = diff_bundles(a, b)
    assert diff.count[0] == diff.count[1]
    assert all(d.max_abs == 0 and d.nan_mismatch == 0 for d in diff.columns.values())
    assert problems(diff) == []


def test_a_shifted_column_beyond_tolerance(tmp_path: Path) -> None:
    diff = diff_bundles(_write(tmp_path / "a"), _write(tmp_path / "b", north_shift=0.5))
    assert diff.columns["north_m"].max_abs > 0.4
    assert any("north_m" in p for p in problems(diff, {"north_m": 0.01}))
    assert not problems(diff, {"north_m": 1.0})


def test_new_and_lost_columns(tmp_path: Path) -> None:
    plain, extra = _write(tmp_path / "a"), _write(tmp_path / "b", extra=True)
    gained = diff_bundles(plain, extra)
    assert gained.only_new == ["depth_rate_m_s"]
    assert problems(gained) == []
    assert problems(gained, allow_new_columns=False) == [
        "column depth_rate_m_s only in the new bundle"
    ]
    lost = diff_bundles(extra, plain)
    assert problems(lost) == ["column depth_rate_m_s missing from the new bundle"]


def test_command_exit_codes(tmp_path: Path) -> None:
    a, b = _write(tmp_path / "a"), _write(tmp_path / "b", north_shift=0.5)

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "biologger_sim", "diff-bundles", *args],
            capture_output=True,
            text=True,
            timeout=120,
        )

    same = run(str(a), str(a))
    assert same.returncode == 0 and "SAME within tolerance" in same.stdout
    differs = run(str(a), str(b))
    assert differs.returncode == 1 and "DIFFERS: column north_m" in differs.stdout
    assert run(str(a), str(b), "--atol", "north_m=1").returncode == 0
    assert run(str(a), str(tmp_path / "none")).returncode == 2
