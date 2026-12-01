# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Tests for detect-mounts (tag package moves found in the static acceleration)."""

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from biologger_sim.__main__ import main
from biologger_sim.core.types import CalibrationConfig
from biologger_sim.functions.mount_moves import (
    DetectSettings,
    apply_signs,
    detect_mounts,
    detection_dict,
    evidence_table,
    proposal_yaml,
    read_seconds,
)
from biologger_sim.functions.rotation import xb, yb
from biologger_sim.processors.lab import yaw_matrix

T0 = pd.Timestamp("2026-07-28T00:00:00Z")
SPEED = 0.8  # m/s through the water


def synthetic(
    hours: float,
    mounts: list[tuple[float, float, float, float]],
    seed: int = 0,
    deep_roll_deg: float = 0.0,
) -> pd.DataFrame:
    """A 1 Hz record (depth, ax, ay, az in g) of a fish diving deep by day and shallow by
    night at SPEED, its pitch following the climb rate, its roll swinging +-10 deg.

    ``mounts`` lists (start hour, mount_yaw_deg, attachment roll, attachment pitch in deg):
    the tag reads the animal's gravity through the inverse of the rotation Lab Mode applies.
    ``deep_roll_deg`` adds a roll that grows from 100 m to its full value at 300 m and below.
    """
    rng = np.random.default_rng(seed)
    t = np.arange(int(hours * 3600), dtype=float)
    day = 0.5 * (1 + np.sin(2 * np.pi * t / 86400))
    depth = day * (300 + 250 * np.sin(2 * np.pi * t / 2400)) + (1 - day) * (
        30 + 20 * np.sin(2 * np.pi * t / 1200)
    )
    climb = -np.gradient(depth)
    pitch = np.arcsin(np.clip(climb / SPEED, -0.95, 0.95))
    roll = np.radians(
        10 * np.sin(2 * np.pi * t / 900)
        + rng.normal(0, 2, len(t))
        + deep_roll_deg * np.clip((depth - 100) / 200, 0, 1)
    )
    g_animal = np.column_stack(
        [-np.sin(pitch), np.cos(pitch) * np.sin(roll), np.cos(pitch) * np.cos(roll)]
    )
    acc = np.empty_like(g_animal)
    starts = [m[0] * 3600 for m in mounts] + [np.inf]
    for (_, yaw, r, p), a, b in zip(mounts, starts[:-1], starts[1:], strict=True):
        rows = (t >= a) & (t < b)
        rot = yaw_matrix(yaw) @ xb(math.radians(r)) @ yb(math.radians(p))
        acc[rows] = g_animal[rows] @ rot.T
    acc += rng.normal(0, 0.05, acc.shape)
    frame: pd.DataFrame = pd.DataFrame(
        {"depth": np.round(depth * 2) / 2, "ax": acc[:, 0], "ay": acc[:, 1], "az": acc[:, 2]},
        index=T0 + pd.to_timedelta(t, unit="s"),
    )
    return frame


def _yaw_off(a: float, b: float) -> float:
    return abs((a - b + 180) % 360 - 180)


FAST = DetectSettings(bootstrap=200)


@pytest.fixture(scope="module")
def two_moves() -> tuple[pd.DataFrame, list[tuple[float, float, float, float]]]:
    mounts = [(0.0, 180.0, -10.0, -20.0), (20.25, 54.0, 136.0, 19.0), (42.5, 300.0, -40.0, 5.0)]
    return synthetic(60, mounts), mounts


