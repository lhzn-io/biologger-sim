# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Depth from the animal's motion, corrected by the depth sensor's readings (``pitch_fused``).

The pressure sensor on these tags reads about once a second, in steps as coarse as 1 m, so
depth from the readings alone lags a dive by seconds. Here an extended Kalman filter predicts
depth from swim speed and pitch at the record rate and corrects it at each reading; a
Rauch-Tung-Striebel (RTS) pass then smooths it backward, since Lab Mode has the whole record.

State ``x = (d, s, b)``: depth (m, positive down), swim speed along the body axis (m/s) and a
pitch offset (rad) that absorbs the tag's mounting error and the angle of attack. Over a step
of ``dt`` s with mean pitch ``theta`` (nose up positive, so a dive has ``theta < 0``):

- ``d <- d - s * sin(theta + b) * dt``
- ``s <- s_prior + (s - s_prior) * exp(-dt / tau_s)`` (the speed relaxes toward the prior,
  so it stays defined while the animal swims level and its speed cannot be observed)
- ``b <- b``

with white process noise of ``q_depth_m``, ``q_speed_m_s`` and ``q_pitch_offset_deg`` per
square-root second on each. A reading ``z`` of depth has variance ``step^2 / 12 +
sigma_sensor^2``, where ``step`` is the sensor's quantum measured from the readings. A reading
of 0 m (the tag at the surface) only says the animal is between 0 m and ``step``: it is
skipped while the prediction lies there and otherwise read as ``step / 2``. Depth is kept at
0 m or deeper.

The filter steps every ``step_s`` seconds (a whole number of records), storing 72 bytes of
filtered state per step for the backward pass; within a step, depth follows each record's
pitch at the step's speed and offset, plus a linear term that meets the smoothed state at
both ends. The forward and backward loops are compiled with numba.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass
from typing import Any

import numpy as np
from numba import njit
from numpy.typing import ArrayLike, NDArray

from biologger_sim.core.types import DepthReadings, DepthSmoother, PitchFusedConfig

# A time step longer than this is a gap in the records: no motion is integrated across it.
GAP_S = 1.0
# Second-difference threshold (m) that marks a slope break in a linearly interpolated series.
SLOPE_BREAK_TOL_M = 0.004
# The smallest swim speed the filter keeps (m/s); the motion model needs s > 0.
MIN_SPEED_M_S = 0.05
# Readings at or below this depth (m) are surface readings when surface_censor is on.
SURFACE_READING_M = 1e-6
# Below this correlation of the readings' depth rate with -sin(pitch), the pitch has the
# opposite sign to the depth change (a wrong sensor_signs or mount_yaw_deg) and the filter
# is not run.
MIN_PITCH_DEPTH_CORR = -0.2
# auto takes the column as raw readings when at most this share of its records hold a value;
# a denser column is held or interpolated between readings, whatever few NaN it has.
RAW_MAX_FILLED_SHARE = 0.5
# A dense column whose value changes, at the median, only every this many records or more
# holds each reading until the next (sample-and-hold, as the 2025 swordfish exports); one
# changing more often is interpolated between readings.
HELD_MIN_RUN_RECORDS = 3
# A held column's runs: a run length found in fewer than this share of them is a stray (such
# as a run cut by a NaN record), and the reading interval must divide at least HELD_FIT_SHARE
# of them.
HELD_INTERVAL_SHARE = 0.01
HELD_FIT_SHARE = 0.9
# A median pitch offset (deg) beyond this means the motion model does not fit the readings,
# and the filter's result is not used.
MAX_PITCH_OFFSET_DEG = 20.0
# The window (s) over which that depth rate is measured: long enough that one sensor step is
# small against the depth change.
CORR_WINDOW_S = 10.0
# Records projected from the smoothed steps at a time (bounds the temporaries' memory).
RECORD_CHUNK = 1 << 20
# Initial standard deviations of speed (m/s) and pitch offset (deg).
SPEED_SIGMA0_M_S = 0.5
PITCH_OFFSET_SIGMA0_DEG = 5.0


