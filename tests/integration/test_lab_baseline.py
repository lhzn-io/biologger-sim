# Copyright (c) 2025-2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Lab Mode against the R scripts' output on RED001's stable period (19,202 records at 16 Hz).

The processor takes its settings from an entity with ``strict_r_parity: true`` whose
dead-reckoning settings differ from the R script's (pitch projection on, 0.7 m/s), so the test
checks the port and the profile together: the profile must put the R settings back.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd
import pytest

from biologger_sim.core.types import EntityConfig
from biologger_sim.io.data_loader import load_and_filter_data
from biologger_sim.processors.lab import PostFactoProcessor

# Dead-reckoning settings the R script does not use; strict_r_parity must override both.
NON_R_DEAD_RECKONING = {"pitch_projection": True, "constant_speed_m_s": 0.7}
# Rows skipped at the start (filter warmup).
WARMUP = 50


def _entity(strict: bool) -> EntityConfig:
    return EntityConfig.model_validate(
        {
            "sim_id": "RED001_20220812",
            "input_file": "x.csv",
            "strict_r_parity": strict,
            "dead_reckoning": NON_R_DEAD_RECKONING,
        }
    )


def _strict_entity() -> EntityConfig:
    with pytest.warns(UserWarning, match="pitch_projection"):
        return _entity(strict=True)


def _input(stable_period_path: Path, metadata_path: Path) -> pd.DataFrame:
    input_csv = stable_period_path / "RED001_20220812_19A0564_stable_period.csv"
    if not input_csv.exists():
        pytest.skip(f"Input file not found: {input_csv}")
    return load_and_filter_data(input_csv, metadata_path, "RED001_20220812")


def _run(input_df: pd.DataFrame, entity: EntityConfig) -> pd.DataFrame:
    """Both passes of the post-facto processor (batch calibration, then output)."""
    processor = PostFactoProcessor(
        filt_len=48,  # Standard 3s @ 16Hz
        freq=16,
        r_exact_mode=True,
        compute_attachment_angles=True,
        compute_mag_offsets=True,
        debug_level=0,
        depth_cfg=entity.depth_estimation,
        clock_source=entity.clock_source,
        dr_cfg=entity.dead_reckoning,
    )
    records = input_df.to_dict("records")
    for record in records:
        processor.process(cast(dict[str, Any], record))
    processor.calibrate_from_batch_data()
    processor.reset()
    return pd.DataFrame([processor.process(cast(dict[str, Any], r)) for r in records])


def _assert_depth_close(
    result_df: pd.DataFrame,
    r_df: pd.DataFrame,
    assert_series_close: Callable[..., None],
) -> None:
    """Depth and vertical velocity where R has them (its smoothing leaves the ends empty)."""
    for col, tol in (("Depth", 0.05), ("vertical_velocity", 0.002)):
        r_col = r_df[col].iloc[WARMUP:]
        rows = r_col.notna()
        assert rows.sum() > 19_000, col
        assert_series_close(result_df[col].iloc[WARMUP:][rows], r_col[rows], abs_tol=tol, name=col)


@pytest.mark.slow
@pytest.mark.requires_baseline
def test_lab_pipeline_vs_r_baseline(
    stable_period_path: Path,
    metadata_path: Path,
    load_stable_period_r_diagnostic: pd.DataFrame,
    assert_series_close: Callable[..., None],
) -> None:
    r_df = load_stable_period_r_diagnostic
    result_df = _run(_input(stable_period_path, metadata_path), _strict_entity())
    s = WARMUP

    assert_series_close(
        result_df["pitch_degrees"].iloc[s:],
        r_df["pitch_degrees"].iloc[s:],
        abs_tol=0.1,
        name="Pitch",
    )
    assert_series_close(
        result_df["roll_degrees"].iloc[s:],
        r_df["roll_degrees"].iloc[s:],
        abs_tol=0.1,
        name="Roll",
    )
    assert_series_close(
        result_df["X_Static"].iloc[s:], r_df["X_Static"].iloc[s:], abs_tol=0.05, name="X_Static"
    )
    assert_series_close(
        result_df["ODBA"].iloc[s:], r_df["ODBA"].iloc[s:], abs_tol=0.05, name="ODBA"
    )

    # Heading, compared the short way round (measured agreement about 1e-10 degrees).
    turn = (result_df["heading_degrees"] - r_df["heading_degrees"]).iloc[s:]
    turn = (turn + 180.0) % 360.0 - 180.0
    assert np.nanmax(np.abs(turn.to_numpy(float))) < 1e-6

    # The dead-reckoned track, pseudo_x north and pseudo_y east in meters from the start
    # (measured agreement about 1e-10 m over the 401 m north, 173 m east the record covers).
    for col in ("pseudo_x", "pseudo_y"):
        assert_series_close(result_df[col].iloc[s:], r_df[col].iloc[s:], abs_tol=1e-3, name=col)

    _assert_depth_close(result_df, r_df, assert_series_close)


@pytest.mark.slow
@pytest.mark.requires_baseline
def test_track_departs_from_r_without_the_profile(
    stable_period_path: Path,
    metadata_path: Path,
    load_stable_period_r_diagnostic: pd.DataFrame,
) -> None:
    """The same settings without strict_r_parity move the track, so the check above sees it."""
    r_df = load_stable_period_r_diagnostic
    result_df = _run(_input(stable_period_path, metadata_path), _entity(strict=False))
    miss = np.hypot(
        result_df["pseudo_x"].iloc[-1] - r_df["pseudo_x"].iloc[-1],
        result_df["pseudo_y"].iloc[-1] - r_df["pseudo_y"].iloc[-1],
    )
    assert miss > 10.0


@pytest.mark.slow
@pytest.mark.requires_baseline
def test_vertical_velocity_without_temperature(
    stable_period_path: Path,
    metadata_path: Path,
    load_stable_period_r_diagnostic: pd.DataFrame,
    assert_series_close: Callable[..., None],
) -> None:
    """An export without a temperature column still gets depth and vertical velocity."""
    input_df = _input(stable_period_path, metadata_path).drop(columns=["External Temperature"])
    result_df = _run(input_df, _strict_entity())
    assert "temperature_c" not in result_df or result_df["temperature_c"].isna().all()
    _assert_depth_close(result_df, load_stable_period_r_diagnostic, assert_series_close)
