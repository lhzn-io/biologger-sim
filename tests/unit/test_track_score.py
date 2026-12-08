# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Tests for the track skill score (core.track_score) and score-track (io.score_track)."""

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from biologger_sim.core.georef import GeoFix, GeoReference
from biologger_sim.core.track_models import apply_track_model
from biologger_sim.core.track_score import (
    BELOW_FLOOR_MARGIN_M,
    Dem,
    ScoreFix,
    prism,
    score,
    window_speeds,
)
from biologger_sim.core.types import TrackModel
from biologger_sim.io.score_track import read_fixes_csv, score_bundle
from biologger_sim.io.track_bundle import Provenance, write_bundle

T0 = 1_700_000_000.0
HOUR = 3600.0
ORIGIN = (40.0, -70.0)


def metric(result: dict, name: str) -> float | None:
    value: float | None = next(m["value"] for m in result["metrics"] if m["name"] == name)
    return value


def swim(
    speed: np.ndarray, heading_deg: float = 90.0, rate_hz: float = 1.0
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Times and north/east of a swim at the given per-sample speeds on one heading."""
    t = T0 + np.arange(len(speed)) / rate_hz
    step = speed / rate_hz
    h = math.radians(heading_deg)
    north = np.concatenate([[0.0], np.cumsum(step[:-1] * math.cos(h))])
    east = np.concatenate([[0.0], np.cumsum(step[:-1] * math.sin(h))])
    return t, north, east


def fixes(t: np.ndarray, north: np.ndarray, east: np.ndarray, pinned: bool) -> list[ScoreFix]:
    return [
        ScoreFix("start", float(t[0]), 0.0, 0.0, used=True),
        ScoreFix("end", float(t[-1]), float(north[-1]), float(east[-1]), used=pinned),
    ]


def georef_of(end: ScoreFix, t_end: float) -> GeoReference:
    """A GeoReference whose end fix sits at ``end``'s north/east from ORIGIN."""
    lat = ORIGIN[0] + math.degrees(end.north / 6371000.0)
    lon = ORIGIN[1] + math.degrees(end.east / (6371000.0 * math.cos(math.radians(ORIGIN[0]))))
    return GeoReference(GeoFix(T0, *ORIGIN), GeoFix(t_end, lat, lon))


class TestStraightSwim:
    """A 1 m/s swim east for an hour, scored against its own end."""

    def setup_method(self) -> None:
        self.t, self.north, self.east = swim(np.full(3601, 1.0))
        depth = np.full(len(self.t), 20.0)
        self.result = score(
            self.t,
            self.north,
            self.east,
            depth,
            ORIGIN,
            fixes(self.t, self.north, self.east, pinned=False),
            v_max=1.5,
        )

    def test_no_miss_and_the_path(self) -> None:
        assert metric(self.result, "end_fix_miss") == pytest.approx(0.0, abs=1e-6)
        assert metric(self.result, "path_length") == pytest.approx(3600.0)
        assert metric(self.result, "end_fix_miss_pct_path") == pytest.approx(0.0, abs=1e-6)

    def test_speed_and_prism(self) -> None:
        assert metric(self.result, "speed_p50") == pytest.approx(1.0)
        assert metric(self.result, "speed_over_bound_share") == 0.0
        assert metric(self.result, "prism_outside_share") == 0.0
        assert metric(self.result, "required_speed") == pytest.approx(1.0)

    def test_no_dem_no_seafloor_metrics(self) -> None:
        names = {m["name"] for m in self.result["metrics"]}
        assert "below_seafloor_share" not in names
        assert all(m["by"] == "score-track" for m in self.result["metrics"])


class TestPinning:
    """A heading bias and a speed step, dead-reckoned, then pinned by the simulator itself."""

    def setup_method(self) -> None:
        # True swim: east, 1.0 m/s for the first half hour, 1.4 m/s for the second.
        speed = np.where(np.arange(3601) < 1800, 1.0, 1.4)
        self.t, self.north, self.east = swim(speed)
        # Dead reckoning: 1 m/s throughout, heading 10 degrees off.
        _, self.dr_n, self.dr_e = swim(np.full(3601, 1.0), heading_deg=100.0)
        self.end = ScoreFix("end", float(self.t[-1]), float(self.north[-1]), float(self.east[-1]))
        self.mid = ScoreFix(
            "argos", float(self.t[1800]), float(self.north[1800]), float(self.east[1800])
        )
        self.depth = np.full(len(self.t), 20.0)

    def scored(self, n: np.ndarray, e: np.ndarray, pinned: bool) -> dict:
        end = ScoreFix("end", self.end.t, self.end.north, self.end.east, used=pinned)
        start = ScoreFix("start", T0, 0.0, 0.0, used=True)
        return score(self.t, n, e, self.depth, ORIGIN, [start, end, self.mid], v_max=1.5)

    def test_dead_reckoning_misses_the_end(self) -> None:
        r = self.scored(self.dr_n, self.dr_e, pinned=False)
        expected = math.hypot(self.dr_n[-1] - self.end.north, self.dr_e[-1] - self.end.east)
        assert metric(r, "end_fix_miss") == pytest.approx(expected)
        assert expected > 700.0  # 4320 m true against 3600 m dead-reckoned, 10 degrees apart

    def test_pinned_meets_the_end_and_misses_the_midpoint(self) -> None:
        georef = georef_of(self.end, self.end.t)
        n, e, used = apply_track_model(TrackModel.FIX_PINNED, self.t, self.dr_n, self.dr_e, georef)
        assert used == TrackModel.FIX_PINNED
        r = self.scored(n, e, pinned=True)
        # The fixes are placed through lat/lon, so the end matches to a few centimeters.
        assert metric(r, "end_fix_miss") == pytest.approx(0.0, abs=0.05)
        # Pinning spreads the speed step evenly: scale 4320/3600 = 1.2, so the midpoint lands at
        # 1800 x 1.2 = 2160 m against the true 1800 m.
        assert metric(r, "interior_fix_miss_median") == pytest.approx(360.0, abs=0.5)
        assert metric(r, "interior_fix_count") == 1.0
        mid = next(f for f in r["fixes"] if f["kind"] == "argos")
        assert mid["used"] is False and mid["outside_track_s"] == 0.0

    def test_interior_fix_in_sigma(self) -> None:
        mid = ScoreFix("argos", self.mid.t, self.mid.north + 300.0, self.mid.east, error_m=150.0)
        start = ScoreFix("start", T0, 0.0, 0.0, used=True)
        r = score(self.t, self.north, self.east, self.depth, ORIGIN, [start, mid], v_max=1.5)
        assert r["fixes"][1]["miss_sigma"] == pytest.approx(2.0)


class TestPrism:
    def test_track_that_cannot_reach_the_end(self) -> None:
        t, north, east = swim(np.full(3601, 1.0))
        start = ScoreFix("start", T0, 0.0, 0.0)
        end = ScoreFix("end", float(t[-1]), 0.0, 3600.0 + 2000.0)  # 2 km past the swim
        box = prism(t, north, east, start, end, v_max=1.2)
        # At x m east (x s in) the end is 5600 - x m away with 3600 - x s left: over 1.2 m/s for
        # every x, so every sample is outside.
        assert box["outside_share"] == 1.0
        # Largest need, 60 s before the end: 2060 m in 60 s.
        assert box["required_speed_m_s"] == pytest.approx(2060.0 / 60.0, rel=1e-3)

    def test_start_only(self) -> None:
        t, north, east = swim(np.full(601, 2.0))
        box = prism(t, north, east, ScoreFix("start", T0, 0.0, 0.0), None, v_max=1.5)
        assert box["outside_share"] == pytest.approx(600 / 601, abs=0.01)
        assert box["required_speed_m_s"] == pytest.approx(2.0)


def test_window_speeds_skip_gaps() -> None:
    t = np.concatenate([np.arange(0.0, 181.0), np.arange(600.0, 781.0)])
    east = t * 1.0
    north = np.zeros_like(t)
    speeds = window_speeds(t, north, east)
    assert len(speeds) == 6  # three windows each side; the 420 s gap window is left out
    assert np.allclose(speeds, 1.0)


class TestSeafloor:
    def dem(self, tmp_path: Path, elevation: float) -> Dem:
        # A 4 x 4 grid, 0.01 degree cells, around ORIGIN; one no-data cell in a corner.
        grid = np.full(16, elevation, dtype="<f4")
        grid[0] = np.nan
        (tmp_path / "elevation.bin").write_bytes(grid.tobytes())
        lat, lon = ORIGIN
        bounds = [lon - 0.02, lat - 0.02, lon + 0.02, lat + 0.02]
        meta = {"width": 4, "height": 4, "bounds": bounds, "dx": 0.01, "dy": 0.01}
        (tmp_path / "meta.json").write_text(json.dumps(meta))
        return Dem.read(tmp_path)

    def run(self, dem: Dem, depth_m: float, east_m: float = 100.0) -> dict:
        t, north, east = swim(np.full(61, east_m / 60.0))
        depth = np.full(len(t), depth_m)
        return score(t, north, east, depth, ORIGIN, fixes(t, north, east, False), 1.5, dem)

    def test_above_the_seafloor(self, tmp_path: Path) -> None:
        r = self.run(self.dem(tmp_path, -100.0), depth_m=95.0)
        assert metric(r, "below_seafloor_share") == 0.0
        assert metric(r, "dem_covered_share") == 1.0

    def test_below_by_more_than_the_margin(self, tmp_path: Path) -> None:
        r = self.run(self.dem(tmp_path, -100.0), depth_m=100.0 + BELOW_FLOOR_MARGIN_M + 5.0)
        assert metric(r, "below_seafloor_share") == 1.0
        assert metric(r, "below_seafloor_max") == pytest.approx(
            BELOW_FLOOR_MARGIN_M + 5.0, abs=1e-3
        )

    def test_outside_the_dem(self, tmp_path: Path) -> None:
        r = self.run(self.dem(tmp_path, -100.0), depth_m=500.0, east_m=50_000.0)
        covered = metric(r, "dem_covered_share")
        assert covered is not None and covered < 0.1

    def test_bilinear_between_cell_centers(self, tmp_path: Path) -> None:
        grid = np.array([0, 10, 20, 30], dtype="<f4")  # one row, west to east
        (tmp_path / "elevation.bin").write_bytes(grid.tobytes())
        meta = {"width": 4, "height": 1, "bounds": [0.0, 0.0, 4.0, 1.0]}
        (tmp_path / "meta.json").write_text(json.dumps(meta))
        dem = Dem.read(tmp_path)
        # Cell centers at lon 0.5, 1.5, 2.5, 3.5; halfway between the first two gives 5.
        got = dem.elevation(np.array([0.5, 0.5, 0.5]), np.array([0.5, 1.0, 0.2]))
        assert got[0] == pytest.approx(0.0) and got[1] == pytest.approx(5.0)
        assert math.isnan(got[2])  # west of the first cell center


def test_read_fixes_csv(tmp_path: Path) -> None:
    path = tmp_path / "fixes.csv"
    path.write_text(
        "time_utc,lat,lon,source,error_m\n"
        "2023-11-14T23:00:00Z,40.01,-70.0,argos,500\n"
        "2023-11-14T22:30:00Z,40.0,-70.01,argos,\n"
    )
    georef = GeoReference(GeoFix(T0, *ORIGIN))
    got = read_fixes_csv(path, georef)
    assert [f.kind for f in got] == ["argos", "argos"]
    assert got[0].t < got[1].t  # sorted by time
    assert got[0].error_m is None and got[1].error_m == 500.0
    assert got[1].north == pytest.approx(1111.9, abs=0.5)


def test_score_bundle_writes_score_json(tmp_path: Path) -> None:
    n = 7200
    t = T0 + np.arange(n) / 2.0  # 2 Hz for an hour
    s = np.arange(n) / 2.0
    rows = pd.DataFrame(
        {
            "timestamp": t,
            "Depth": np.full(n, 30.0),
            "VeDBA": np.full(n, 0.5),
            "pitch_degrees": np.zeros(n),
            "roll_degrees": np.zeros(n),
            "heading_degrees": np.full(n, 90.0),
            "pseudo_x": np.zeros(n),
            "pseudo_y": s * 1.0,
        }
    )
    end_lon = ORIGIN[1] + math.degrees(3599.5 / (6371000.0 * math.cos(math.radians(ORIGIN[0]))))
    georef = GeoReference(GeoFix(T0, *ORIGIN), GeoFix(float(t[-1]), ORIGIN[0], end_lon))
    prov = Provenance(deployment_id="DEP_1", sim_id="sim", run_id="r1")
    write_bundle(tmp_path, rows, georef, prov, rate_hz=1.0)
    scored = score_bundle(tmp_path, v_max=1.5)
    on_disk = json.loads((tmp_path / "score.json").read_text())
    assert on_disk["schema"] == "track-score-v1" and on_disk["run_id"] == "r1"
    assert on_disk["inputs"]["v_max_source"] == "given"
    assert metric(scored, "end_fix_miss") == pytest.approx(0.0, abs=1.0)
    assert metric(scored, "speed_p50") == pytest.approx(1.0, rel=1e-3)