@dataclass(frozen=True)
class Readings:
    """Depth readings recovered from a depth column.

    ``pos`` is each reading's position in records (fractional between two records), ``value``
    its depth (m). ``step_m`` is the sensor's quantum and ``source`` says how they were found.
    """

    pos: NDArray[np.float64]
    value: NDArray[np.float64]
    step_m: float
    source: str


@dataclass(frozen=True)
class FusedDepth:
    """Per-record output of :func:`estimate`."""

    depth: NDArray[np.float64]
    depth_rate_m_s: NDArray[np.float64]
    speed_m_s: NDArray[np.float64]
    depth_sigma_m: NDArray[np.float64]
    params: dict[str, Any]


def _quantum(values: NDArray[np.float64]) -> float:
    """The sensor's step (m): the 10th percentile of the nonzero changes between readings."""
    changes = np.abs(np.diff(values))
    changes = changes[changes > 1e-6]
    if len(changes) == 0:
        return 0.0
    return float(np.percentile(changes, 10))


def raw_readings(depth: ArrayLike) -> Readings:
    """Records that hold a reading, where the depth column is NaN between readings."""
    d = np.asarray(depth, dtype=np.float64)
    idx = np.flatnonzero(np.isfinite(d))
    value = d[idx]
    return Readings(idx.astype(np.float64), value, _quantum(value), DepthReadings.RAW.value)


def slope_change_readings(
    depth: ArrayLike, freq: float, tol_m: float = SLOPE_BREAK_TOL_M
) -> Readings:
    """Readings recovered from a depth column linearly interpolated between them.

    A reading sits where the incoming and outgoing ramps meet; it rarely falls on a record, so
    the reading is the intersection of the two ramps, taken from the two records on each side
    of the slope break. A straight run longer than 1.5 reading intervals (a level stretch, or a
    steady climb or descent) holds readings that make no break, so it gets one reading per
    interval along its line. Breaks fall on a subset of the readings, so the interval is the
    10th percentile of the break spacings; with fewer than 10 breaks it is 1 s (``freq``
    records). NaN records are bridged linearly for the search (held at the ends), and no
    reading is kept on a NaN record.
    """
    d = np.asarray(depth, dtype=np.float64)
    n = len(d)
    empty = np.zeros(0)
    missing = np.isnan(d)
    if n < 5 or (~missing).sum() < 2:
        return Readings(empty, empty, 0.0, DepthReadings.SLOPE_CHANGES.value)
    if missing.any():
        idx = np.arange(n)
        d = np.where(missing, np.interp(idx, idx[~missing], d[~missing]), d)
    k = np.flatnonzero(np.abs(np.diff(d, 2)) > tol_m) + 1
    k = k[np.diff(k, prepend=-10) > 2]  # one break per reading; a reading between records
    k = k[(k >= 2) & (k <= n - 3)]  # makes a pair
    s_in = d[k - 1] - d[k - 2]
    s_out = d[k + 2] - d[k + 1]
    ds = s_in - s_out
    ok = np.abs(ds) > 1e-9
    k, s_in, s_out, ds = k[ok], s_in[ok], s_out[ok], ds[ok]
    # d[k-1] + s_in * x = d[k+1] + s_out * (x - 2), x in records from k - 1.
    x = (d[k + 1] - d[k - 1] - 2 * s_out) / ds
    inside = (x >= 0) & (x <= 2)
    pos = (k - 1 + x)[inside]
    value = (d[k - 1] + s_in * x)[inside]
    step = _quantum(value)
    # The first and last records are readings too, or lie on the ramp from one.
    pos = np.concatenate([[0.0], pos, [n - 1.0]])
    value = np.concatenate([[d[0]], value, [d[-1]]])
    if len(pos) >= 2:
        spacing = np.diff(pos[1:-1])
        interval = float(np.percentile(spacing, 10)) if len(spacing) >= 10 else float(freq)
        interval = max(interval, 1.0)
        fill_pos = []
        for a, b in itertools.pairwise(pos):
            if b - a > 1.5 * interval:
                fill_pos.append(np.arange(a + interval, b - 0.5 * interval, interval))
        if fill_pos:
            extra = np.concatenate(fill_pos)
            pos = np.concatenate([pos, extra])
            value = np.concatenate([value, np.interp(extra, np.arange(n), d)])
            order = np.argsort(pos, kind="stable")
            pos, value = pos[order], value[order]
    if missing.any():
        on_record = ~missing[np.clip(np.round(pos).astype(np.int64), 0, n - 1)]
        pos, value = pos[on_record], value[on_record]
    return Readings(pos, value, step, DepthReadings.SLOPE_CHANGES.value)


