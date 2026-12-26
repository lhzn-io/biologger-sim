# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""acausal_interpolate across a recording gap: each continuous stretch is estimated alone.

The synthetic record is a tag that logs depth once a second in 16 Hz records, stops for 30
minutes and resumes at another depth, as 19A0564_20250723 does.
"""

import warnings

import numpy as np
import pytest

from biologger_sim.core.depth import DepthResult, estimate_depth, r_interp
from biologger_sim.core.types import DepthAlgorithm, DepthConfig, EntityConfig

FREQ = 16
STRETCH_S = 60
GAP_S = 1800.0
BEFORE_M, AFTER_M = 10.0, 60.0
N = STRETCH_S * FREQ  # records per stretch


def _record(gap_s: float = GAP_S) -> tuple[np.ndarray, np.ndarray]:
    """Times and depth: 10 m for a minute, a gap, then 60 m for a minute."""
    t = np.arange(2 * N) / FREQ
    t[N:] += gap_s
    depth = np.full(2 * N, np.nan)
    depth[::FREQ] = BEFORE_M
    depth[N::FREQ] = AFTER_M
    return t, depth


def _estimate(t: np.ndarray | None, depth: np.ndarray, split: bool = True) -> DepthResult:
    cfg = DepthConfig(algorithm=DepthAlgorithm.ACAUSAL_INTERP, split_at_gaps=split)
    return estimate_depth(cfg, t, depth, None, None, FREQ)


def _entity(**fields: object) -> EntityConfig:
    return EntityConfig.model_validate({"sim_id": "tag", "input_file": "tag.csv", **fields})


def test_no_sample_uses_readings_from_across_the_gap() -> None:
    r = _estimate(*_record())
    np.testing.assert_allclose(r.depth[:N], BEFORE_M, rtol=0, atol=1e-9)
    np.testing.assert_allclose(r.depth[N:], AFTER_M, rtol=0, atol=1e-9)
    # The change of depth over the gap is not a climb or a dive in either stretch.
    np.testing.assert_allclose(r.vertical_velocity, 0.0, rtol=0, atol=1e-9)
    np.testing.assert_allclose(r.depth_rate_m_s, 0.0, rtol=0, atol=1e-9)


def test_each_stretch_equals_the_recipe_run_on_it_alone() -> None:
    t, depth = _record()
    rng = np.random.default_rng(0)
    depth[::FREQ] += rng.normal(0, 2, 2 * STRETCH_S)
    r = _estimate(t, depth)
    for part in (slice(0, N), slice(N, 2 * N)):
        d, v = r_interp.interpolate(depth[part], FREQ)
        np.testing.assert_array_equal(r.depth[part], d)
        np.testing.assert_array_equal(r.vertical_velocity[part], v)


def test_params_record_the_split() -> None:
    r = _estimate(*_record())
    assert r.params["gap_threshold_s"] == r_interp.GAP_S
    assert r.params["stretches"] == 2


@pytest.mark.parametrize("gap_s", [0.0, 0.5])
def test_a_record_without_a_gap_is_unchanged(gap_s: float) -> None:
    t, depth = _record(gap_s)
    r = _estimate(t, depth)
    d, v = r_interp.interpolate(depth, FREQ)
    np.testing.assert_array_equal(r.depth, d)
    np.testing.assert_array_equal(r.vertical_velocity, v)
    assert r.params == r_interp.params(FREQ)


def test_strict_r_parity_keeps_the_r_recipe_across_the_gap() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # the default is reset without a warning
        entity = _entity(
            strict_r_parity=True, depth_estimation={"algorithm": "acausal_interpolate"}
        )
    assert entity.depth_estimation.split_at_gaps is False
    t, depth = _record()
    r = estimate_depth(entity.depth_estimation, t, depth, None, None, FREQ)
    d, v = r_interp.interpolate(depth, FREQ)
    np.testing.assert_array_equal(r.depth, d)
    np.testing.assert_array_equal(r.vertical_velocity, v)
    assert r.params == r_interp.params(FREQ)


def test_the_pitch_fused_fallback_splits_too() -> None:
    t, depth = _record()
    cfg = DepthConfig(algorithm=DepthAlgorithm.PITCH_FUSED)
    r = estimate_depth(cfg, t, depth, None, None, FREQ)
    assert r.algorithm_used == DepthAlgorithm.ACAUSAL_INTERP
    assert r.params["fallback_from"] == "pitch_fused" and r.params["stretches"] == 2
    np.testing.assert_allclose(r.depth[N:], AFTER_M, rtol=0, atol=1e-9)


def test_a_stretch_without_readings_is_nan() -> None:
    t, depth = _record()
    depth[N:] = np.nan
    r = _estimate(t, depth)
    np.testing.assert_allclose(r.depth[:N], BEFORE_M, rtol=0, atol=1e-9)
    assert np.isnan(r.depth[N:]).all() and np.isnan(r.vertical_velocity[N:]).all()


class TestStretchStarts:
    def test_threshold_is_1_s_at_tag_rates(self) -> None:
        t = np.arange(10) / FREQ
        t[4:] += 1.0  # a step of 1.06 s
        t[8:] += 0.9  # a step of 0.96 s
        assert r_interp.gap_threshold_s(FREQ) == 1.0
        assert r_interp.stretch_starts(t, 10, FREQ).tolist() == [0, 4]

    def test_slow_records_are_not_all_gaps(self) -> None:
        t = np.arange(10) * 5.0  # a record every 5 s
        t[6:] += 60.0
        assert r_interp.stretch_starts(t, 10, 0.2).tolist() == [0, 6]

    @pytest.mark.parametrize("t", [None, np.arange(3.0)])
    def test_without_a_time_per_record_there_is_one_stretch(self, t: np.ndarray | None) -> None:
        assert r_interp.stretch_starts(t, 10, FREQ).tolist() == [0]