def test_finds_two_turns_with_time_yaw_and_checks(
    two_moves: tuple[pd.DataFrame, list[tuple[float, float, float, float]]],
) -> None:
    sec, mounts = two_moves
    det = detect_mounts(sec, FAST)
    print(evidence_table(det))
    assert len(det.changepoints) == 2
    for cp, (start_h, *_) in zip(det.changepoints, mounts[1:], strict=True):
        truth = T0 + pd.Timedelta(hours=start_h)
        assert abs(cp.time - truth) <= pd.Timedelta(minutes=5)
        assert cp.ci[0] <= truth <= cp.ci[1] + pd.Timedelta(minutes=1)
        assert cp.kind == "turn"
        assert cp.verdict == "pass"
        assert cp.agree_before > 0.95 and cp.agree_after > 0.95
        assert cp.agree_after_old_mount < 0.8
        assert cp.speed_after == pytest.approx(SPEED, rel=0.15)
        assert cp.speed_before == pytest.approx(SPEED, rel=0.15)
    for seg, (_, yaw, _, _) in zip(det.segments, mounts, strict=True):
        assert _yaw_off(seg.yaw_deg, yaw) <= 3
        lo, hi = seg.yaw_ci
        assert _yaw_off(lo, yaw) <= 10 and _yaw_off(hi, yaw) <= 10
        assert seg.r > 0.9


def test_proposal_is_a_valid_calibration_block(
    two_moves: tuple[pd.DataFrame, list[tuple[float, float, float, float]]],
) -> None:
    sec, mounts = two_moves
    det = detect_mounts(sec, FAST)
    text = proposal_yaml(det)
    cal = CalibrationConfig(**yaml.safe_load(text)["calibration"])
    assert _yaw_off(cal.mount_yaw_deg, mounts[0][1]) <= 3
    assert len(cal.mount_segments) == 2
    for m, (start_h, yaw, roll, pitch) in zip(cal.mount_segments, mounts[1:], strict=True):
        assert abs(m.start_utc - (T0 + pd.Timedelta(hours=start_h))) <= pd.Timedelta(minutes=5)
        assert _yaw_off(m.mount_yaw_deg, yaw) <= 3
        assert m.locked_attachment_roll_deg == pytest.approx(roll, abs=2)
        assert m.locked_attachment_pitch_deg == pytest.approx(pitch, abs=2)
    d = detection_dict(det)
    assert [c["kind"] for c in d["changepoints"]] == ["turn", "turn"]


def test_no_move_no_changepoint() -> None:
    det = detect_mounts(synthetic(48, [(0.0, 0.0, -10.0, 8.0)], seed=1), FAST)
    assert det.changepoints == []
    assert len(det.segments) == 1
    assert _yaw_off(det.segments[0].yaw_deg, 0.0) <= 3
    assert proposal_yaml(det).splitlines()[-1] == "  mount_segments: []"


def test_roll_change_is_a_tilt() -> None:
    """A 15 deg roll change with the forward axis unchanged is a tilt, not a turn, and the
    proposal lists it commented out unless tilts are asked for."""
    sec = synthetic(48, [(0.0, 90.0, -10.0, 0.0), (24.0, 90.0, 5.0, 0.0)], seed=2)
    det = detect_mounts(sec, FAST)
    assert len(det.changepoints) == 1
    cp = det.changepoints[0]
    assert cp.kind == "tilt"
    assert abs(cp.time - (T0 + pd.Timedelta(hours=24))) <= pd.Timedelta(minutes=10)
    assert cp.angle_deg == pytest.approx(15, abs=3)
    assert yaml.safe_load(proposal_yaml(det))["calibration"]["mount_segments"] == []
    on = yaml.safe_load(proposal_yaml(det, include_tilts=True))["calibration"]
    assert len(on["mount_segments"]) == 1
    assert on["mount_segments"][0]["locked_attachment_roll_deg"] == pytest.approx(5, abs=2)
    # With the tilt left out, the one mount's angles come from the whole record.
    text = proposal_yaml(det)
    roll0 = float(text.split("# locked_attachment_roll_deg: ")[1].split()[0])
    assert roll0 == pytest.approx(-2.5, abs=2)