def median_run(depth: ArrayLike) -> float:
    """Median number of records between changes of value, over the records that hold one.

    1 for a column interpolated between readings (it changes every record along a ramp), the
    records per reading for one held between readings; the record count when the value
    changes fewer than twice.
    """
    d = np.asarray(depth, dtype=np.float64)
    x = d[np.isfinite(d)]
    change = np.flatnonzero(np.diff(x) != 0)
    if len(change) < 2:
        return float(len(x))
    return float(np.median(np.diff(change)))


def _held_interval(runs: NDArray[np.float64], freq: float) -> float:
    """Records between readings in a held column, from its run lengths.

    Each run spans a whole number of readings, and when the sensor's step is coarse against
    the depth change most runs span several, so the shortest run is not the interval. The
    candidates are the shortest recurring run length (found in at least
    ``HELD_INTERVAL_SHARE`` of the runs, and at least 3) divided by 1 to 6, and ``freq``
    (one reading a second); the interval is the largest candidate that at least
    ``HELD_FIT_SHARE`` of the runs are whole multiples of, within a record or 5%.
    """
    candidates = [float(freq)]
    if len(runs):
        seen_lengths, seen = np.unique(runs, return_counts=True)
        recurring = seen_lengths[seen >= max(3, HELD_INTERVAL_SHARE * len(runs))]
        if len(recurring):
            candidates += [float(recurring[0]) / k for k in range(1, 7)]
    for c in sorted(candidates, reverse=True):
        if c < 1.0:
            continue
        if not len(runs):
            return c
        off = np.abs(runs - c * np.maximum(1, np.round(runs / c)))
        if (off <= max(1.0, 0.05 * c)).mean() >= HELD_FIT_SHARE:
            return c
    return 1.0


def held_readings(depth: ArrayLike, freq: float) -> Readings:
    """Readings from a depth column that holds each reading until the next (sample-and-hold).

    A reading starts each run of equal values. A run spanning several readings (the depth did
    not change between them) gets one reading per reading interval along it (see
    :func:`_held_interval`), spread evenly over the run. The first run may start after its
    reading and the last end before the next, so their readings are placed one interval
    apart from the run's known end: back from the end of the first, on from the start of the
    last. NaN records are skipped, and no reading is kept on one.
    """
    d = np.asarray(depth, dtype=np.float64)
    empty = np.zeros(0)
    finite = np.flatnonzero(np.isfinite(d))
    if len(finite) < 2:
        return Readings(empty, empty, 0.0, DepthReadings.HELD.value)
    x = d[finite]
    starts = np.concatenate([[0], np.flatnonzero(np.diff(x) != 0) + 1])
    start_rec = finite[starts]
    end_rec = np.concatenate([start_rec[1:], [finite[-1] + 1]])
    lengths = (end_rec - start_rec).astype(np.float64)
    inner = lengths[1:-1]
    interval = _held_interval(inner, freq)
    count = np.maximum(1, np.round(lengths / interval)).astype(np.int64)
    run = np.repeat(np.arange(len(lengths)), count)
    within = np.arange(len(run)) - np.repeat(np.cumsum(count) - count, count)
    rec = start_rec[run] + np.floor(within * lengths[run] / count[run]).astype(np.int64)
    first = end_rec[0] - interval * np.arange(np.floor(lengths[0] / interval), 0, -1)
    first = first if len(first) else np.array([float(start_rec[0])])
    last = start_rec[-1] + interval * np.arange(np.ceil(lengths[-1] / interval - 1e-9))
    head = np.floor(first).astype(np.int64)
    tail = np.floor(last).astype(np.int64) if len(lengths) > 1 else np.zeros(0, np.int64)
    middle = rec[(run > 0) & (run < len(lengths) - 1)]
    if len(lengths) == 1:
        head = np.floor(last).astype(np.int64)
    rec = np.concatenate([head, middle, tail])
    value = d[rec]
    keep = np.isfinite(value)
    step = _quantum(x[starts])
    return Readings(rec[keep].astype(np.float64), value[keep], step, DepthReadings.HELD.value)


