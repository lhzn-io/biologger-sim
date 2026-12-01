# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Tag package moves found in the static acceleration (``biologger-sim detect-mounts``).

A package move changes how the tag sits on the animal: the gravity direction in the tag's
frame jumps to a new resting value and stays there. Posture (dives, rolls, basking) moves it
too, but around that value and back. The detector:

1. Reduces the record to 1 Hz means of the accelerometer and depth. The static acceleration
   is their 5 s running mean, as a unit vector; the climb rate is the 5 s mean depth change.
2. Takes the component-wise median of the unit vectors over 10 min blocks, so dives and rolls
   shorter than a block drop out, and segments the block series by optimal partitioning:
   least-squares cost in units of the long-run noise variance plus a penalty of
   ``penalty * ln(blocks)`` per changepoint. Each block's model is its segment's mean plus a
   posture offset for its depth class (0-25, 25-50, 50-100, 100-200, 200-400, 400-600 and
   below 600 m) that all segments share: swordfish hold a different posture at depth by day
   than near the surface at night, and that comes and goes with depth, which a move does not.
   The offsets and the variance are re-estimated from the segmentation's residuals (the
   variance inflated by their lag-1 autocorrelation) until the changepoints stop changing.
   Changepoints whose segments differ by less than ``min_angle_deg`` are merged.
3. Places each changepoint to the minute (best two-mean split of the 1 min median vectors,
   less their depth-class offsets, between its neighbors, at most ``refine_window_h`` each
   side) and gives a 95% interval from a moving-block bootstrap of the minute residuals
   (60 min blocks, each side apart).
4. Finds each segment's mount yaw in the sim's convention (``calibration.mount_yaw_deg``):
   the yaw whose pitch, leveled by the segment's own attachment roll and pitch and computed as
   Lab Mode does (``-atan2(x, hypot(y, z))``), best follows the climb rate on records climbing
   or diving faster than 0.1 m/s below 5 m. Its interval is a bootstrap over hours.
5. Checks each changepoint within 24 h each side: pitch-sign agreement with the climb rate and
   the depth-rate speed (climb / sin(pitch), |pitch| >= 30 deg), each side under its own
   mount, and the after side under the before mount. A changepoint whose yaw changes by
   ``yaw_tol_deg`` or more is a turn: the tag's forward axis moved, and only the new mount
   keeps the sign agreement near 1 and the speed continuous. One whose yaw holds is a tilt:
   the attachment roll and pitch change (a package rotated about its long axis, or settling).

