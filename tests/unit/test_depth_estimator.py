# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""core.depth: the R recipe moved out of lab mode unchanged, and the estimator dispatch.

``tests/data/golden_r_depth.npz`` holds lab mode's ``Depth`` and ``vertical_velocity`` for the
RED001 R baseline window (strict_r_parity), written from main at fcac794 before the depth code
moved into ``core.depth.r_interp``. The arrays must match it within GOLDEN_ATOL: the same code
gives bit-identical arrays on one machine, but ``np.convolve`` rounds the last bits
differently on other CPUs (SIMD dispatch), as on the CI runner.
"""

import dataclasses
import warnings
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd
import pytest

from biologger_sim.core import provenance
from biologger_sim.core.depth import DepthResult, estimate_depth
from biologger_sim.core.types import DepthAlgorithm, DepthConfig, EntityConfig
from biologger_sim.io.data_loader import load_and_filter_data
from biologger_sim.processors.lab import PostFactoProcessor

DATA = Path(__file__).resolve().parents[1] / "data"
GOLDEN = DATA / "golden_r_depth.npz"
# Depth in meters, vertical_velocity in meters per sample; float64 rounding of an
# 80-sample running mean of depths near 40 m is about 1e-14.
GOLDEN_ATOL = 1e-12
STABLE_CSV = DATA / "stable_period" / "RED001_20220812_19A0564_stable_period.csv"
FREQ = 16


def _strict_entity() -> EntityConfig:
    # As tests/integration/test_lab_baseline.py: non-R dead-reckoning settings that the
    # strict_r_parity profile puts back, with depth left at its default for the profile to set.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        return EntityConfig.model_validate(
            {
                "sim_id": "RED001_20220812",
                "input_file": "x.csv",
                "strict_r_parity": True,
                "dead_reckoning": {"pitch_projection": True, "constant_speed_m_s": 0.7},
            }
        )


def _run(depth_cfg: DepthConfig) -> tuple[pd.DataFrame, PostFactoProcessor]:
    """Both lab passes over the RED001 baseline window, as test_lab_baseline._run does."""
    if not STABLE_CSV.exists():
        pytest.skip(f"Input file not found: {STABLE_CSV}")
    entity = _strict_entity()
    df = load_and_filter_data(STABLE_CSV, DATA / "biologger_meta.csv", "RED001_20220812")
    processor = PostFactoProcessor(
        filt_len=48,
        freq=FREQ,
        r_exact_mode=True,
        compute_attachment_angles=True,
        compute_mag_offsets=True,
        debug_level=0,
        depth_cfg=depth_cfg,
        clock_source=entity.clock_source,
        dr_cfg=entity.dead_reckoning,
    )
    records = df.to_dict("records")
    for record in records:
        processor.process(cast(dict[str, Any], record))
    processor.calibrate_from_batch_data()
    processor.reset()
    out = pd.DataFrame([processor.process(cast(dict[str, Any], r)) for r in records])
    return out, processor


@pytest.fixture(scope="module")
def strict_run() -> tuple[pd.DataFrame, PostFactoProcessor]:
    return _run(_strict_entity().depth_estimation)


class TestGolden:
    def test_lab_output_equals_golden(
        self, strict_run: tuple[pd.DataFrame, PostFactoProcessor]
    ) -> None:
        out, _ = strict_run
        golden = np.load(GOLDEN)
        for col in ("Depth", "vertical_velocity"):
            np.testing.assert_allclose(
                out[col].to_numpy(np.float64), golden[col], rtol=0, atol=GOLDEN_ATOL, err_msg=col
            )

    def test_depth_rate_is_vertical_velocity_per_second(
        self, strict_run: tuple[pd.DataFrame, PostFactoProcessor]
    ) -> None:
        out, _ = strict_run
        assert np.array_equal(
            out["depth_rate_m_s"].to_numpy(np.float64),
            out["vertical_velocity"].to_numpy(np.float64) * FREQ,
        )

    def test_provenance_records_the_r_recipe(
        self, strict_run: tuple[pd.DataFrame, PostFactoProcessor]
    ) -> None:
        _, processor = strict_run
        record = processor.provenance_record()
        provenance.validate(record["pipeline"], record["metrics"])
        step = next(s for s in record["pipeline"] if s["step"] == "depth")
        assert step["method"] == "acausal_interpolate" and step["status"] == "applied"
        assert step["params"]["depth_window_samples"] == 5 * FREQ
        assert step["params"]["vertical_velocity_unit"] == "m/sample"


class TestLabWithoutInterpolation:
    @pytest.mark.parametrize("algorithm", [DepthAlgorithm.OFF, DepthAlgorithm.CAUSAL_SAMPLE_HOLD])
    def test_raw_depth_and_no_rate(self, algorithm: DepthAlgorithm) -> None:
        out, processor = _run(DepthConfig(algorithm=algorithm))
        assert processor.depth_result is None
        assert "depth_rate_m_s" not in out
        assert (out["vertical_velocity"] == 0.0).all()
        golden = np.load(GOLDEN)
        # The raw depth column, not the smoothed series.
        assert not np.array_equal(out["Depth"].to_numpy(np.float64), golden["Depth"])
        step = next(s for s in processor.provenance_record()["pipeline"] if s["step"] == "depth")
        assert step["method"] == algorithm.value and step["status"] == "applied"


# A 1 Hz depth series at 16 Hz: logged readings every 16 records, NaN between.
def _sparse_depth(n_readings: int = 12) -> np.ndarray:
    depth = np.full(n_readings * FREQ, np.nan)
    depth[::FREQ] = np.linspace(10.0, 21.0, n_readings)
    return depth


class TestDispatch:
    def test_acausal_interpolate_is_the_r_recipe(self) -> None:
        raw = _sparse_depth()
        r = estimate_depth(
            DepthConfig(algorithm=DepthAlgorithm.ACAUSAL_INTERP), None, raw, None, None, FREQ
        )
        assert r.algorithm_used == DepthAlgorithm.ACAUSAL_INTERP
        assert not np.isnan(r.depth).any() and r.depth.shape == raw.shape
        # Readings 1 m apart, 16 records apart: away from the edges the smoothed descent is
        # linear, so the rate is 1/16 m per record, 1 m/s.
        mid = slice(3 * FREQ, 8 * FREQ)
        assert r.vertical_velocity[mid] == pytest.approx(1.0 / FREQ)
        assert r.depth_rate_m_s[mid] == pytest.approx(1.0)
        assert np.array_equal(r.depth_rate_m_s, r.vertical_velocity * FREQ)
        assert r.params["depth_window_samples"] == 5 * FREQ
        assert r.speed_m_s is None and r.depth_sigma_m is None
        assert np.isnan(raw[1:FREQ]).all()  # the input is not filled in place

    @pytest.mark.parametrize("algorithm", [DepthAlgorithm.OFF, DepthAlgorithm.CAUSAL_SAMPLE_HOLD])
    def test_raw_branches(self, algorithm: DepthAlgorithm) -> None:
        raw = _sparse_depth()
        r = estimate_depth(DepthConfig(algorithm=algorithm), None, raw, None, None, FREQ)
        assert r.algorithm_used == algorithm
        np.testing.assert_array_equal(r.depth, raw)  # NaN where nothing was logged
        assert not np.shares_memory(r.depth, raw)
        assert (r.vertical_velocity == 0.0).all() and (r.depth_rate_m_s == 0.0).all()
        assert r.params == {"source": "raw depth column", "vertical_velocity": "zero"}

    def test_every_algorithm_has_a_method_version(self) -> None:
        for algorithm in DepthAlgorithm:
            assert algorithm.value in provenance.METHOD_VERSIONS

    def test_result_is_frozen(self) -> None:
        r = estimate_depth(DepthConfig(), None, [1.0, 2.0], None, None, FREQ)
        assert isinstance(r, DepthResult)
        with pytest.raises(dataclasses.FrozenInstanceError):
            r.depth = np.zeros(2)  # type: ignore[misc]