def find_readings(depth: ArrayLike, mode: DepthReadings, freq: float) -> Readings:
    """Readings by ``mode``.

    ``auto`` is ``raw`` when at most half the records hold a value (the column is NaN between
    readings); else ``held`` when the value changes, at the median, only every
    ``HELD_MIN_RUN_RECORDS`` records or more; else ``slope_changes``.
    """
    d = np.asarray(depth, dtype=np.float64)
    if mode == DepthReadings.AUTO:
        filled = float(np.isfinite(d).mean()) if len(d) else 0.0
        if filled <= RAW_MAX_FILLED_SHARE:
            mode = DepthReadings.RAW
        elif median_run(d) >= HELD_MIN_RUN_RECORDS:
            mode = DepthReadings.HELD
        else:
            mode = DepthReadings.SLOPE_CHANGES
    if mode == DepthReadings.RAW:
        return raw_readings(d)
    if mode == DepthReadings.HELD:
        return held_readings(d, freq)
    return slope_change_readings(d, freq)


def record_times(t: ArrayLike | None, n: int, freq: float) -> NDArray[np.float64]:
    """Record times (s): the timestamps when finite and never decreasing, else index / freq."""
    if t is not None:
        ts: NDArray[np.float64] = np.asarray(t, dtype=np.float64)
        if len(ts) == n and np.isfinite(ts).all() and (np.diff(ts) >= 0).all():
            since_start: NDArray[np.float64] = ts - ts[0]
            return since_start
    return np.arange(n, dtype=np.float64) / freq


def pitch_depth_corr(readings: Readings, pitch_rad: ArrayLike, times: NDArray[np.float64]) -> float:
    """Correlation of the depth rate with the mean -sin(pitch), over CORR_WINDOW_S windows.

    The rate is measured between the first readings of consecutive windows. Pitch is nose up
    positive, so a dive (depth increasing) has -sin(pitch) > 0 and the correlation is
    positive; a negative one means the pitch has the wrong sign. NaN when there are too few
    windows or either series is constant.
    """
    pitch = np.nan_to_num(np.asarray(pitch_rad, dtype=np.float64), nan=0.0)
    n = len(pitch)
    if len(readings.pos) < 3 or n < 2:
        return float("nan")
    rec = np.arange(n, dtype=np.float64)
    climb = -np.sin(pitch)
    integral = np.concatenate([[0.0], np.cumsum(climb[1:] * np.diff(times))])
    t_at = np.interp(readings.pos, rec, times)
    first = np.flatnonzero(np.diff(np.floor(t_at / CORR_WINDOW_S), prepend=-1.0) > 0)
    pos, value, t_at = readings.pos[first], readings.value[first], t_at[first]
    at = np.interp(pos, rec, integral)
    dt = np.diff(t_at)
    good = dt > 0
    if good.sum() < 3:
        return float("nan")
    x = np.diff(at)[good] / dt[good]
    y = np.diff(value)[good] / dt[good]
    if np.std(x) == 0 or np.std(y) == 0:
        return float("nan")
    return float(np.corrcoef(x, y)[0, 1])


