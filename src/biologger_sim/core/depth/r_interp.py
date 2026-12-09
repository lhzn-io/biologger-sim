# Copyright (c) 2025-2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""The R script's depth recipe (``acausal_interpolate``), as lab mode has always run it.

Moved from ``PostFactoProcessor._process_batch_data`` without changes; strict R parity relies on
its output matching the golden arrays to 1e-12 m, so any change here also bumps
``METHOD_VERSIONS["acausal_interpolate"]``.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from numpy.typing import ArrayLike, NDArray

# R: stats::filter(dat$Depth, filter = rep(1, freq * 5) / (freq * 5))
DEPTH_WINDOW_S = 5
# R: stats::filter(dat$vertical_velocity, filter = rep(1, 5) / 5), in samples, not seconds.
VERTICAL_VELOCITY_WINDOW_SAMPLES = 5


def params(freq: float) -> dict[str, Any]:
    """What :func:`interpolate` does at ``freq``, for the provenance ``depth`` step."""
    return {
        "fill": "linear over the sample index",
        "depth_window_s": DEPTH_WINDOW_S,
        "depth_window_samples": int(freq * DEPTH_WINDOW_S),
        "vertical_velocity_window_samples": VERTICAL_VELOCITY_WINDOW_SAMPLES,
        "vertical_velocity_unit": "m/sample",
        "edges": "edge-padded",
    }


def interpolate(
    depth_raw: ArrayLike, freq: float
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Depth (m) and vertical velocity (m per sample) from the depth column of every record.

    Readings missing between logged values (tags log depth at 1 Hz or slower) are filled by
    linear interpolation over the sample index, then depth gets a 5 s running mean. Vertical
    velocity is the first difference of that depth (0 for the first record) with a 5-sample
    running mean. Both running means pad the ends with the edge value, where R leaves NA.
    """
    depth_arr = np.array(depth_raw)
    # Interpolate NaNs if present (acausal/batch interpolation)
    nans = np.isnan(depth_arr)
    if np.any(nans):
        # Create x-axis indices
        x = np.arange(len(depth_arr))
        # Interpolate nans using valid data points
        # Note: This handles gaps in the 1Hz/0.2Hz depth data
        depth_arr[nans] = np.interp(x[nans], x[~nans], depth_arr[~nans])

    # Apply 5-second moving average smoothing (R-compatible)
    # R: stats::filter(dat$Depth, filter=rep(1,freq * 5) / (freq * 5))
    window_size = int(freq * DEPTH_WINDOW_S)
    if len(depth_arr) >= window_size:
        kernel = np.ones(window_size) / window_size
        # R's stats::filter produces NAs at ends. We prefer valid values, so the series is
        # padded with its edge values and convolved in 'valid' mode.
        pad_width = window_size // 2
        depth_padded = np.pad(depth_arr, pad_width, mode="edge")
        depth_smoothed = np.convolve(depth_padded, kernel, mode="valid")

        # Len(padded) = N + 2*(W//2), so Len(valid) = N + 2*(W//2) - W + 1: N + 1 for an even
        # window (80 at 16 Hz). The extra last sample is dropped.
        if len(depth_smoothed) > len(depth_arr):
            depth_smoothed = depth_smoothed[: len(depth_arr)]

        depth_arr = depth_smoothed

    # Calculate vertical velocity (R-style: diff of depth)
    # dat$vertical_velocity <- c(0, diff(dat$Depth))
    # dat$vertical_velocity <- c(stats::filter(dat$vertical_velocity,
    #                                          filter = rep(1,5) / 5))

    # 1. Calculate diff (prepend 0 to maintain length)
    vert_vel = np.diff(depth_arr, prepend=depth_arr[0])

    # 2. Smooth
    # R code uses `rep(1,5)/5` which is explicitly 5 samples, despite comments in R code
    # mentioning "5 second running mean". We stick to the code implementation (5 samples)
    # rather than the comment intent (5 seconds) to ensure exact output matching.
    vv_window_size = VERTICAL_VELOCITY_WINDOW_SAMPLES
    if len(vert_vel) >= vv_window_size:
        vv_kernel = np.ones(vv_window_size) / vv_window_size
        vv_pad_width = vv_window_size // 2
        vv_padded = np.pad(vert_vel, vv_pad_width, mode="edge")
        vv_smoothed = np.convolve(vv_padded, vv_kernel, mode="valid")

        if len(vv_smoothed) > len(vert_vel):
            vv_smoothed = vv_smoothed[: len(vert_vel)]

        vert_vel = vv_smoothed

    return depth_arr, vert_vel
