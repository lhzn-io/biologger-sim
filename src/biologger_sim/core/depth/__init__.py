# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Depth estimation: one function, :func:`estimate_depth`, picks the estimator.

Each estimator lives in its own module (``r_interp`` is the R script's recipe), so a new one
sits beside it and is chosen by ``depth_estimation.algorithm`` the way ``apply_track_model``
picks a track model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
from numpy.typing import ArrayLike, NDArray

from biologger_sim.core.depth import r_interp
from biologger_sim.core.types import DepthAlgorithm, DepthConfig

# What causal_sample_hold and off do in lab mode, for the provenance depth step.
RAW_DEPTH_PARAMS: dict[str, Any] = {"source": "raw depth column", "vertical_velocity": "zero"}


@dataclass(frozen=True)
class DepthResult:
    """Per-record depth from one estimator.

    ``vertical_velocity`` is in meters per sample, as the R script writes it (kept for that
    column); ``depth_rate_m_s`` is the same rate in m/s (positive with increasing depth).
    ``speed_m_s`` and ``depth_sigma_m`` are None for estimators that do not produce them.
    """

    depth: NDArray[np.float64]
    vertical_velocity: NDArray[np.float64]
    depth_rate_m_s: NDArray[np.float64]
    algorithm_used: DepthAlgorithm
    params: dict[str, Any] = field(default_factory=dict)
    speed_m_s: NDArray[np.float64] | None = None
    depth_sigma_m: NDArray[np.float64] | None = None


def estimate_depth(
    cfg: DepthConfig,
    t: ArrayLike | None,
    depth_raw: ArrayLike,
    pitch_rad: ArrayLike | None,
    speed_prior: float | None,
    freq: float,
) -> DepthResult:
    """Depth for every record, by ``cfg.algorithm``.

    ``depth_raw`` is the depth column per record (NaN where the tag logged none), ``t`` the
    record times (s), ``pitch_rad`` the pitch per record and ``speed_prior`` a through-water
    speed (m/s); ``freq`` is the record rate (Hz). The R recipe uses only ``depth_raw`` and
    ``freq``. ``causal_sample_hold`` and ``off`` return the raw depth with zero vertical
    velocity, as lab mode has always written them.
    """
    del t, pitch_rad, speed_prior  # for estimators that fuse pitch and speed
    algorithm = DepthAlgorithm(cfg.algorithm)
    params: dict[str, Any]
    if algorithm == DepthAlgorithm.ACAUSAL_INTERP:
        depth, vertical_velocity = r_interp.interpolate(depth_raw, freq)
        params = r_interp.params(freq)
    elif algorithm in (DepthAlgorithm.CAUSAL_SAMPLE_HOLD, DepthAlgorithm.OFF):
        depth = np.array(depth_raw, dtype=np.float64)
        vertical_velocity = np.zeros_like(depth)
        params = dict(RAW_DEPTH_PARAMS)
    else:  # pragma: no cover - every DepthAlgorithm is handled above
        raise ValueError(f"unknown depth algorithm {algorithm!r}")
    return DepthResult(
        depth=depth,
        vertical_velocity=vertical_velocity,
        depth_rate_m_s=vertical_velocity * freq,
        algorithm_used=algorithm,
        params=params,
    )


__all__ = ["RAW_DEPTH_PARAMS", "DepthResult", "estimate_depth"]