def estimate(
    cfg: PitchFusedConfig,
    t: ArrayLike | None,
    depth_raw: ArrayLike,
    pitch_rad: ArrayLike,
    speed_prior: float,
    freq: float,
    readings: Readings | None = None,
    corr: float | None = None,
) -> FusedDepth:
    """Fused depth for every record; ``readings`` defaults to :func:`find_readings`.

    The caller checks that there are at least two readings, a pitch for every record and a
    pitch sign that agrees with the depth change (``corr``, from :func:`pitch_depth_corr`,
    is only recorded here).
    """
    d_col = np.asarray(depth_raw, dtype=np.float64)
    n = len(d_col)
    pitch = np.asarray(pitch_rad, dtype=np.float64)
    if np.isnan(pitch).any():
        pitch = np.nan_to_num(pitch, nan=0.0)  # a record without pitch counts as level
    if readings is None:
        readings = find_readings(d_col, cfg.depth_readings, freq)
    s_prior = float(cfg.speed_prior_m_s if cfg.speed_prior_m_s is not None else speed_prior)
    step_m = readings.step_m
    r_var = step_m**2 / 12.0 + cfg.sigma_sensor_m**2

    # Per-record time step; a gap integrates no motion.
    times = record_times(t, n, freq)
    dt_rec = np.diff(times, prepend=times[0] - 1.0 / freq)
    del times
    dt_motion = np.where(dt_rec <= GAP_S, dt_rec, 0.0)

    # Filter steps: m records each.
    m = max(1, round(cfg.step_s * freq))
    starts = np.arange(0, n, m)
    n_steps = len(starts)
    step_dt = np.add.reduceat(dt_rec, starts)
    step_motion = np.add.reduceat(dt_motion, starts)
    step_pitch = np.add.reduceat(pitch * dt_motion, starts) / np.where(
        step_motion > 0, step_motion, 1.0
    )
    # Readings, in step order: a reading at record position p updates the step whose last
    # record, (j + 1) * m - 1, is nearest p.
    r_step = np.clip(np.round((readings.pos + 1) / m).astype(np.int64) - 1, 0, n_steps - 1)

    qd2 = cfg.q_depth_m**2
    qs2 = cfg.q_speed_m_s**2
    qb2 = math.radians(cfg.q_pitch_offset_deg) ** 2
    tau = cfg.speed_tau_s
    surface = cfg.surface_censor

    d0 = float(readings.value[0]) if len(readings.value) else 0.0
    fx, fp, n_updates, n_skipped = _forward(
        step_dt,
        step_motion,
        step_pitch,
        r_step,
        np.ascontiguousarray(readings.value, dtype=np.float64),
        s_prior,
        tau,
        qd2,
        qs2,
        qb2,
        r_var,
        step_m,
        surface,
        d0,
    )
    if cfg.smoother == DepthSmoother.RTS:
        sd, ss, sb, ps00 = _rts(
            fx, fp, step_dt, step_motion, step_pitch, s_prior, tau, qd2, qs2, qb2
        )
    else:
        sd, ss, sb, ps00 = fx[0], fx[1], fx[2], fp[0]
    del fx, fp
    np.maximum(sd, 0.0, out=sd)
    np.maximum(ss, MIN_SPEED_M_S, out=ss)

    depth, rate, speed, sigma = _to_records(sd, ss, sb, ps00, pitch, dt_motion, dt_rec, m)

    params = {
        "depth_readings": readings.source,
        "n_readings": len(readings.value),
        "pitch_depth_corr": None if corr is None or math.isnan(corr) else round(corr, 3),
        "n_updates": int(n_updates),
        "n_surface_skipped": int(n_skipped),
        "sensor_step_m": round(step_m, 4),
        "measurement_sigma_m": round(math.sqrt(r_var), 4),
        "speed_prior_m_s": s_prior,
        "speed_tau_s": tau,
        "q_depth_m": cfg.q_depth_m,
        "q_speed_m_s": cfg.q_speed_m_s,
        "q_pitch_offset_deg": cfg.q_pitch_offset_deg,
        "sigma_sensor_m": cfg.sigma_sensor_m,
        "surface_censor": surface,
        "smoother": cfg.smoother.value,
        "step_s": cfg.step_s,
        "step_records": m,
        "pitch_offset_deg_median": round(math.degrees(float(np.median(sb))), 3),
        "speed_m_s_median": round(float(np.median(ss)), 4),
    }
    return FusedDepth(depth, rate, speed, sigma, params)