With ``max_depth_m``, only records at most that deep (within a minute either side) enter the
segmentation and the placement, for animals whose posture at depth varies from day to day;
the yaw fit and the checks still use every record.
"""

import itertools
import logging
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from numpy.typing import NDArray

from biologger_sim.core.types import SensorSigns
from biologger_sim.functions.rotation import xb, yb
from biologger_sim.processors.lab import attachment_angles, yaw_matrix

log = logging.getLogger(__name__)

Array = NDArray[np.float64]

TIME_COLUMN = "datetime_utc"
DEPTH_COLUMN = "depth_m"
ACCEL_COLUMNS = (
    ("accelX_total_raw_g", "accelY_total_raw_g", "accelZ_total_raw_g"),
    ("accelX_total_raw", "accelY_total_raw", "accelZ_total_raw"),
)
G = ["gx", "gy", "gz"]


@dataclass
class DetectSettings:
    """Tuning of detect_mounts; the defaults are what ``detect-mounts`` uses."""

    block_min: int = 10  # block length for the segmentation (min)
    min_segment_h: float = 2.0  # shortest segment
    penalty: float = 4.0  # per changepoint, times ln(blocks), in long-run variance units
    min_angle_deg: float = 5.0  # smallest gravity step kept between segments
    refine_window_h: float = 12.0  # search window each side when placing a changepoint
    bootstrap: int = 500  # replicates for the time and yaw intervals
    boot_block_min: int = 60  # moving-block length for the time interval
    min_climb_m_s: float = 0.1  # steep records: |climb| above this ...
    min_depth_m: float = 5.0  # ... and deeper than this
    steep_pitch_deg: float = 30.0  # |pitch| for the sign and speed checks
    check_window_h: float = 24.0  # check window each side of a changepoint
    check_guard_min: float = 15.0  # left out each side of a changepoint
    yaw_tol_deg: float = 20.0  # a yaw change at least this large makes a move
    posture_by_depth: bool = True  # shared posture offset per depth class
    depth_edges_m: tuple[float, ...] = (25.0, 50.0, 100.0, 200.0, 400.0, 600.0)
    max_depth_m: float | None = None  # segment on records at most this deep only
    seed: int = 0


@dataclass
class Segment:
    """A stretch of record with one resting gravity direction."""

    start: pd.Timestamp
    end: pd.Timestamp
    gravity: Array  # mean unit gravity vector in the tag frame (after sensor_signs)
    mean_g: Array = field(default_factory=lambda: np.zeros(3), repr=False)  # not normalized
    count: int = 0  # seconds with a gravity vector
    yaw_deg: float = math.nan  # sim mount_yaw_deg
    yaw_ci: tuple[float, float] = (math.nan, math.nan)
    r: float = math.nan  # corr(sin(pitch), climb) at that yaw
    steep: int = 0  # steep records in the yaw fit
    attachment_roll_deg: float = math.nan
    attachment_pitch_deg: float = math.nan
    rotation: Array = field(default_factory=lambda: np.eye(3), repr=False)

    @property
    def hours(self) -> float:
        return float((self.end - self.start) / pd.Timedelta(hours=1))


@dataclass
class Changepoint:
    """A change in the resting gravity direction, with the evidence for it."""

    time: pd.Timestamp
    ci: tuple[pd.Timestamp, pd.Timestamp]
    support: float  # bootstrap share within 30 min of time
    evidence: float  # cost removed by the split, over the penalty (kept when > 1)
    angle_deg: float  # between the segments' mean gravity directions
    yaw_step_deg: float  # after less before, wrapped to (-180, 180]
    kind: str  # turn | tilt | unresolved
    agree_before: float = math.nan
    agree_after: float = math.nan
    agree_after_old_mount: float = math.nan
    speed_before: float = math.nan
    speed_after: float = math.nan
    steep_before: int = 0
    steep_after: int = 0

    @property
    def verdict(self) -> str:
        """pass when both sides agree in sign on 80% of steep records and the speed changes
        by less than a factor of 1.5; else check."""
        ok = (
            self.agree_before >= 0.8
            and self.agree_after >= 0.8
            and self.speed_before > 0
            and self.speed_after > 0
            and max(self.speed_before, self.speed_after)
            < 1.5 * min(self.speed_before, self.speed_after)
        )
        return "pass" if ok else "check"


@dataclass
class Detection:
    """What detect_mounts found."""

    segments: list[Segment]
    changepoints: list[Changepoint]
    blocks: int
    noise_deg: float  # long-run noise of the block vectors, as an angle
    settings: DetectSettings
    posture_deg: list[float | None] = field(default_factory=list)  # offset per depth class


# --- Reading -------------------------------------------------------------------------------


def read_seconds(path: Path | str, chunk_rows: int = 2_000_000) -> pd.DataFrame:
    """1 Hz means of a standard export's depth and accelerometer, read in chunks.

    Returns columns ``depth``, ``ax``, ``ay``, ``az`` (the file's units) on every second (UTC)
    from the first record to the last; seconds without records are NaN. Memory goes with the
    record's length in seconds, not its rows.
    """
    header = list(pd.read_csv(path, nrows=0).columns)
    acc = next((list(c) for c in ACCEL_COLUMNS if set(c) <= set(header)), None)
    if acc is None or TIME_COLUMN not in header or DEPTH_COLUMN not in header:
        raise ValueError(
            f"{path}: not a standard export (needs {TIME_COLUMN}, {DEPTH_COLUMN} and "
            "accelX_total_raw[_g] to accelZ_total_raw[_g])"
        )
    cols = [DEPTH_COLUMN, *acc]
    sums: list[pd.DataFrame] = []
    counts: list[pd.DataFrame] = []
    rows = 0
    for chunk in pd.read_csv(
        path, usecols=[TIME_COLUMN, *cols], na_values=["NA"], chunksize=chunk_rows
    ):
        t = pd.DatetimeIndex(pd.to_datetime(chunk[TIME_COLUMN], utc=True, format="ISO8601"))
        vals = chunk[cols].apply(pd.to_numeric, errors="coerce")
        vals.columns = pd.Index(["depth", "ax", "ay", "az"])
        vals.index = t.floor("s")
        grouped = vals[vals.index.notna()].groupby(level=0)
        sums.append(grouped.sum())
        counts.append(grouped.count())
        rows += len(chunk)
    if not sums:
        raise ValueError(f"{path}: no records")
    total = pd.concat(sums).groupby(level=0).sum()
    n = pd.concat(counts).groupby(level=0).sum()
    means = total / n.where(n > 0)
    full = pd.date_range(means.index[0], means.index[-1], freq="s")
    log.info(f"{path}: {rows:,} rows, {len(full):,} s from {full[0]} to {full[-1]}")
    out: pd.DataFrame = means.reindex(full)
    return out


def apply_signs(seconds: pd.DataFrame, signs: SensorSigns | str) -> pd.DataFrame:
    """The 1 Hz frame in the R pipeline's sign convention, as Lab Mode loads it."""
    if SensorSigns(signs) is not SensorSigns.NEGATED:
        return seconds
    out: pd.DataFrame = seconds.copy()
    out[["ax", "ay", "az"]] = -out[["ax", "ay", "az"]]
    return out


def static_and_climb(seconds: pd.DataFrame) -> pd.DataFrame:
    """Unit static gravity (gx, gy, gz), climb rate (m/s, up positive) and depth per second,
    trimmed to the accelerometer's first and last valid second."""
    acc = seconds[["ax", "ay", "az"]].rolling(5, center=True, min_periods=3).mean()
    norm = np.sqrt((acc**2).sum(axis=1, min_count=3))
    g = acc.div(norm.where(norm > 0), axis=0)
    g.columns = pd.Index(G)
    depth = seconds["depth"].interpolate(limit=30, limit_area="inside")
    climb = -depth.diff().rolling(5, center=True, min_periods=3).mean()
    out = g.assign(climb=climb, depth=depth)
    valid = out[G].notna().all(axis=1)
    if not valid.any():
        raise ValueError("no accelerometer records")
    first, last = valid.idxmax(), valid[::-1].idxmax()
    trimmed: pd.DataFrame = out.loc[first:last]
    return trimmed


def block_vectors(g: pd.DataFrame, minutes: int) -> pd.DataFrame:
    """Component-wise median unit gravity vector per block, renormalized, and the block's
    mean depth; blocks with fewer than half their seconds are left out."""
    r = g[G].resample(f"{minutes}min")
    med = r.median()
    n = r.count()["gx"]
    keep = n >= 30 * minutes
    norm = np.sqrt((med**2).sum(axis=1))
    out: pd.DataFrame = med.div(norm, axis=0)[keep]
    out["depth"] = g["depth"].resample(f"{minutes}min").mean()[keep]
    return out


def depth_classes(depth: Any, edges: tuple[float, ...]) -> NDArray[np.intp]:
    """Depth class per row (0 above the first edge); -1 without a depth."""
    d = np.asarray(depth, dtype=np.float64)
    out = np.digitize(np.nan_to_num(d, nan=0.0), edges).astype(np.intp)
    out[np.isnan(d)] = -1
    return out


def fit_posture(x: Array, cls: NDArray[np.intp], cps: list[int], n_cls: int) -> Array:
    """Mean offset of the gravity direction per depth class, shared by all segments, from
    the most populated class (backfitting against the segment means). Classes with fewer than
    6 rows get no offset; ``cls`` is ``n_cls`` for rows without a depth, which get none."""
    off = np.zeros((n_cls + 1, x.shape[1]))
    counts = np.bincount(cls, minlength=n_cls + 1)[:n_cls]
    if counts.sum() == 0:
        return off
    ref = int(np.argmax(counts))
    bounds = _bounds(len(x), cps)
    for _ in range(20):
        xa = x - off[cls]
        fitted = np.empty_like(x)
        for a, b in bounds:
            fitted[a:b] = xa[a:b].mean(axis=0)
        r = x - fitted
        new = np.zeros_like(off)
        for c in range(n_cls):
            if counts[c] >= 6:
                new[c] = r[cls == c].mean(axis=0)
        new[:n_cls] -= new[ref]
        done = bool(np.allclose(new, off, atol=1e-6))
        off = new
        if done:
            break
    return off


# --- Segmentation --------------------------------------------------------------------------


class _Prefix:
    """Prefix sums for the least-squares cost of any run of rows."""

    def __init__(self, x: Array) -> None:
        self.s = np.vstack([np.zeros((1, x.shape[1])), np.cumsum(x, axis=0)])
        self.s2 = np.concatenate([[0.0], np.cumsum((x**2).sum(axis=1))])

    def cost(self, a: Any, b: Any) -> Any:
        """Sum of squared deviations from the mean of rows a to b (exclusive); arrays allowed."""
        d = self.s[b] - self.s[a]
        return self.s2[b] - self.s2[a] - (d**2).sum(axis=-1) / (np.asarray(b) - np.asarray(a))


def optimal_partition(x: Array, penalty: float, min_len: int) -> list[int]:
    """Changepoints (row indices that start a segment) minimizing the total least-squares cost
    plus ``penalty`` per changepoint, with every segment at least ``min_len`` rows."""
    n = len(x)
    if n < 2 * min_len:
        return []
    p = _Prefix(x)
    f = np.full(n + 1, np.inf)
    f[0] = -penalty
    last = np.zeros(n + 1, dtype=int)
    for b in range(min_len, n + 1):
        a = np.arange(0, b - min_len + 1)
        c = f[a] + p.cost(a, b) + penalty
        k = int(np.argmin(c))
        f[b], last[b] = c[k], a[k]
    cps: list[int] = []
    b = n
    while b > 0:
        b = int(last[b])
        if b > 0:
            cps.append(b)
    return sorted(cps)


def _bounds(n: int, cps: list[int]) -> list[tuple[int, int]]:
    edges = [0, *cps, n]
    return list(itertools.pairwise(edges))


def _unit(v: Array) -> Array:
    out: Array = v / np.linalg.norm(v)
    return out


def _angle(u: Array, v: Array) -> float:
    c = float(np.dot(_unit(u), _unit(v)))
    return math.degrees(math.acos(min(1.0, max(-1.0, c))))


def merge_small_steps(x: Array, cps: list[int], min_angle_deg: float) -> list[int]:
    """Drops, smallest first, changepoints whose two segments' mean directions differ by
    less than ``min_angle_deg``."""
    cps = list(cps)
    while cps:
        means = [x[a:b].mean(axis=0) for a, b in _bounds(len(x), cps)]
        steps = [_angle(means[i], means[i + 1]) for i in range(len(cps))]
        i = int(np.argmin(steps))
        if steps[i] >= min_angle_deg:
            break
        cps.pop(i)
    return cps


def long_run_variance(x: Array, cps: list[int]) -> float:
    """Per-component residual variance about the segment means, times (1 + rho) / (1 - rho)
    for the residuals' lag-1 autocorrelation rho (clipped to 0 to 0.9)."""
    num = den = 0.0
    for a, b in _bounds(len(x), cps):
        r = x[a:b] - x[a:b].mean(axis=0)
        num += float((r[1:] * r[:-1]).sum())
        den += float((r**2).sum())
    dof = max(1, x.shape[1] * (len(x) - len(cps) - 1))
    rho = min(0.9, max(0.0, num / den)) if den > 0 else 0.0
    return float(den / dof * (1 + rho) / (1 - rho))


def _robust_variance(x: Array) -> float:
    d = np.diff(x, axis=0)
    mad = np.median(np.abs(d - np.median(d, axis=0)), axis=0) * 1.4826
    return max(float(np.mean(mad**2)) / 2.0, 1e-12)


def segment_blocks(
    x: Array, cls: NDArray[np.intp], s: DetectSettings
) -> tuple[list[int], float, float, Array]:
    """Changepoints in the block vectors, the long-run variance they imply, the penalty (in
    variance units) each one had to beat, and the posture offset per depth class (rows of
    ``cls`` values; the last row, for blocks without a depth, is zero).

    With ``posture_by_depth``, the model of a block is its segment's mean plus an offset for
    its depth class that all segments share, so a change in posture that comes and goes with
    depth (deep by day, shallow by night) is not a change of mount.
    """
    min_len = max(2, round(s.min_segment_h * 60 / s.block_min))
    penalty = s.penalty * math.log(max(len(x), 2))
    n_cls = len(s.depth_edges_m) + 1
    off: Array = np.zeros((n_cls + 1, x.shape[1]))
    var = _robust_variance(x)
    cps: list[int] | None = None
    for _ in range(10):
        xa = x - off[cls]
        new = optimal_partition(xa / math.sqrt(var), penalty, min_len)
        new = merge_small_steps(xa, new, s.min_angle_deg)
        if s.posture_by_depth:
            off = fit_posture(x, cls, new, n_cls)
        var = long_run_variance(x - off[cls], new)
        if new == cps:
            break
        cps = new
    return cps or [], var, penalty, off


def best_split(x: Array, min_len: int) -> tuple[int, float]:
    """The row index splitting x into two runs of at least min_len with the least total
    cost, and the cost it removes; (-1, 0) when x is too short."""
    m = len(x)
    k = np.arange(min_len, m - min_len + 1)
    if len(k) == 0:
        return -1, 0.0
    p = _Prefix(x)
    gain = p.cost(0, m) - p.cost(np.zeros_like(k), k) - p.cost(k, np.full_like(k, m))
    j = int(np.argmax(gain))
    return int(k[j]), float(gain[j])


def _block_resample(r: Array, block: int, rng: np.random.Generator) -> Array:
    """Circular moving-block bootstrap of the rows of r."""
    n = len(r)
    length = max(1, min(block, n))
    starts = rng.integers(0, n, size=math.ceil(n / length))
    idx = ((starts[:, None] + np.arange(length)) % n).ravel()[:n]
    out: Array = r[idx]
    return out


def split_bootstrap(
    x: Array, k: int, min_len: int, block: int, n_boot: int, rng: np.random.Generator
) -> NDArray[np.intp]:
    """Split indices re-estimated on n_boot series: the two-mean fit at k plus residuals
    resampled in moving blocks, each side from its own residuals."""
    left, right = x[:k].mean(axis=0), x[k:].mean(axis=0)
    rl, rr = x[:k] - left, x[k:] - right
    out = np.empty(n_boot, dtype=np.intp)
    for i in range(n_boot):
        xs = np.vstack(
            [left + _block_resample(rl, block, rng), right + _block_resample(rr, block, rng)]
        )
        out[i] = best_split(xs, min_len)[0]
    return out


# --- Mount yaw ----------------------------------------------------------------------------


def mount_rotation(mean_g: Array, yaw_deg: float) -> tuple[Array, float, float]:
    """The rotation Lab Mode applies to a mount with this yaw and mean gravity: yaw, then the
    attachment roll and pitch from the turned mean. Returns it and the two angles (rad)."""
    turn = yaw_matrix(yaw_deg)
    roll, pitch = attachment_angles((mean_g @ turn)[None, :])
    rot: Array = turn @ xb(roll) @ yb(pitch)
    return rot, roll, pitch


def sim_pitch(g: Array, rot: Array) -> Array:
    """Pitch (rad, nose up positive) as Lab Mode computes it from the rotated static vector."""
    u = g @ rot
    out: Array = -np.arctan2(u[:, 0], np.hypot(u[:, 1], u[:, 2]))
    return out


def _corr(n: Any, sx: Any, sxx: Any, sy: Any, syy: Any, sxy: Any) -> Any:
    with np.errstate(invalid="ignore", divide="ignore"):
        cov = sxy / n - sx / n * (sy / n)
        vx = sxx / n - (sx / n) ** 2
        vy = syy / n - (sy / n) ** 2
        return cov / np.sqrt(vx * vy)


def _steep(seg: pd.DataFrame, s: DetectSettings) -> pd.Series:
    ok: pd.Series = (
        seg[G].notna().all(axis=1)
        & seg["climb"].notna()
        & (seg["climb"].abs() > s.min_climb_m_s)
        & (seg["depth"] > s.min_depth_m)
    )
    return ok


def fit_yaw(seg: pd.DataFrame, s: DetectSettings, rng: np.random.Generator) -> dict[str, Any]:
    """The segment's mount yaw (sim convention, 1 deg steps) with a bootstrap-over-hours 95%
    interval, its correlation, steep-record count and attachment angles (deg)."""
    g_all = seg[G].dropna().to_numpy()
    mean_g = g_all.mean(axis=0)
    ok = _steep(seg, s)
    out: dict[str, Any] = {
        "gravity": _unit(mean_g),
        "mean_g": mean_g,
        "count": len(g_all),
        "steep": int(ok.sum()),
    }
    if ok.sum() < 100:
        out.update(rotation=mount_rotation(mean_g, 0.0)[0])
        return out
    gs = seg.loc[ok, G].to_numpy()
    c = seg.loc[ok, "climb"].to_numpy(float)
    hour = ((seg.index[ok] - seg.index[0]) // pd.Timedelta(hours=1)).to_numpy()
    h = np.unique(hour, return_inverse=True)[1].ravel()
    nh = int(np.max(h)) + 1
    yaws = np.arange(360.0)
    cnt = np.bincount(h, minlength=nh).astype(float)
    sc = np.bincount(h, c, minlength=nh)
    scc = np.bincount(h, c * c, minlength=nh)
    s1 = np.empty((nh, len(yaws)))
    s2 = np.empty_like(s1)
    s12 = np.empty_like(s1)
    for j, y in enumerate(yaws):
        sp = np.sin(sim_pitch(gs, mount_rotation(mean_g, float(y))[0]))
        s1[:, j] = np.bincount(h, sp, minlength=nh)
        s2[:, j] = np.bincount(h, sp * sp, minlength=nh)
        s12[:, j] = np.bincount(h, sp * c, minlength=nh)
    r = _corr(cnt.sum(), s1.sum(0), s2.sum(0), sc.sum(), scc.sum(), s12.sum(0))
    best = int(np.nanargmax(r))
    w = rng.multinomial(nh, np.full(nh, 1.0 / nh), size=s.bootstrap).astype(float)
    rb = _corr((w @ cnt)[:, None], w @ s1, w @ s2, (w @ sc)[:, None], (w @ scc)[:, None], w @ s12)
    picks = np.nanargmax(np.nan_to_num(rb, nan=-2.0), axis=1)
    d = (picks - best + 180) % 360 - 180
    lo, hi = np.percentile(d, [2.5, 97.5])
    rot, roll, pitch = mount_rotation(mean_g, float(yaws[best]))
    out.update(
        yaw_deg=float(yaws[best]),
        yaw_ci=((best + lo) % 360.0, (best + hi) % 360.0),
        r=float(r[best]),
        attachment_roll_deg=math.degrees(roll),
        attachment_pitch_deg=math.degrees(pitch),
        rotation=rot,
    )
    return out


def sign_and_speed(win: pd.DataFrame, rot: Array, s: DetectSettings) -> tuple[float, float, int]:
    """Share of steep records (|pitch| >= steep_pitch_deg) whose pitch has the climb's sign,
    their median depth-rate speed climb / sin(pitch) (m/s), and their count."""
    ok = _steep(win, s)
    p = sim_pitch(win.loc[ok, G].to_numpy(), rot)
    c = win.loc[ok, "climb"].to_numpy(float)
    keep = np.abs(p) >= math.radians(s.steep_pitch_deg)
    p, c = p[keep], c[keep]
    if len(c) < 50:
        return math.nan, math.nan, len(c)
    return float(np.mean(np.sign(p) == np.sign(c))), float(np.median(c / np.sin(p))), len(c)


# --- The whole detection -------------------------------------------------------------------


def detect_mounts(seconds: pd.DataFrame, s: DetectSettings | None = None) -> Detection:
    """Package moves in a 1 Hz frame (``depth``, ``ax``, ``ay``, ``az``, sensor signs applied)."""
    s = s or DetectSettings()
    rng = np.random.default_rng(s.seed)
    g = static_and_climb(seconds)
    gseg = g
    if s.max_depth_m is not None:
        deep = g["depth"].rolling(121, center=True, min_periods=1).max() > s.max_depth_m
        gseg = g.copy()
        gseg.loc[deep.to_numpy(), G] = np.nan
    blocks = block_vectors(gseg, s.block_min)
    if len(blocks) < 2:
        raise ValueError("record too short for detection")
    n_cls = len(s.depth_edges_m) + 1
    x = blocks[G].to_numpy()
    bcls = depth_classes(blocks["depth"], s.depth_edges_m)
    bcls[bcls < 0] = n_cls
    cps, var, penalty, off = segment_blocks(x, bcls, s)
    xa = x - off[bcls]
    log.info(f"{len(blocks)} blocks of {s.block_min} min; {len(cps)} changepoints")

    # Evidence per changepoint: cost removed by splitting the union of its two segments.
    pre = _Prefix(xa / math.sqrt(var))
    edges = [0, *cps, len(x)]
    evidence = [
        float(
            pre.cost(edges[i], edges[i + 2])
            - pre.cost(edges[i], edges[i + 1])
            - pre.cost(edges[i + 1], edges[i + 2])
        )
        / penalty
        for i in range(len(cps))
    ]

    # Place each changepoint to the minute and bootstrap its time.
    minutes = block_vectors(gseg, 1)
    mcls = depth_classes(minutes["depth"], s.depth_edges_m)
    mcls[mcls < 0] = n_cls
    minutes = minutes[G] - off[mcls]
    coarse = [blocks.index[i] for i in cps]
    start, end = g.index[0], g.index[-1] + pd.Timedelta(seconds=1)
    window = pd.Timedelta(hours=s.refine_window_h)
    times: list[pd.Timestamp] = []
    cis: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    support: list[float] = []
    for i, t in enumerate(coarse):
        lo = max(t - window, coarse[i - 1] if i > 0 else start)
        hi = min(t + window, coarse[i + 1] if i + 1 < len(coarse) else end)
        w = minutes[(minutes.index >= lo) & (minutes.index < hi)]
        k, _ = best_split(w.to_numpy(), s.block_min)
        if k < 0:
            times.append(t)
            cis.append((t, t))
            support.append(math.nan)
            continue
        boot = split_bootstrap(w.to_numpy(), k, s.block_min, s.boot_block_min, s.bootstrap, rng)
        ns = w.index.as_unit("ns").asi8
        tb = ns[boot]
        q = np.percentile(tb, [2.5, 97.5])
        times.append(w.index[k])
        cis.append(
            (
                pd.Timestamp(int(q[0]), tz="UTC").floor("min"),
                pd.Timestamp(int(q[1]), tz="UTC").ceil("min"),
            )
        )
        support.append(float(np.mean(np.abs(tb - ns[k]) <= 30 * 60 * 10**9)))

    # Segments, each with its mount.
    starts, ends = [start, *times], [*times, end]
    segments: list[Segment] = []
    for a, b in zip(starts, ends, strict=True):
        fit = fit_yaw(g[(g.index >= a) & (g.index < b)], s, rng)
        segments.append(Segment(start=a, end=b, **fit))

    # Mean direction per segment with the depth posture taken out, for the step angles.
    level = [
        minutes[(minutes.index >= a) & (minutes.index < b)].to_numpy().mean(axis=0)
        for a, b in zip(starts, ends, strict=True)
    ]

    # Check each changepoint.
    found: list[Changepoint] = []
    span, guard = pd.Timedelta(hours=s.check_window_h), pd.Timedelta(minutes=s.check_guard_min)
    for i, t in enumerate(times):
        before, after = segments[i], segments[i + 1]
        step = (after.yaw_deg - before.yaw_deg + 180.0) % 360.0 - 180.0
        if math.isnan(step):
            kind = "unresolved"
        else:
            kind = "turn" if abs(step) >= s.yaw_tol_deg else "tilt"
        wb = g[(g.index >= max(before.start, t - span)) & (g.index < t - guard)]
        wa = g[(g.index >= t + guard) & (g.index < min(after.end, t + span))]
        ab, vb, nb = sign_and_speed(wb, before.rotation, s)
        aa, va, na = sign_and_speed(wa, after.rotation, s)
        a0, _, _ = sign_and_speed(wa, before.rotation, s)
        found.append(
            Changepoint(
                time=t,
                ci=cis[i],
                support=support[i],
                evidence=evidence[i],
                angle_deg=_angle(level[i], level[i + 1]),
                yaw_step_deg=step,
                kind=kind,
                agree_before=ab,
                agree_after=aa,
                agree_after_old_mount=a0,
                speed_before=vb,
                speed_after=va,
                steep_before=nb,
                steep_after=na,
            )
        )
    return Detection(
        segments=segments,
        changepoints=found,
        blocks=len(blocks),
        noise_deg=math.degrees(math.sqrt(3 * var)),
        settings=s,
        posture_deg=[
            math.degrees(math.asin(min(1.0, float(np.linalg.norm(o))))) if n >= 6 else None
            for o, n in zip(off[:n_cls], np.bincount(bcls, minlength=n_cls + 1), strict=False)
        ],
    )


# --- Reporting -----------------------------------------------------------------------------


def _hm(t: pd.Timestamp) -> str:
    return f"{t:%m-%d %H:%M}"


def _yaw(v: float) -> str:
    return "  -" if math.isnan(v) else f"{v:3.0f}"


def _mount_angles(segs: list[Segment], yaw_deg: float) -> tuple[float, float]:
    """Attachment roll and pitch (deg) of one mount spanning these segments, from their
    count-weighted mean gravity, as Lab Mode would compute them after this yaw."""
    n = sum(g.count for g in segs)
    if n == 0 or math.isnan(yaw_deg):
        return math.nan, math.nan
    mean = sum((g.mean_g * g.count for g in segs), np.zeros(3)) / n
    _, roll, pitch = mount_rotation(mean, yaw_deg)
    return math.degrees(roll), math.degrees(pitch)


def proposal_yaml(det: Detection, include_tilts: bool = False) -> str:
    """The ``calibration`` block to paste into a run config: mount_yaw_deg for the first
    segment and one mount_segments entry per turn (tilts and unresolved changepoints are
    entries only with include_tilts, else commented out). Each entry carries its mount's
    attachment angles as locked_attachment_*_deg for Simulation Mode (Lab Mode fits its own);
    the first mount's are given as comments, since the top-level keys also serve runs
    without moves."""
    first = det.segments[0]
    on = [cp.kind == "turn" or include_tilts for cp in det.changepoints]
    # Each mount spans its first segment and the following ones up to the next entry.
    starts = [0] + [i + 1 for i, v in enumerate(on) if v]
    spans = dict(zip(starts, itertools.pairwise([*starts, len(det.segments)]), strict=True))

    def angles(i: int) -> tuple[float, float]:
        """Mount angles for an entry starting at segment i; a commented-out entry gets its
        own segment's, as it would if switched on."""
        if i in spans:
            a, b = spans[i]
            return _mount_angles(det.segments[a:b], det.segments[i].yaw_deg)
        return det.segments[i].attachment_roll_deg, det.segments[i].attachment_pitch_deg

    lines = ["calibration:"]
    if math.isnan(first.yaw_deg):
        lines.append("  # mount_yaw_deg: not resolved (too few steep records)")
    else:
        lines.append(
            f"  mount_yaw_deg: {first.yaw_deg:.1f}  # to {_hm(first.end)} UTC; "
            f"95% {first.yaw_ci[0]:.0f} to {first.yaw_ci[1]:.0f}; r {first.r:+.2f}"
        )
    roll0, pitch0 = angles(0)
    if not math.isnan(roll0):
        lines += [
            f"  # locked_attachment_roll_deg: {roll0:.1f}  # first mount, for Simulation Mode",
            f"  # locked_attachment_pitch_deg: {pitch0:.1f}",
        ]
    entries: list[str] = []
    for i, (cp, seg) in enumerate(zip(det.changepoints, det.segments[1:], strict=True)):
        mark = "" if on[i] else "# "
        yaw = seg.yaw_deg if not math.isnan(seg.yaw_deg) else 0.0
        note = (
            f"{cp.kind}, 95% {cp.ci[0]:%m-%d %H:%M} to {cp.ci[1]:%m-%d %H:%M}, "
            f"{cp.angle_deg:.0f} deg, {cp.verdict}"
        )
        yaw_note = (
            "yaw not resolved"
            if math.isnan(seg.yaw_deg)
            else f"95% {seg.yaw_ci[0]:.0f} to {seg.yaw_ci[1]:.0f}; r {seg.r:+.2f}"
        )
        entries += [
            f'    {mark}- start_utc: "{cp.time:%Y-%m-%dT%H:%M:%SZ}"  # {note}',
            f"    {mark}  mount_yaw_deg: {yaw:.1f}  # {yaw_note}",
        ]
        roll, pitch = angles(i + 1)
        if not math.isnan(roll):
            entries += [
                f"    {mark}  locked_attachment_roll_deg: {roll:.1f}  # Simulation Mode",
                f"    {mark}  locked_attachment_pitch_deg: {pitch:.1f}",
            ]
    lines.append("  mount_segments:" if any(on) else "  mount_segments: []")
    lines += entries
    return "\n".join(lines)


def _posture_line(det: Detection) -> str:
    s = det.settings
    if not s.posture_by_depth:
        return "Posture by depth: off"
    edges = [0.0, *s.depth_edges_m]
    names = [f"{a:g}-{b:g} m" for a, b in itertools.pairwise(edges)] + [f">{edges[-1]:g} m"]
    parts = [
        f"{n} {'-' if v is None else f'{v:.0f}'}"
        for n, v in zip(names, det.posture_deg, strict=False)
    ]
    return "Posture offset by depth (deg from the most common class): " + ", ".join(parts)


def evidence_table(det: Detection) -> str:
    """Plain-text tables of the segments and changepoints."""
    s = det.settings
    out = [
        f"Blocks: {det.blocks} of {s.block_min} min; long-run noise {det.noise_deg:.1f} deg; "
        f"penalty {s.penalty:g} x ln(blocks); min segment {s.min_segment_h:g} h"
        + ("" if s.max_depth_m is None else f"; records to {s.max_depth_m:g} m only"),
        _posture_line(det),
        "",
        "Segments (mean gravity in the tag frame after sensor_signs; yaw in the sim's "
        "mount_yaw_deg convention)",
        "start        end            hours   gx     gy     gz    yaw  95%        r      steep"
        "   att roll  att pitch",
    ]
    for g in det.segments:
        ci = "    -    " if math.isnan(g.yaw_ci[0]) else f"{g.yaw_ci[0]:3.0f} to {g.yaw_ci[1]:3.0f}"
        out.append(
            f"{_hm(g.start)}  {_hm(g.end)}  {g.hours:7.1f}  {g.gravity[0]:+.2f}  "
            f"{g.gravity[1]:+.2f}  {g.gravity[2]:+.2f}  {_yaw(g.yaw_deg)}  {ci}  "
            f"{g.r:+.2f}  {g.steep:8d}  {g.attachment_roll_deg:+8.1f}  "
            f"{g.attachment_pitch_deg:+8.1f}"
        )
    out += [
        "",
        "Changepoints (agreement: share of steep records whose pitch has the climb's sign; "
        "speed: median climb / sin(pitch), m/s; old: after side under the before mount)",
        "time (UTC)   95% interval                support  evidence  angle  yaw step  kind  "
        "    agree before/after/old  speed before/after  verdict",
    ]
    for c in det.changepoints:
        out.append(
            f"{_hm(c.time)}  {_hm(c.ci[0])} to {_hm(c.ci[1])}  {c.support:7.2f}  "
            f"{c.evidence:8.1f}  {c.angle_deg:5.0f}  {c.yaw_step_deg:+8.0f}  {c.kind:10s}"
            f"{c.agree_before:4.2f} / {c.agree_after:4.2f} / {c.agree_after_old_mount:4.2f}"
            f"      {c.speed_before:4.2f} / {c.speed_after:4.2f}       {c.verdict}"
        )
    if not det.changepoints:
        out.append("(none)")
    return "\n".join(out)


def detection_dict(det: Detection) -> dict[str, Any]:
    """JSON-ready form of a detection."""

    def iso(t: pd.Timestamp) -> str:
        return f"{t:%Y-%m-%dT%H:%M:%SZ}"

    def num(v: float) -> float | None:
        return None if math.isnan(v) else round(v, 4)

    return {
        "blocks": det.blocks,
        "noise_deg": num(det.noise_deg),
        "posture_deg": [None if v is None else round(v, 2) for v in det.posture_deg],
        "settings": vars(det.settings),
        "segments": [
            {
                "start_utc": iso(g.start),
                "end_utc": iso(g.end),
                "hours": round(g.hours, 3),
                "gravity": [round(float(v), 4) for v in g.gravity],
                "mount_yaw_deg": num(g.yaw_deg),
                "yaw_ci_deg": [num(v) for v in g.yaw_ci],
                "r": num(g.r),
                "steep": g.steep,
                "attachment_roll_deg": num(g.attachment_roll_deg),
                "attachment_pitch_deg": num(g.attachment_pitch_deg),
            }
            for g in det.segments
        ],
        "changepoints": [
            {
                "start_utc": iso(c.time),
                "ci_utc": [iso(c.ci[0]), iso(c.ci[1])],
                "support": num(c.support),
                "evidence": num(c.evidence),
                "angle_deg": num(c.angle_deg),
                "yaw_step_deg": num(c.yaw_step_deg),
                "kind": c.kind,
                "verdict": c.verdict,
                "agree_before": num(c.agree_before),
                "agree_after": num(c.agree_after),
                "agree_after_old_mount": num(c.agree_after_old_mount),
                "speed_before_m_s": num(c.speed_before),
                "speed_after_m_s": num(c.speed_after),
                "steep_before": c.steep_before,
                "steep_after": c.steep_after,
            }
            for c in det.changepoints
        ],
    }
