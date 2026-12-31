# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Depth estimation: one function, :func:`estimate_depth`, picks the estimator.

Each estimator lives in its own module (``r_interp`` is the R script's recipe,
``pitch_fused`` the filter that predicts depth from swim speed and pitch), chosen by
``depth_estimation.algorithm`` the way ``apply_track_model`` picks a track model.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from numpy.typing import ArrayLike, NDArray

from biologger_sim.core.depth import pitch_fused, r_interp
from biologger_sim.core.types import DepthAlgorithm, DepthConfig, DepthReadings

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
    ``freq``; with ``cfg.split_at_gaps`` it runs on each continuous stretch of ``t`` alone.
    ``causal_sample_hold`` and ``off`` return the raw depth with zero vertical
    velocity, as lab mode has always written them. ``pitch_fused`` falls back to the R recipe
    when it has no pitch for every record, no speed prior, fewer than two readings, a pitch
    whose sign disagrees with the depth change, or a median pitch offset beyond
    ``pitch_fused.MAX_PITCH_OFFSET_DEG``; the result then names ``acausal_interpolate``,
    its params give the reason and a warning is logged.
    """
    algorithm = DepthAlgorithm(cfg.algorithm)
    params: dict[str, Any]
    if algorithm == DepthAlgorithm.PITCH_FUSED:
        fused, reason = _pitch_fused(cfg, t, depth_raw, pitch_rad, speed_prior, freq)
        if fused is not None:
            return DepthResult(
                depth=fused.depth,
                # The R column is in meters per record.
                vertical_velocity=fused.depth_rate_m_s / freq,
                depth_rate_m_s=fused.depth_rate_m_s,
                algorithm_used=algorithm,
                params=fused.params,
                speed_m_s=fused.speed_m_s,
                depth_sigma_m=fused.depth_sigma_m,
            )
        logging.getLogger(__name__).warning(
            "pitch_fused depth fell back to acausal_interpolate: %s", reason
        )
        algorithm = DepthAlgorithm.ACAUSAL_INTERP
        depth, vertical_velocity, params = _interpolated(cfg, t, depth_raw, freq)
        params.update(fallback_from="pitch_fused", reason=reason)
    elif algorithm == DepthAlgorithm.ACAUSAL_INTERP:
        depth, vertical_velocity, params = _interpolated(cfg, t, depth_raw, freq)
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


def _interpolated(
    cfg: DepthConfig, t: ArrayLike | None, depth_raw: ArrayLike, freq: float
) -> tuple[NDArray[np.float64], NDArray[np.float64], dict[str, Any]]:
    """The R recipe's depth, vertical velocity and params, split at recording gaps if set.

    The params name the split only when there was one, since it changes nothing otherwise.
    """
    params = r_interp.params(freq)
    if not cfg.split_at_gaps:
        return (*r_interp.interpolate(depth_raw, freq), params)
    starts = r_interp.stretch_starts(t, np.size(depth_raw), freq)
    if len(starts) > 1:
        params.update(gap_threshold_s=r_interp.gap_threshold_s(freq), stretches=len(starts))
    return (*r_interp.interpolate_stretches(depth_raw, freq, starts), params)


def _pitch_fused(
    cfg: DepthConfig,
    t: ArrayLike | None,
    depth_raw: ArrayLike,
    pitch_rad: ArrayLike | None,
    speed_prior: float | None,
    freq: float,
) -> tuple[pitch_fused.FusedDepth | None, str]:
    """The fused estimate, or None and the reason the inputs cannot support it."""
    depth = np.asarray(depth_raw, dtype=np.float64)
    if pitch_rad is None:
        return None, "no pitch"
    pitch = np.asarray(pitch_rad, dtype=np.float64)
    if len(pitch) != len(depth) or not np.isfinite(pitch).any():
        return None, "no pitch for the records"
    pf = cfg.pitch_fused
    prior = pf.speed_prior_m_s if pf.speed_prior_m_s is not None else speed_prior
    if prior is None or not prior > 0:
        return None, "no speed prior"
    readings = pitch_fused.find_readings(depth, pf.depth_readings, freq)
    if len(readings.value) < 2:
        return None, f"{len(readings.value)} depth readings"
    if readings.source == DepthReadings.SLOPE_CHANGES.value and not readings.step_m > 0:
        return None, (
            "slope_changes found no sensor step; a column held between readings needs "
            "depth_readings: held"
        )
    times = pitch_fused.record_times(t, len(depth), freq)
    corr = pitch_fused.pitch_depth_corr(readings, pitch, times)
    if corr < pitch_fused.MIN_PITCH_DEPTH_CORR:
        return None, (
            f"depth change follows +sin(pitch) (correlation {corr:+.2f} with -sin(pitch)); "
            "check calibration.sensor_signs and mount_yaw_deg"
        )
    fused = pitch_fused.estimate(pf, t, depth, pitch, prior, freq, readings, corr)
    offset = fused.params["pitch_offset_deg_median"]
    if not abs(offset) <= pitch_fused.MAX_PITCH_OFFSET_DEG:
        return None, (
            f"median pitch offset {offset:+.1f} deg is beyond "
            f"{pitch_fused.MAX_PITCH_OFFSET_DEG:.0f} deg; the motion model does not fit the "
            "readings"
        )
    return fused, ""


__all__ = ["RAW_DEPTH_PARAMS", "DepthResult", "estimate_depth"]