@njit(cache=True)  # type: ignore[misc]
def _forward(
    step_dt: NDArray[np.float64],
    step_motion: NDArray[np.float64],
    step_pitch: NDArray[np.float64],
    r_step: NDArray[np.int64],
    r_val: NDArray[np.float64],
    s_prior: float,
    tau: float,
    qd2: float,
    qs2: float,
    qb2: float,
    r_var: float,
    step_m: float,
    surface: bool,
    d0: float,
) -> tuple[NDArray[np.float64], NDArray[np.float64], int, int]:
    """Forward EKF pass over the filter steps (compiled with numba).

    Returns the filtered states (rows: depth, speed, pitch offset), the filtered covariances
    (rows: upper triangle 00, 01, 02, 11, 12, 22), and the counts of updates and of surface
    readings skipped. ``r_step`` holds each reading's step, in step order.
    """
    n = len(step_dt)
    fx = np.empty((3, n))
    fp = np.empty((6, n))
    d = d0
    s = s_prior
    b = 0.0
    p00, p01, p02 = r_var, 0.0, 0.0
    p11, p12 = SPEED_SIGMA0_M_S**2, 0.0
    p22 = math.radians(PITCH_OFFSET_SIGMA0_DEG) ** 2
    ri = 0
    n_r = len(r_step)
    n_updates = 0
    n_skipped = 0
    for j in range(n):
        dt, tm, th = step_dt[j], step_motion[j], step_pitch[j]
        # Predict through step j.
        a = th + b
        sa, ca = math.sin(a), math.cos(a)
        f01 = -sa * tm
        f02 = -s * ca * tm
        al = math.exp(-dt / tau)
        d = d - s * sa * tm
        s = s_prior + (s - s_prior) * al
        r00 = p00 + f01 * p01 + f02 * p02
        r01 = p01 + f01 * p11 + f02 * p12
        r02 = p02 + f01 * p12 + f02 * p22
        p00 = r00 + f01 * r01 + f02 * r02 + qd2 * dt
        p01 = al * r01
        p02 = r02
        p11 = al * al * p11 + qs2 * dt
        p12 = al * p12
        p22 = p22 + qb2 * dt
        # Correct with each reading in step j.
        while ri < n_r and r_step[ri] == j:
            z = r_val[ri]
            ri += 1
            if surface and z <= SURFACE_READING_M:
                if d >= 0.0 and d < step_m:
                    n_skipped += 1
                    continue
                z = 0.5 * step_m
            sv = p00 + r_var
            k0, k1, k2 = p00 / sv, p01 / sv, p02 / sv
            y = z - d
            d += k0 * y
            s += k1 * y
            b += k2 * y
            p11 -= p01 * p01 / sv
            p12 -= p01 * p02 / sv
            p22 -= p02 * p02 / sv
            p01 -= p00 * p01 / sv
            p02 -= p00 * p02 / sv
            p00 -= p00 * p00 / sv
            n_updates += 1
        d = max(d, 0.0)
        s = max(s, MIN_SPEED_M_S)
        fx[0, j], fx[1, j], fx[2, j] = d, s, b
        fp[0, j], fp[1, j], fp[2, j] = p00, p01, p02
        fp[3, j], fp[4, j], fp[5, j] = p11, p12, p22
    return fx, fp, n_updates, n_skipped


