# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""core.depth.pitch_fused: depth from swim speed and pitch, corrected by the readings.

The synthetic animal swims at 0.6 m/s with a tag pitched 3 deg nose-down against its body
(the filter's pitch offset). Its depth sensor reads once a second on a 1 m grid offset by
0.25 m, as the 2026 swordfish tags do, and the depth column holds those readings linearly
interpolated to 50 Hz (or NaN between them, as the R-era exports).
"""

import dataclasses
import math
import warnings
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd
import pytest

from biologger_sim.core import provenance
from biologger_sim.core.depth import estimate_depth, pitch_fused
from biologger_sim.core.georef import GeoFix, GeoReference
from biologger_sim.core.types import (
    DeadReckoningConfig,
    DepthAlgorithm,
    DepthConfig,
    DepthReadings,
    EntityConfig,
    PitchFusedConfig,
    SensorSigns,
)
from biologger_sim.io.data_loader import apply_sensor_signs, load_and_filter_data
from biologger_sim.io.track_bundle import Provenance, read_bundle, write_bundle
from biologger_sim.processors.lab import PostFactoProcessor

FREQ = 50
SPEED = 0.6
OFFSET_DEG = 3.0
SECONDS = 1200
PRIOR = 1.0  # deliberately off, so that the speed is recovered from the dives
STEEP_DIVE_S = 60.0  # level, then 45 deg nose-down
GENTLE_DIVE_S = 200.0  # level, then 10 deg nose-down


def _pitch_true(t: np.ndarray) -> np.ndarray:
    """Pitch (rad, nose up positive): dives and a climb from level, then a yo-yo, 1 s ramps."""
    th = np.zeros_like(t)
    for a, b, deg in (
        (STEEP_DIVE_S, 100.0, -45.0),
        (120.0, 160.0, 30.0),
        (GENTLE_DIVE_S, 260.0, -10.0),
    ):
        th[(t >= a) & (t < b)] = math.radians(deg)
    yo = t >= 300.0
    th[yo] = math.radians(35.0) * np.sin(2 * np.pi * (t[yo] - 300.0) / 90.0)
    k = np.ones(FREQ) / FREQ
    return np.convolve(np.pad(th, (0, FREQ - 1), mode="edge"), k, "valid")


def _quantize(depth: np.ndarray) -> np.ndarray:
    return np.asarray(np.round(depth - 0.25) + 0.25)


class Dive:
    """The synthetic record: truth, measured pitch, and both depth-column forms."""

    def __init__(self, start_depth: float = 30.0) -> None:
        self.t = np.arange(SECONDS * FREQ) / FREQ
        theta = _pitch_true(self.t)
        self.truth = start_depth - np.cumsum(SPEED * np.sin(theta)) / FREQ
        self.pitch = theta - math.radians(OFFSET_DEG)
        self.reading_t = np.arange(0.37, SECONDS - 1, 1.0)
        self.reading_v = _quantize(np.interp(self.reading_t, self.t, self.truth))
        self.interpolated = np.interp(self.t, self.reading_t, self.reading_v)
        self.sparse = np.full(len(self.t), np.nan)
        self.sparse[np.round(self.reading_t * FREQ).astype(int)] = self.reading_v
        # Sample-and-hold (the 2025 swordfish exports): each reading until the next, NaN
        # before the first; a reading starts on the first record at or after its time.
        self.reading_rec = np.ceil(self.reading_t * FREQ).astype(int)
        last = np.searchsorted(self.reading_rec, np.arange(len(self.t)), side="right") - 1
        self.held = np.where(last >= 0, self.reading_v[np.maximum(last, 0)], np.nan)

    def run(self, column: np.ndarray, **cfg: Any) -> Any:
        depth_cfg = DepthConfig.model_validate({"algorithm": "pitch_fused", "pitch_fused": cfg})
        return estimate_depth(depth_cfg, self.t, column, self.pitch, PRIOR, FREQ)

    def interp(self) -> Any:
        cfg = DepthConfig(algorithm=DepthAlgorithm.ACAUSAL_INTERP)
        return estimate_depth(cfg, self.t, self.interpolated, self.pitch, PRIOR, FREQ)

    def onset(self, depth: np.ndarray, start_s: float, thresh_m: float) -> float:
        """Seconds after start_s until the depth first leaves its start value by thresh_m."""
        base = np.interp(start_s, self.t, self.truth)
        moved = (self.t >= start_s) & (np.abs(depth - base) > thresh_m)
        return float(self.t[np.argmax(moved)] - start_s)


def _rmse(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.sqrt(np.mean((a - b) ** 2)))


@pytest.fixture(scope="module")
def dive() -> Dive:
    return Dive()


@pytest.fixture(scope="module")
def fused(dive: Dive) -> Any:
    return dive.run(dive.interpolated)


class TestSyntheticDive:
    def test_dispatch_and_outputs(self, dive: Dive, fused: Any) -> None:
        assert fused.algorithm_used == DepthAlgorithm.PITCH_FUSED
        n = len(dive.t)
        for arr in (fused.depth, fused.depth_rate_m_s, fused.speed_m_s, fused.depth_sigma_m):
            assert arr.shape == (n,) and np.isfinite(arr).all()
        # The R column stays in meters per record.
        np.testing.assert_allclose(fused.vertical_velocity * FREQ, fused.depth_rate_m_s)
        assert fused.params["depth_readings"] == "slope_changes"
        assert fused.params["sensor_step_m"] == pytest.approx(1.0)
        assert fused.params["pitch_depth_corr"] > 0.9

    def test_depth_beats_interpolation(self, dive: Dive, fused: Any) -> None:
        interp = dive.interp().depth
        fused_rmse = _rmse(fused.depth, dive.truth)
        assert fused_rmse < 0.15
        assert fused_rmse < 0.9 * _rmse(interp, dive.truth)
        fused_max = np.abs(fused.depth - dive.truth).max()
        assert fused_max < 0.4
        assert fused_max < 0.7 * np.abs(interp - dive.truth).max()

    def test_steep_dive_onset(self, dive: Dive, fused: Any) -> None:
        truth = dive.onset(dive.truth, STEEP_DIVE_S, 0.5)
        lag_fused = dive.onset(fused.depth, STEEP_DIVE_S, 0.5) - truth
        lag_interp = dive.onset(dive.interp().depth, STEEP_DIVE_S, 0.5) - truth
        assert abs(lag_fused) < 0.3
        assert abs(lag_fused) < abs(lag_interp)

    @pytest.mark.parametrize("start_s", [STEEP_DIVE_S, GENTLE_DIVE_S])
    def test_depth_through_a_dive_start(self, dive: Dive, fused: Any, start_s: float) -> None:
        first = (dive.t >= start_s) & (dive.t < start_s + 10.0)
        fused_err = np.abs(fused.depth[first] - dive.truth[first]).max()
        interp_err = np.abs(dive.interp().depth[first] - dive.truth[first]).max()
        assert fused_err < 0.3
        assert fused_err < interp_err

    def test_speed_and_offset_recovered(self, dive: Dive, fused: Any) -> None:
        swimming = np.abs(np.sin(dive.pitch + math.radians(OFFSET_DEG))) > 0.3
        assert np.median(fused.speed_m_s[swimming]) == pytest.approx(SPEED, rel=0.1)
        assert fused.params["pitch_offset_deg_median"] == pytest.approx(OFFSET_DEG, abs=2.0)

    def test_rate_is_the_derivative_of_depth(self, fused: Any) -> None:
        integrated = fused.depth[0] + np.concatenate(
            [[0.0], np.cumsum(fused.depth_rate_m_s[1:]) / FREQ]
        )
        assert np.abs(integrated - fused.depth).max() < 1e-6

    def test_raw_readings_give_the_same_depth(self, dive: Dive, fused: Any) -> None:
        r = dive.run(dive.sparse)
        assert r.params["depth_readings"] == "raw"
        assert r.params["n_readings"] == len(dive.reading_v)
        assert _rmse(r.depth, dive.truth) < 0.15

    def test_forward_only(self, dive: Dive, fused: Any) -> None:
        f = dive.run(dive.interpolated, smoother="none")
        assert f.params["smoother"] == "none"
        assert _rmse(f.depth, dive.truth) < 0.25
        # The backward pass narrows the uncertainty.
        assert np.median(fused.depth_sigma_m) < np.median(f.depth_sigma_m)


class TestReadings:
    def test_slope_changes_recover_the_readings(self, dive: Dive) -> None:
        r = pitch_fused.slope_change_readings(dive.interpolated, FREQ)
        reading_pos = dive.reading_t * FREQ
        # Every recovered reading is on the generated readings' line, and every generated
        # reading where the slope changes is recovered.
        assert np.abs(r.value - np.interp(r.pos, reading_pos, dive.reading_v)).max() < 1e-9
        slopes = np.diff(dive.reading_v)
        breaks = reading_pos[1:-1][np.abs(np.diff(slopes)) > 1e-9]
        breaks = breaks[(breaks > 3) & (breaks < len(dive.t) - 4)]
        nearest = np.abs(r.pos[:, None] - breaks[None, :]).min(axis=0)
        assert nearest.max() < 1e-6
        assert r.step_m == pytest.approx(1.0)

    def test_straight_runs_get_readings(self) -> None:
        # A steady descent: no slope break for 60 s, yet a reading each second.
        t = np.arange(60 * FREQ) / FREQ
        r = pitch_fused.slope_change_readings(10.0 + 0.5 * t, FREQ)
        assert len(r.pos) >= 59
        assert np.diff(r.pos).max() <= 1.5 * FREQ

    def test_auto_picks_raw_for_gaps(self, dive: Dive) -> None:
        auto = pitch_fused.find_readings(dive.sparse, DepthReadings.AUTO, FREQ)
        assert auto.source == "raw"
        interpolated = pitch_fused.find_readings(dive.interpolated, DepthReadings.AUTO, FREQ)
        assert interpolated.source == "slope_changes"
        held = pitch_fused.find_readings(dive.held, DepthReadings.AUTO, FREQ)
        assert held.source == "held"

    def test_median_run_tells_held_from_interpolated(self, dive: Dive) -> None:
        # A 1 m step against a 0.6 m/s swimmer: most readings repeat the one before, so
        # the median run spans several readings.
        assert pitch_fused.median_run(dive.held) >= FREQ
        assert pitch_fused.median_run(dive.interpolated) == 1.0

    def test_held_readings_recover_the_readings(self, dive: Dive) -> None:
        r = pitch_fused.held_readings(dive.held, FREQ)
        assert r.source == "held"
        assert r.step_m == pytest.approx(1.0)
        # Every generated reading is found, at its record and value, including those that
        # repeat the one before (a run spanning several readings).
        found = dict(zip(r.pos.astype(int).tolist(), r.value.tolist(), strict=True))
        for rec, value in zip(dive.reading_rec.tolist(), dive.reading_v.tolist(), strict=True):
            assert found[rec] == value
        # At most one extra, on the hold that runs past the last reading to the record end.
        assert len(r.pos) - len(dive.reading_rec) <= 1
        repeats = int((np.diff(dive.reading_v) == 0).sum())
        assert repeats > 100  # the test covers runs spanning several readings

    def test_held_readings_skip_nan(self, dive: Dive) -> None:
        column = dive.held.copy()
        gap = (dive.t >= 400) & (dive.t < 430)
        column[gap] = np.nan
        r = pitch_fused.held_readings(column, FREQ)
        assert np.isfinite(r.value).all()
        assert not ((r.pos >= 400 * FREQ) & (r.pos < 430 * FREQ)).any()
        assert len(r.pos) > 0.95 * (SECONDS - 30)

    def test_fused_depth_from_a_held_column(self, dive: Dive) -> None:
        r = dive.run(dive.held)
        assert r.algorithm_used == DepthAlgorithm.PITCH_FUSED
        assert r.params["depth_readings"] == "held"
        assert r.params["sensor_step_m"] == pytest.approx(1.0)
        assert r.params["speed_m_s_median"] == pytest.approx(SPEED, rel=0.1)
        assert r.params["pitch_offset_deg_median"] == pytest.approx(OFFSET_DEG, abs=2.0)
        start = int(dive.reading_rec[0])
        acausal = DepthConfig(algorithm=DepthAlgorithm.ACAUSAL_INTERP)
        interp = estimate_depth(acausal, dive.t, dive.held, None, PRIOR, FREQ)
        fused_rmse = _rmse(r.depth[start:], dive.truth[start:])
        assert fused_rmse < 0.15
        # 0.09 m against 0.17 m when written.
        assert fused_rmse < 0.6 * _rmse(interp.depth[start:], dive.truth[start:])

    def test_auto_picks_slope_changes_for_a_few_nan(self, dive: Dive) -> None:
        # An interpolated column with NaN on its first records (WHOI.001_20260728 has 176 of
        # 37.4 M) is not a raw column: every other record would count as a reading.
        column = dive.interpolated.copy()
        column[:176] = np.nan
        r = pitch_fused.find_readings(column, DepthReadings.AUTO, FREQ)
        assert r.source == "slope_changes"
        assert r.step_m == pytest.approx(1.0)
        assert len(r.pos) < 1.5 * SECONDS
        assert r.pos.min() >= 175.5
        reading_pos = dive.reading_t * FREQ
        assert np.abs(r.value - np.interp(r.pos, reading_pos, dive.reading_v)).max() < 1e-9

    def test_slope_changes_keep_no_reading_in_a_gap(self, dive: Dive) -> None:
        column = dive.interpolated.copy()
        gap = (dive.t >= 400) & (dive.t < 430)
        column[gap] = np.nan
        r = pitch_fused.slope_change_readings(column, FREQ)
        inside = (r.pos > 400 * FREQ + 0.5) & (r.pos < 430 * FREQ - 1.5)
        assert not inside.any()
        assert len(r.pos) > 0.9 * (SECONDS - 30)

    def test_fused_depth_with_a_few_nan(self, dive: Dive) -> None:
        column = dive.interpolated.copy()
        column[:176] = np.nan
        r = dive.run(column)
        assert r.algorithm_used == DepthAlgorithm.PITCH_FUSED
        assert r.params["depth_readings"] == "slope_changes"
        assert abs(r.params["pitch_offset_deg_median"]) < 5.0
        assert _rmse(r.depth[200:], dive.truth[200:]) < 0.15


class TestSurface:
    def test_shallow_swimming_is_not_pinned_at_zero(self) -> None:
        # From 0.1 m: a dive to about 5 m and back (so that the readings show a 1 m step),
        # then a shallow yo-yo between 0.1 and 0.9 m, which the sensor reads as 0 m throughout.
        t = np.arange(600 * FREQ) / FREQ
        theta = np.zeros_like(t)
        theta[(t >= 20) & (t < 45)] = math.radians(-20.0)
        theta[(t >= 45) & (t < 70)] = math.radians(20.0)
        top = t >= 100
        theta[top] = math.radians(-8.0) * np.sin(2 * np.pi * (t[top] - 100) / 30.0)
        truth = 0.1 - np.cumsum(SPEED * np.sin(theta)) / FREQ
        reading_t = np.arange(0.37, 599, 1.0)
        values = np.interp(reading_t, t, truth)
        readings = np.where(values < 1.0, 0.0, np.floor(values))
        column = np.full(len(t), np.nan)
        column[np.round(reading_t * FREQ).astype(int)] = readings
        cfg = DepthConfig.model_validate(
            {"algorithm": "pitch_fused", "pitch_fused": {"speed_prior_m_s": SPEED}}
        )
        r = estimate_depth(cfg, t, column, theta, PRIOR, FREQ)
        assert r.algorithm_used == DepthAlgorithm.PITCH_FUSED
        assert r.params["sensor_step_m"] == pytest.approx(1.0)
        assert r.params["n_surface_skipped"] > 0
        assert (r.depth >= 0).all()
        shallow = t >= 120
        assert np.mean(r.depth[shallow] < 0.05) < 0.1  # not held at 0 m
        assert r.depth[shallow].max() < 1.5
        assert _rmse(r.depth[shallow], truth[shallow]) < 0.4


class TestGap:
    def test_sigma_grows_through_a_gap_without_a_jump(self, dive: Dive) -> None:
        column = dive.sparse.copy()
        gap = (dive.t >= 400) & (dive.t < 430)
        column[gap] = np.nan
        r = dive.run(column)
        mid = (dive.t >= 413) & (dive.t < 417)
        away = (dive.t >= 600) & (dive.t < 700)
        assert r.depth_sigma_m[mid].min() > 2 * np.median(r.depth_sigma_m[away])
        # About 0.012 m per record at 0.6 m/s; no step at the reading that ends the gap.
        assert np.abs(np.diff(r.depth)).max() < 0.05
        assert _rmse(r.depth[gap], dive.truth[gap]) < 0.5


class TestFallback:
    def _check(self, r: Any, reason: str) -> None:
        assert r.algorithm_used == DepthAlgorithm.ACAUSAL_INTERP
        assert r.params["fallback_from"] == "pitch_fused"
        assert reason in r.params["reason"]
        assert r.speed_m_s is None and r.depth_sigma_m is None

    def test_no_pitch(self, dive: Dive) -> None:
        cfg = DepthConfig(algorithm=DepthAlgorithm.PITCH_FUSED)
        self._check(estimate_depth(cfg, dive.t, dive.sparse, None, PRIOR, FREQ), "no pitch")

    def test_one_reading(self) -> None:
        column = np.full(100, np.nan)
        column[10] = 5.0
        cfg = DepthConfig(algorithm=DepthAlgorithm.PITCH_FUSED)
        r = estimate_depth(cfg, None, column, np.zeros(100), PRIOR, FREQ)
        self._check(r, "1 depth readings")

    def test_slope_changes_on_a_held_column(self, dive: Dive) -> None:
        # No slope breaks, so no sensor step: the 1 s filler points are not used as exact
        # readings (the 2025 swordfish exports before depth_readings: held).
        r = dive.run(dive.held, depth_readings="slope_changes")
        self._check(r, "slope_changes found no sensor step")

    def test_pitch_with_the_wrong_sign(self, dive: Dive) -> None:
        cfg = DepthConfig(algorithm=DepthAlgorithm.PITCH_FUSED)
        r = estimate_depth(cfg, dive.t, dive.interpolated, -dive.pitch, PRIOR, FREQ)
        self._check(r, "sensor_signs")

    def test_pitch_offset_beyond_the_limit(
        self, dive: Dive, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = pitch_fused.estimate

        def drifted(*args: Any, **kwargs: Any) -> Any:
            r = real(*args, **kwargs)
            return dataclasses.replace(r, params={**r.params, "pitch_offset_deg_median": -2514.8})

        monkeypatch.setattr(pitch_fused, "estimate", drifted)
        cfg = DepthConfig(algorithm=DepthAlgorithm.PITCH_FUSED)
        r = estimate_depth(cfg, dive.t, dive.interpolated, dive.pitch, PRIOR, FREQ)
        self._check(r, "median pitch offset -2514.8 deg")

    def test_fallback_matches_the_r_recipe(self, dive: Dive) -> None:
        cfg = DepthConfig(algorithm=DepthAlgorithm.PITCH_FUSED)
        r = estimate_depth(cfg, dive.t, dive.sparse, None, PRIOR, FREQ)
        acausal = DepthConfig(algorithm=DepthAlgorithm.ACAUSAL_INTERP)
        expected = estimate_depth(acausal, dive.t, dive.sparse, None, PRIOR, FREQ)
        np.testing.assert_array_equal(r.depth, expected.depth)


class TestConfig:
    def test_defaults(self) -> None:
        cfg = DepthConfig()
        assert cfg.pitch_fused == PitchFusedConfig()
        assert cfg.pitch_fused.smoother.value == "rts"

    def test_prior_overrides_the_dead_reckoning_speed(self, dive: Dive) -> None:
        r = dive.run(dive.interpolated, speed_prior_m_s=0.7)
        assert r.params["speed_prior_m_s"] == 0.7

    def test_strict_parity_puts_back_the_r_recipe(self) -> None:
        with pytest.warns(UserWarning) as record:
            entity = EntityConfig.model_validate(
                {
                    "sim_id": "tag",
                    "input_file": "tag.csv",
                    "strict_r_parity": True,
                    "depth_estimation": {"algorithm": "pitch_fused"},
                }
            )
        assert entity.depth_estimation.algorithm == DepthAlgorithm.ACAUSAL_INTERP
        assert [str(w.message) for w in record] == [
            "[tag] strict_r_parity overrides depth algorithm to ACAUSAL_INTERP."
        ]

    def test_method_version(self) -> None:
        assert "pitch_fused" in provenance.METHOD_VERSIONS

    def test_invalid_parameters_rejected(self) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with pytest.raises(ValueError):
                PitchFusedConfig(speed_tau_s=0)
            with pytest.raises(ValueError):
                PitchFusedConfig(step_s=-0.1)


# RED001's stable period through Lab Mode, with the deployment's own sensor_signs (negated);
# the strict_r_parity profile keeps r_script, which turns pitch the other way.
DATA = Path(__file__).resolve().parents[1] / "data"
STABLE_CSV = DATA / "stable_period" / "RED001_20220812_19A0564_stable_period.csv"
LAB_FREQ = 16


def _load_stable() -> pd.DataFrame:
    if not STABLE_CSV.exists():
        pytest.skip(f"Input file not found: {STABLE_CSV}")
    return load_and_filter_data(STABLE_CSV, DATA / "biologger_meta.csv", "RED001_20220812")


def _lab_run(
    signs: SensorSigns, depth: np.ndarray | None = None
) -> tuple[pd.DataFrame, PostFactoProcessor]:
    df = apply_sensor_signs(_load_stable(), signs)
    if depth is not None:
        df["Depth"] = depth
    processor = PostFactoProcessor(
        filt_len=48,
        freq=LAB_FREQ,
        r_exact_mode=True,
        compute_attachment_angles=True,
        compute_mag_offsets=True,
        debug_level=0,
        depth_cfg=DepthConfig(algorithm=DepthAlgorithm.PITCH_FUSED),
        dr_cfg=DeadReckoningConfig(constant_speed_m_s=1.0),
    )
    records = df.to_dict("records")
    for record in records:
        processor.process(cast(dict[str, Any], record))
    processor.calibrate_from_batch_data()
    processor.reset()
    out = pd.DataFrame([processor.process(cast(dict[str, Any], r)) for r in records])
    return out, processor


def _depth_step(processor: PostFactoProcessor) -> dict[str, Any]:
    record = processor.provenance_record()
    provenance.validate(record["pipeline"], record["metrics"])
    return dict(next(s for s in record["pipeline"] if s["step"] == "depth"))


@pytest.fixture(scope="module")
def run() -> tuple[pd.DataFrame, PostFactoProcessor]:
    return _lab_run(SensorSigns.NEGATED)


class TestLab:
    def test_fused_depth_on_red001(self, run: tuple[pd.DataFrame, PostFactoProcessor]) -> None:
        out, processor = run
        result = processor.depth_result
        assert result is not None and result.algorithm_used == DepthAlgorithm.PITCH_FUSED
        # The speed that the depth change and pitch imply (a least-squares fit gives 0.53
        # m/s), far from the 1.0 m/s prior, and a pitch offset of about a degree.
        assert 0.4 < result.params["speed_m_s_median"] < 0.7
        assert abs(result.params["pitch_offset_deg_median"]) < 5.0
        assert result.params["pitch_depth_corr"] > 0.5
        readings = pitch_fused.raw_readings(np.asarray(processor.batch_depth_data, float))
        at = out["Depth"].to_numpy(np.float64)[readings.pos.astype(int)]
        assert _rmse(at, readings.value) < 0.3

    def test_columns_and_provenance(self, run: tuple[pd.DataFrame, PostFactoProcessor]) -> None:
        out, processor = run
        for col in ("depth_rate_m_s", "speed_from_depth_m_s", "depth_sigma_m"):
            assert col in out and np.isfinite(out[col].to_numpy(np.float64)).all()
        np.testing.assert_allclose(
            out["vertical_velocity"].to_numpy(np.float64) * LAB_FREQ,
            out["depth_rate_m_s"].to_numpy(np.float64),
        )
        step = _depth_step(processor)
        assert step["method"] == "pitch_fused" and step["status"] == "applied"
        assert step["version"] == provenance.METHOD_VERSIONS["pitch_fused"]
        assert step["params"]["depth_readings"] == "raw"

    def test_r_script_signs_fall_back(self) -> None:
        out, processor = _lab_run(SensorSigns.R_SCRIPT)
        step = _depth_step(processor)
        assert step["method"] == "acausal_interpolate"
        assert "sensor_signs" in step["params"]["reason"]
        assert "speed_from_depth_m_s" not in out


# The same stable period recast in the 2026 depth format: readings every other second,
# requantized to a 1 m grid, linearly interpolated to every record, and the first 176
# records NaN (WHOI.001_20260728 starts that way). The odd-second readings, at their
# original 0.5 m resolution, are held out to score the depth.
BLANK_RECORDS = 176


@dataclasses.dataclass
class Recast:
    out: pd.DataFrame
    processor: PostFactoProcessor
    column: np.ndarray
    original: np.ndarray
    held_out: np.ndarray


@pytest.fixture(scope="module")
def recast() -> Recast:
    original = _load_stable()["Depth"].to_numpy(np.float64)
    pos = pitch_fused.raw_readings(original).pos.astype(int)
    kept, held_out = pos[::2], pos[1::2]
    column = np.interp(np.arange(len(original)), kept, np.round(original[kept]))
    column[:BLANK_RECORDS] = np.nan
    out, processor = _lab_run(SensorSigns.NEGATED, column)
    return Recast(out, processor, column, original, held_out)


class TestLab2026Format:
    def test_readings_from_slope_changes(self, recast: Recast) -> None:
        step = _depth_step(recast.processor)
        assert step["method"] == "pitch_fused" and step["status"] == "applied"
        assert step["params"]["depth_readings"] == "slope_changes"
        assert step["params"]["sensor_step_m"] == 1.0
        # One reading per kept second, less those in the NaN records.
        assert 550 < step["params"]["n_readings"] <= len(recast.held_out)

    def test_speed_and_offset(self, recast: Recast) -> None:
        result = recast.processor.depth_result
        assert result is not None and result.algorithm_used == DepthAlgorithm.PITCH_FUSED
        # As from the R-era column (0.53 m/s by least squares). On WHOI.001_20260728, with
        # every record counted as a reading, the offset drifted to thousands of degrees.
        assert 0.4 < result.params["speed_m_s_median"] < 0.7
        assert abs(result.params["pitch_offset_deg_median"]) < 5.0

    def test_depth_beats_interpolation_at_held_out_readings(self, recast: Recast) -> None:
        fused = recast.out["Depth"].to_numpy(np.float64)
        assert np.isfinite(fused).all() and (fused >= 0).all()
        interp = estimate_depth(
            DepthConfig(algorithm=DepthAlgorithm.ACAUSAL_INTERP),
            np.arange(len(recast.column)) / LAB_FREQ,
            recast.column,
            None,
            1.0,
            LAB_FREQ,
        ).depth
        truth = recast.original[recast.held_out]
        fused_rmse = _rmse(fused[recast.held_out], truth)
        # 0.37 m against 0.43 m when written.
        assert fused_rmse < _rmse(interp[recast.held_out], truth) - 0.03


# The stable period recast in the 2025 depth format: each kept (even-second) reading held
# until the next, at its 0.5 m resolution, NaN before the first (WHOI.001_20250827 and
# WHOI.006_20250828 hold each reading for 25 records at 25 Hz). The odd-second readings are
# held out.
@pytest.fixture(scope="module")
def held_recast() -> Recast:
    original = _load_stable()["Depth"].to_numpy(np.float64)
    pos = pitch_fused.raw_readings(original).pos.astype(int)
    kept, held_out = pos[::2], pos[1::2]
    last = np.searchsorted(kept, np.arange(len(original)), side="right") - 1
    column = np.where(last >= 0, original[kept][np.maximum(last, 0)], np.nan)
    out, processor = _lab_run(SensorSigns.NEGATED, column)
    return Recast(out, processor, column, original, held_out)


class TestLab2025Format:
    def test_readings_held(self, held_recast: Recast) -> None:
        step = _depth_step(held_recast.processor)
        assert step["method"] == "pitch_fused" and step["status"] == "applied"
        assert step["params"]["depth_readings"] == "held"
        assert step["params"]["sensor_step_m"] == 0.5
        # One reading per kept second.
        n_kept = len(held_recast.held_out)
        assert n_kept - 2 <= step["params"]["n_readings"] <= n_kept + 2

    def test_speed_and_offset(self, held_recast: Recast) -> None:
        result = held_recast.processor.depth_result
        assert result is not None and result.algorithm_used == DepthAlgorithm.PITCH_FUSED
        # As from the R-era column (0.53 m/s by least squares). Read as slope_changes, a held
        # column gave a 0 m sensor step and WHOI.001_20250827 a speed of 0.39 m/s.
        assert 0.4 < result.params["speed_m_s_median"] < 0.7
        assert abs(result.params["pitch_offset_deg_median"]) < 5.0

    def test_depth_beats_interpolation_at_held_out_readings(self, held_recast: Recast) -> None:
        fused = held_recast.out["Depth"].to_numpy(np.float64)
        start = int(np.flatnonzero(np.isfinite(held_recast.column))[0])
        assert np.isfinite(fused[start:]).all() and (fused[start:] >= 0).all()
        interp = estimate_depth(
            DepthConfig(algorithm=DepthAlgorithm.ACAUSAL_INTERP),
            np.arange(len(held_recast.column)) / LAB_FREQ,
            held_recast.column,
            None,
            1.0,
            LAB_FREQ,
        ).depth
        truth = held_recast.original[held_recast.held_out]
        fused_rmse = _rmse(fused[held_recast.held_out], truth)
        # 0.31 m against 0.34 m when written: a held column's smoothed staircase is close to
        # the readings already, and the held-out readings are quantized to 0.5 m.
        assert fused_rmse < _rmse(interp[held_recast.held_out], truth) - 0.02


class TestBundle:
    def test_new_columns_round_trip(self, tmp_path: Path) -> None:
        t0 = 1_700_000_000.0
        n = 40
        s = np.arange(n) / 4.0
        rows = pd.DataFrame(
            {
                "timestamp": t0 + s,
                "pseudo_x": s,
                "pseudo_y": np.zeros(n),
                "Depth": np.linspace(5.0, 9.0, n),
                "heading_degrees": np.zeros(n),
                "depth_rate_m_s": np.full(n, 0.4),
                "speed_from_depth_m_s": np.full(n, 0.55),
                "depth_sigma_m": np.full(n, 0.1),
            }
        )
        prov = Provenance(deployment_id="SYN001", sim_id="syn", run_id="r1")
        origin = GeoReference(start=GeoFix(t0, 10.0, -30.0))
        meta = write_bundle(tmp_path, rows, origin, prov, rate_hz=1.0)
        names = [c["name"] for c in meta["columns"]]
        i = names.index("depth_rate_m_s")
        assert names[i + 1 : i + 3] == ["speed_from_depth_m_s", "depth_sigma_m"]
        by_name = {c["name"]: c for c in meta["columns"]}
        assert by_name["speed_from_depth_m_s"]["unit"] == "m/s"
        assert by_name["depth_sigma_m"]["unit"] == "m"
        assert "pitch_fused" in by_name["depth_sigma_m"]["description"]
        _, cols = read_bundle(tmp_path)
        assert cols["speed_from_depth_m_s"] == pytest.approx(np.full(meta["count"], 0.55))
        assert cols["depth_sigma_m"] == pytest.approx(np.full(meta["count"], 0.1))