def test_read_seconds_means_across_chunks(tmp_path: Path) -> None:
    """25 Hz rows become 1 Hz means, also when a second spans two chunks; seconds without
    rows are NaN and the accelerometer may start later than the depth."""
    t = pd.Timestamp("2026-06-29T00:00:00Z") + pd.to_timedelta(np.arange(250) * 40, unit="ms")
    t = t[(t < t[0] + pd.Timedelta(seconds=5)) | (t >= t[0] + pd.Timedelta(seconds=6))]
    n = len(t)
    ax = np.arange(n, dtype=float)
    frame = pd.DataFrame(
        {
            "datetime_utc": [f"{v:%Y-%m-%dT%H:%M:%S.%f}"[:-3] + "Z" for v in t],
            "depth_m": np.full(n, 12.0),
            "temperature_c": np.full(n, 20.0),
            "accelX_total_raw_g": ax,
            "accelY_total_raw_g": np.zeros(n),
            "accelZ_total_raw_g": np.ones(n),
        }
    )
    frame.loc[:24, "accelX_total_raw_g"] = np.nan
    path = tmp_path / "tag-standard.csv"
    frame.to_csv(path, index=False, na_rep="NA")
    sec = read_seconds(path, chunk_rows=37)
    assert len(sec) == 10
    assert sec["ax"].isna().tolist() == [True] + [False] * 4 + [True] + [False] * 4
    assert sec["ax"].iloc[1] == pytest.approx(ax[25:50].mean())
    assert sec["depth"].iloc[0] == 12.0
    assert apply_signs(sec, "negated")["az"].iloc[1] == -1.0


def test_read_seconds_rejects_other_files(tmp_path: Path) -> None:
    path = tmp_path / "x.csv"
    pd.DataFrame({"a": [1]}).to_csv(path, index=False)
    with pytest.raises(ValueError, match="not a standard export"):
        read_seconds(path)


def test_cli_prints_proposal_and_evidence(
    two_moves: tuple[pd.DataFrame, list[tuple[float, float, float, float]]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """detect-mounts reads the 1 Hz cache when present, applies --start, and prints a
    calibration block that loads, then the evidence; --json writes the same findings."""
    sec, _ = two_moves
    cache = tmp_path / "seconds.parquet"
    sec.to_parquet(cache)
    out_json = tmp_path / "found.json"
    argv = [
        "biologger-sim",
        "detect-mounts",
        "--input",
        str(tmp_path / "absent-standard.csv"),
        "--cache",
        str(cache),
        "--start",
        "2026-07-28T06:00:00Z",
        "--bootstrap",
        "100",
        "--json",
        str(out_json),
    ]
    monkeypatch.setattr("sys.argv", argv)
    main()
    text = capsys.readouterr().out
    block = text.split("\n\n")[0]
    cal = yaml.safe_load(block)["calibration"]
    assert len(cal["mount_segments"]) == 2
    assert "Changepoints" in text
    found = json.loads(out_json.read_text())
    assert found["segments"][0]["start_utc"] == "2026-07-28T06:00:00Z"
    assert [c["kind"] for c in found["changepoints"]] == ["turn", "turn"]


def test_depth_posture_is_not_a_move() -> None:
    """A fish that rolls 30 deg further whenever it is deep (by day) holds one mount: the
    shared posture offset per depth class absorbs it, and without that offset the daily
    swings come out as changepoints."""
    sec = synthetic(72, [(0.0, 180.0, -10.0, -20.0)], seed=3, deep_roll_deg=30.0)
    det = detect_mounts(sec, FAST)
    assert det.changepoints == []
    assert max(v for v in det.posture_deg if v is not None) > 15
    off = detect_mounts(sec, DetectSettings(bootstrap=50, posture_by_depth=False))
    assert len(off.changepoints) >= 2


def test_max_depth_segments_on_shallow_records_only() -> None:
    """With max_depth_m the segmentation sees only shallow records, so a move made at depth
    is placed in the first shallow stretch after it; yaw and checks still use every record."""
    mounts = [(0.0, 180.0, -10.0, -20.0), (30.0, 54.0, 136.0, 19.0)]
    sec = synthetic(60, mounts, seed=4)
    det = detect_mounts(sec, DetectSettings(bootstrap=100, max_depth_m=50.0))
    assert [c.kind for c in det.changepoints] == ["turn"]
    cp = det.changepoints[0]
    truth = T0 + pd.Timedelta(hours=30)
    assert truth <= cp.time <= truth + pd.Timedelta(hours=12)
    assert sec["depth"].loc[cp.time : cp.time + pd.Timedelta(minutes=1)].max() <= 50
    assert _yaw_off(det.segments[1].yaw_deg, 54.0) <= 3