@njit(cache=True)  # type: ignore[misc]
def _rts(
    fx: NDArray[np.float64],
    fp: NDArray[np.float64],
    step_dt: NDArray[np.float64],
    step_motion: NDArray[np.float64],
    step_pitch: NDArray[np.float64],
    s_prior: float,
    tau: float,
    qd2: float,
    qs2: float,
    qb2: float,
) -> tuple[NDArray[np.float64], NDArray[np.float64], NDArray[np.float64], NDArray[np.float64]]:
    """Rauch-Tung-Striebel pass over the filtered states ``fx`` and covariances ``fp``.

    Returns the smoothed depth, speed, pitch offset and depth variance per step. The
    prediction from step k to k + 1 is recomputed from the filtered state of step k, so only
    filtered states are stored. Compiled with numba.
    """
    n = fx.shape[1]
    out_d = fx[0].copy()
    out_s = fx[1].copy()
    out_b = fx[2].copy()
    out_p00 = fp[0].copy()
    # Smoothed covariance of step k + 1 (upper triangle).
    m00, m01, m02 = fp[0, n - 1], fp[1, n - 1], fp[2, n - 1]
    m11, m12, m22 = fp[3, n - 1], fp[4, n - 1], fp[5, n - 1]
    for k in range(n - 2, -1, -1):
        d, s, b = fx[0, k], fx[1, k], fx[2, k]
        p00, p01, p02 = fp[0, k], fp[1, k], fp[2, k]
        p11, p12, p22 = fp[3, k], fp[4, k], fp[5, k]
        dt, tm, th = step_dt[k + 1], step_motion[k + 1], step_pitch[k + 1]
        a = th + b
        sa, ca = math.sin(a), math.cos(a)
        f01 = -sa * tm
        f02 = -s * ca * tm
        al = math.exp(-dt / tau)
        # Predicted state and covariance of step k + 1.
        pd = d - s * sa * tm
        ps = s_prior + (s - s_prior) * al
        r00 = p00 + f01 * p01 + f02 * p02
        r01 = p01 + f01 * p11 + f02 * p12
        r02 = p02 + f01 * p12 + f02 * p22
        n00 = r00 + f01 * r01 + f02 * r02 + qd2 * dt
        n01 = al * r01
        n02 = r02
        n11 = al * al * p11 + qs2 * dt
        n12 = al * p12
        n22 = p22 + qb2 * dt
        # Inverse of the predicted covariance (symmetric 3 x 3, by cofactors).
        c00 = n11 * n22 - n12 * n12
        c01 = n02 * n12 - n01 * n22
        c02 = n01 * n12 - n02 * n11
        det = n00 * c00 + n01 * c01 + n02 * c02
        if not det > 0.0:
            # Keep the filtered state of step k; it is also step k's smoothed covariance.
            m00, m01, m02, m11, m12, m22 = p00, p01, p02, p11, p12, p22
            continue
        c11 = n00 * n22 - n02 * n02
        c12 = n01 * n02 - n00 * n12
        c22 = n00 * n11 - n01 * n01
        i00, i01, i02 = c00 / det, c01 / det, c02 / det
        i11, i12, i22 = c11 / det, c12 / det, c22 / det
        # C = P F^T (rows i, columns j).
        a00 = p00 + f01 * p01 + f02 * p02
        a01 = al * p01
        a02 = p02
        a10 = p01 + f01 * p11 + f02 * p12
        a11 = al * p11
        a12 = p12
        a20 = p02 + f01 * p12 + f02 * p22
        a21 = al * p12
        a22 = p22
        # Gain G = C * inv(P_pred).
        g00 = a00 * i00 + a01 * i01 + a02 * i02
        g01 = a00 * i01 + a01 * i11 + a02 * i12
        g02 = a00 * i02 + a01 * i12 + a02 * i22
        g10 = a10 * i00 + a11 * i01 + a12 * i02
        g11 = a10 * i01 + a11 * i11 + a12 * i12
        g12 = a10 * i02 + a11 * i12 + a12 * i22
        g20 = a20 * i00 + a21 * i01 + a22 * i02
        g21 = a20 * i01 + a21 * i11 + a22 * i12
        g22 = a20 * i02 + a21 * i12 + a22 * i22
        # Smoothed state.
        e0 = out_d[k + 1] - pd
        e1 = out_s[k + 1] - ps
        e2 = out_b[k + 1] - b
        out_d[k] = d + g00 * e0 + g01 * e1 + g02 * e2
        out_s[k] = s + g10 * e0 + g11 * e1 + g12 * e2
        out_b[k] = b + g20 * e0 + g21 * e1 + g22 * e2
        # Smoothed covariance: P + G (M - P_pred) G^T, with M the smoothed covariance of k + 1.
        h00, h01, h02 = m00 - n00, m01 - n01, m02 - n02
        h11, h12, h22 = m11 - n11, m12 - n12, m22 - n22
        # W = G H (H symmetric).
        w00 = g00 * h00 + g01 * h01 + g02 * h02
        w01 = g00 * h01 + g01 * h11 + g02 * h12
        w02 = g00 * h02 + g01 * h12 + g02 * h22
        w10 = g10 * h00 + g11 * h01 + g12 * h02
        w11 = g10 * h01 + g11 * h11 + g12 * h12
        w12 = g10 * h02 + g11 * h12 + g12 * h22
        w20 = g20 * h00 + g21 * h01 + g22 * h02
        w21 = g20 * h01 + g21 * h11 + g22 * h12
        w22 = g20 * h02 + g21 * h12 + g22 * h22
        m00 = p00 + w00 * g00 + w01 * g01 + w02 * g02
        m01 = p01 + w00 * g10 + w01 * g11 + w02 * g12
        m02 = p02 + w00 * g20 + w01 * g21 + w02 * g22
        m11 = p11 + w10 * g10 + w11 * g11 + w12 * g12
        m12 = p12 + w10 * g20 + w11 * g21 + w12 * g22
        m22 = p22 + w20 * g20 + w21 * g21 + w22 * g22
        out_p00[k] = m00
    return out_d, out_s, out_b, out_p00


