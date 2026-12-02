# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""View scaling for overviews: vertical exaggeration steps, distance-adaptive trail width, and
the trail's sample averaging and colours.

Plain Python and NumPy, no Kit imports, so it can be unit tested outside Kit.
"""

from __future__ import annotations

import math

import numpy as np

# Vertical exaggeration factors the V / Shift+V keys step through.
EXAGGERATION_STEPS = (1.0, 2.0, 3.0, 5.0, 10.0)
EXAGGERATION_MAX = 20.0

# Adaptive trail width: the tube is this fraction of the camera's distance to the nearest
# trail point (about 4 px across at a 60 degree field of view on a 2560 px viewport), held
# to powers of two times the close-up width so the trail is only re-rendered on a step.
TRAIL_WIDTH_PER_DISTANCE = 0.002
TRAIL_WIDTH_MIN_CM = 5.0
TRAIL_WIDTH_MAX_CM = 10000.0
# A step is taken only once the ideal width is this many powers of two away from the
# current one, so a camera parked near a boundary does not flicker between two widths.
TRAIL_WIDTH_HYSTERESIS = 0.75


def step_exaggeration(current: float, direction: int) -> float:
    """The next exaggeration step up (direction > 0) or down from ``current``."""
    if direction > 0:
        return next((s for s in EXAGGERATION_STEPS if s > current + 1e-6), EXAGGERATION_STEPS[-1])
    return next(
        (s for s in reversed(EXAGGERATION_STEPS) if s < current - 1e-6), EXAGGERATION_STEPS[0]
    )


def adaptive_trail_width_cm(distance_cm: float, current_cm: float) -> float:
    """Trail width for a camera ``distance_cm`` from the nearest trail point.

    Returns ``current_cm`` unchanged unless the ideal width has moved past the hysteresis.
    """
    ideal = min(max(distance_cm * TRAIL_WIDTH_PER_DISTANCE, TRAIL_WIDTH_MIN_CM), TRAIL_WIDTH_MAX_CM)
    if current_cm > 0 and abs(math.log2(ideal / current_cm)) < TRAIL_WIDTH_HYSTERESIS:
        return current_cm
    step = round(math.log2(ideal / TRAIL_WIDTH_MIN_CM))
    return float(min(TRAIL_WIDTH_MIN_CM * 2.0**step, TRAIL_WIDTH_MAX_CM))


def _group_means(
    keys: np.ndarray, ts: np.ndarray, pos: np.ndarray, odba: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Means of consecutive runs of equal ``keys``; each run's time is its middle sample's."""
    if len(keys) == 0:
        return ts, pos, odba
    starts = np.r_[0, np.flatnonzero(np.diff(keys)) + 1]
    counts = np.diff(np.r_[starts, len(keys)])
    return (
        ts[starts + counts // 2],
        np.add.reduceat(pos, starts, axis=0) / counts[:, None],
        np.add.reduceat(odba, starts) / counts,
    )


def smooth_trail(
    ts: np.ndarray, pos: np.ndarray, odba: np.ndarray, window_s: float, width_cm: float
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Averages trail samples over ``window_s`` record seconds, then over each ``width_cm``
    of track (time ``ts`` (n,), positions ``pos`` (n, 3), ``odba`` (n,)).

    Every sample on its own shows the depth sensor's steps as a saw-tooth (worse under
    vertical exaggeration) and stripes with per-sample ODBA; detail finer than the tube is
    wide only beads its surface. Time windows are aligned to record time, so neighbouring
    segments and re-renders agree. The first and last samples are kept exactly, so segments
    still meet and the trail still ends at the animal.

    The window the last sample falls in is still filling while the trail grows: its average
    would slide forward with every new sample and snap back when the next window opens, and
    a renderer that accumulates frames shows each of those positions as a fading copy. Its
    samples are left out, so every inner point stays where it is once drawn and the trail
    runs from the last complete window straight to the last sample.
    """
    if len(ts) < 3:
        return ts, pos, odba
    mid = slice(1, len(ts) - 1)
    t_in, p_in, o_in = ts[mid], pos[mid], odba[mid]
    if window_s > 0:
        done = np.floor(t_in / window_s) < np.floor(ts[-1] / window_s)
        t_in, p_in, o_in = t_in[done], p_in[done], o_in[done]
    if window_s > 0 and len(t_in):
        t_in, p_in, o_in = _group_means(np.floor(t_in / window_s), t_in, p_in, o_in)
    if width_cm > 0 and len(t_in) > 1:
        travelled = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(p_in, axis=0), axis=1))]
        t_in, p_in, o_in = _group_means(np.floor(travelled / width_cm), t_in, p_in, o_in)
    return (
        np.r_[ts[:1], t_in, ts[-1:]],
        np.vstack([pos[:1], p_in, pos[-1:]]),
        np.r_[odba[:1], o_in, odba[-1:]],
    )


def odba_colors(odba: np.ndarray) -> np.ndarray:
    """Trail colours (n, 3) for ODBA: cyan at rest (0.1), through yellow-green for steady
    swimming, to red for bursts (1.6 and up), brightening and saturating with effort."""
    norm = np.clip((np.asarray(odba, dtype=float) - 0.1) / 1.5, 0.0, 1.0)
    h = (180.0 - 180.0 * norm) / 60.0  # hue sextant, 3 (cyan) down to 0 (red)
    s = 0.8 + 0.2 * norm
    v = 0.7 + 0.3 * norm
    i = np.floor(h).astype(int) % 6
    f = h - np.floor(h)
    p, q, t = v * (1 - s), v * (1 - s * f), v * (1 - s * (1 - f))
    rgb = np.select(
        [i[:, None] == k for k in range(6)],
        [
            np.stack(c, axis=1)
            for c in ((v, t, p), (q, v, p), (p, v, t), (p, q, v), (t, p, v), (v, p, q))
        ],
    )
    return np.asarray(rgb)


def decimate_trail(
    ts: np.ndarray, pos: np.ndarray, odba: np.ndarray, max_points: int
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Every ``step``-th sample, ``step`` chosen to keep about ``max_points``; ODBA is the
    mean over each block of ``step`` samples, so the color shows the block's mean effort
    rather than one aliased sample."""
    step = max(1, len(ts) // max_points)
    if step == 1:
        return ts, pos, odba
    starts = np.arange(0, len(ts), step)
    counts = np.diff(np.r_[starts, len(ts)])
    return ts[starts], pos[starts], np.add.reduceat(odba, starts) / counts


class TrailArrays:
    """NumPy copies of one append-only trail buffer, extended by only the samples added
    since the last call.

    The buffer is a list of ``(ts, pos, rot, odba)`` samples, ``pos`` indexable as x, y, z.
    Converting the whole buffer every frame held Kit's main thread for about 100 ms per frame
    at 4,600 samples. A different list (a bake starts a new one) or a shorter one is
    converted from its start. The arrays returned are views: callers must not modify them.
    """

    def __init__(self) -> None:
        self._buffer: list | None = None
        self._first: object = None
        self._n = 0
        self._ts = np.empty(0)
        self._pos = np.empty((0, 3))
        self._odba = np.empty(0)

    def update(self, buffer: list) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Times (n,), positions (n, 3) and ODBA (n,) of every sample in ``buffer``."""
        n = len(buffer)
        if buffer is not self._buffer or n < self._n or (n and buffer[0] is not self._first):
            self._buffer, self._n = buffer, 0
            self._first = buffer[0] if n else None
        if n > self._n:
            if n > len(self._ts):
                cap = max(n, 2 * len(self._ts), 256)
                ts, pos, odba = np.empty(cap), np.empty((cap, 3)), np.empty(cap)
                ts[: self._n] = self._ts[: self._n]
                pos[: self._n] = self._pos[: self._n]
                odba[: self._n] = self._odba[: self._n]
                self._ts, self._pos, self._odba = ts, pos, odba
            new = buffer[self._n :]
            k = len(new)
            self._ts[self._n : n] = np.fromiter((p[0] for p in new), dtype=np.float64, count=k)
            self._pos[self._n : n] = np.array(
                [(p[1][0], p[1][1], p[1][2]) for p in new], dtype=np.float64
            )
            self._odba[self._n : n] = np.fromiter(
                (p[3] if len(p) > 3 else 0.0 for p in new), dtype=np.float64, count=k
            )
            self._n = n
        return self._ts[:n], self._pos[:n], self._odba[:n]