def _to_records(
    sd: NDArray[np.float64],
    ss: NDArray[np.float64],
    sb: NDArray[np.float64],
    sp00: NDArray[np.float64],
    pitch: NDArray[np.float64],
    dt_motion: NDArray[np.float64],
    dt_rec: NDArray[np.float64],
    m: int,
) -> tuple[NDArray[np.float64], ...]:
    """Depth, depth rate, speed and depth sigma at every record from the smoothed steps.

    Within step j, depth starts at step j - 1's smoothed depth (for j = 0, where the step's
    own motion leads to step 0's depth) and follows each record's pitch at step j's speed and
    offset; a constant rate is added so that it ends on step j's smoothed depth. Speed and
    sigma are linear between step ends. Records are taken RECORD_CHUNK at a time, whole steps
    each, so the temporaries stay small on long deployments.
    """
    n = len(pitch)
    depth, rate, speed, sigma = (np.empty(n) for _ in range(4))
    end_pos = (np.minimum(np.arange(len(sd)) * m + m, n) - 1).astype(np.float64)
    chunk = max(1, RECORD_CHUNK // m) * m
    for lo in range(0, n, chunk):
        hi = min(lo + chunk, n)
        sl = slice(lo, hi)
        j0, j1 = lo // m, (hi - 1) // m + 1  # the chunk's steps
        step_of = np.arange(lo, hi) // m
        loc = step_of - j0
        r = -ss[step_of] * np.sin(pitch[sl] + sb[step_of])
        # Motion integrated within each step, up to and including each record.
        starts = np.arange(j0, j1) * m - lo
        ends = np.minimum(starts + m, hi - lo) - 1
        cum = np.cumsum(r * dt_motion[sl])
        within = cum - np.concatenate([[0.0], cum])[starts][loc]
        step_total = within[ends]
        prev = sd[j0 - 1] if j0 > 0 else sd[0] - step_total[0]
        d_start = np.concatenate([[prev], sd[j0 : j1 - 1]])
        tcum = np.cumsum(dt_rec[sl])
        t_within = tcum - np.concatenate([[0.0], tcum])[starts][loc]
        t_total = t_within[ends]
        corr = (sd[j0:j1] - d_start - step_total) / np.where(t_total > 0, t_total, 1.0)
        depth[sl] = d_start[loc] + within + corr[loc] * t_within
        rate[sl] = r + corr[loc] * (dt_rec[sl] > 0)
        idx = np.arange(lo, hi, dtype=np.float64)
        speed[sl] = np.interp(idx, end_pos, ss)
        sigma[sl] = np.sqrt(np.maximum(np.interp(idx, end_pos, sp00), 0.0))
    np.maximum(depth, 0.0, out=depth)
    return depth, rate, speed, sigma
