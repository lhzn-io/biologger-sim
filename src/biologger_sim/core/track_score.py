# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Track skill score: a placed track against what is known independently of it.

Fix misses, the space-time prism, implied speed over ground and, with a DEM, the seafloor; see
:ref:`scoring-a-track` for each metric. Lengths are meters north and east of the start fix.
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from biologger_sim.core import provenance
from biologger_sim.core.georef import EARTH_RADIUS_M

SCHEMA = "track-score-v1"
BY = "score-track"
# As the portal's compare page: a sample is below the seafloor only past this margin (30 m DEM
# cells, a depth sensor good to about a meter).
BELOW_FLOOR_MARGIN_M = 10.0
SPEED_WINDOW_S = 60.0
# A fix up to this far outside the track's time span is compared with the first or last sample
# (records often start after the release fix and end a second before the pop-up fix).
FIX_OUTSIDE_TRACK_S = 600.0
# Samples nearer a fix than this do not set the required speed (meters over a second dominate).
REQUIRED_SPEED_MIN_DT_S = 60.0


@dataclass(frozen=True)
class ScoreFix:
    """A known position: time (Unix s), north/east (m from the start fix), and its 1-sigma
    error (m) where known. ``used`` marks a fix the placement used (pinned to it)."""

    kind: str
    t: float
    north: float
    east: float
    error_m: float | None = None
    used: bool = False


@dataclass(frozen=True)
class Dem:
    """A DEM crop: elevation (m, positive up), row 0 at the north edge; NaN marks no data."""

    grid: NDArray[np.float32]
    width: int
    height: int
    bounds: tuple[float, float, float, float]  # west, south, east, north (degrees)

    @classmethod
    def read(cls, directory: Path) -> Dem:
        """``meta.json`` and ``elevation.bin`` (Float32, little-endian), as topobathykit serves
        them and the hub caches them."""
        meta = json.loads((directory / "meta.json").read_text())
        width, height = int(meta["width"]), int(meta["height"])
        grid = np.fromfile(directory / "elevation.bin", dtype="<f4")
        if grid.size != width * height:
            raise ValueError(f"{directory}: elevation.bin does not match meta.json")
        w, s, e, n = (float(v) for v in meta["bounds"])
        return cls(grid=grid, width=width, height=height, bounds=(w, s, e, n))

    def elevation(self, lat: NDArray[np.float64], lon: NDArray[np.float64]) -> NDArray[np.float64]:
        """Elevation at each point, bilinear between cell centers; NaN outside or over no data."""
        w, s, e, n = self.bounds
        # Fractional cell index, 0 at the first cell's center (hence the half cell).
        fx = (lon - w) / (e - w) * self.width - 0.5
        fy = (n - lat) / (n - s) * self.height - 0.5
        inside = (fx >= 0) & (fy >= 0) & (fx <= self.width - 1) & (fy <= self.height - 1)
        out = np.full(lat.shape, np.nan)
        fx, fy = fx[inside], fy[inside]
        x0 = np.floor(fx).astype(np.intp)
        y0 = np.floor(fy).astype(np.intp)
        x1 = np.minimum(x0 + 1, self.width - 1)
        y1 = np.minimum(y0 + 1, self.height - 1)
        ax, ay = fx - x0, fy - y0
        g = self.grid.astype(np.float64)  # row-major: cell (x, y) at y * width + x
        top = g[y0 * self.width + x0] * (1 - ax) + g[y0 * self.width + x1] * ax
        bottom = g[y1 * self.width + x0] * (1 - ax) + g[y1 * self.width + x1] * ax
        out[inside] = top * (1 - ay) + bottom * ay
        return out


def to_latlon(
    origin: tuple[float, float], north: NDArray[np.float64], east: NDArray[np.float64]
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Local north/east (m) to latitude/longitude, as GeoReference.to_latlon."""
    lat0, lon0 = origin
    lat = lat0 + np.degrees(north / EARTH_RADIUS_M)
    lon = lon0 + np.degrees(east / (EARTH_RADIUS_M * math.cos(math.radians(lat0))))
    return lat, lon


def path_length(north: NDArray[np.float64], east: NDArray[np.float64]) -> float:
    """Horizontal length of the track (m), over its finite samples."""
    ok = np.isfinite(north) & np.isfinite(east)
    return float(np.hypot(np.diff(north[ok]), np.diff(east[ok])).sum())


def outside_span(t: NDArray[np.float64], when: float) -> float:
    """How far ``when`` lies outside the span of ``t`` (s); 0 inside it."""
    return max(float(t[0]) - when, when - float(t[-1]), 0.0)


def position_at(
    t: NDArray[np.float64], north: NDArray[np.float64], east: NDArray[np.float64], when: float
) -> tuple[float, float] | None:
    """The track's position at ``when``, linear between samples and held at the first or last
    sample outside them; None more than :data:`FIX_OUTSIDE_TRACK_S` outside, or without
    positions."""
    ok = np.isfinite(north) & np.isfinite(east)
    if not ok.any() or outside_span(t[ok], when) > FIX_OUTSIDE_TRACK_S:
        return None
    return float(np.interp(when, t[ok], north[ok])), float(np.interp(when, t[ok], east[ok]))


def fix_misses(
    t: NDArray[np.float64],
    north: NDArray[np.float64],
    east: NDArray[np.float64],
    fixes: Sequence[ScoreFix],
) -> list[dict[str, Any]]:
    """Each fix's miss (m), in units of its 1-sigma error where known, and how far it lies
    outside the track's time span (s)."""
    ok = np.isfinite(north) & np.isfinite(east)
    out = []
    for f in fixes:
        at = position_at(t, north, east, f.t)
        miss = None if at is None else math.hypot(at[0] - f.north, at[1] - f.east)
        sigma = None if miss is None or not f.error_m else miss / f.error_m
        gap = outside_span(t[ok], f.t) if ok.any() else None
        out.append(
            {
                "kind": f.kind,
                "t": f.t,
                "used": f.used,
                "outside_track_s": gap,
                "miss_m": miss,
                "miss_sigma": sigma,
            }
        )
    return out


def prism(
    t: NDArray[np.float64],
    north: NDArray[np.float64],
    east: NDArray[np.float64],
    start: ScoreFix,
    end: ScoreFix | None,
    v_max: float,
) -> dict[str, float | None]:
    """Share of samples between the fixes outside the space-time prism at ``v_max``, and the
    smallest bound the track keeps to (``required_speed_m_s``)."""
    ok = np.isfinite(north) & np.isfinite(east) & (t >= start.t)
    if end is not None:
        ok &= t <= end.t
    if not ok.any():
        return {"outside_share": None, "required_speed_m_s": None}
    tt, nn, ee = t[ok], north[ok], east[ok]
    d0 = np.hypot(nn - start.north, ee - start.east)
    dt0 = tt - start.t
    # Inside: within v_max x elapsed time of the start fix (1 m slack for rounding) ...
    outside = d0 > v_max * dt0 + 1.0
    far0 = dt0 >= REQUIRED_SPEED_MIN_DT_S
    needs = [float(np.max(d0[far0] / dt0[far0]))] if far0.any() else []
    if end is not None:
        d1 = np.hypot(nn - end.north, ee - end.east)
        dt1 = end.t - tt
        # ... and within v_max x remaining time of the end fix.
        outside |= d1 > v_max * dt1 + 1.0
        far1 = dt1 >= REQUIRED_SPEED_MIN_DT_S
        if far1.any():
            needs.append(float(np.max(d1[far1] / dt1[far1])))
    return {
        "outside_share": float(outside.mean()),
        "required_speed_m_s": max(needs) if needs else None,
    }


def window_speeds(
    t: NDArray[np.float64], north: NDArray[np.float64], east: NDArray[np.float64]
) -> NDArray[np.float64]:
    """Net horizontal speed over ground (m/s) in consecutive :data:`SPEED_WINDOW_S` windows;
    a window that spans a gap (over 1.5 windows) is left out."""
    ok = np.isfinite(north) & np.isfinite(east)
    tt, nn, ee = t[ok], north[ok], east[ok]
    speeds = []
    i = 0
    while i < len(tt) - 1:
        # Non-overlapping: each window starts where the last one ended.
        j = int(np.searchsorted(tt, tt[i] + SPEED_WINDOW_S))
        if j >= len(tt):
            break
        span = tt[j] - tt[i]
        if span <= 1.5 * SPEED_WINDOW_S:
            speeds.append(math.hypot(nn[j] - nn[i], ee[j] - ee[i]) / span)
        i = j
    return np.asarray(speeds, dtype=np.float64)


def seafloor(
    origin: tuple[float, float],
    north: NDArray[np.float64],
    east: NDArray[np.float64],
    depth: NDArray[np.float64],
    dem: Dem,
) -> dict[str, float | None]:
    """Share of DEM-covered samples more than :data:`BELOW_FLOOR_MARGIN_M` below the seafloor,
    the deepest (m below it), and the share of samples the DEM covers."""
    ok = np.isfinite(north) & np.isfinite(east) & np.isfinite(depth)
    if not ok.any():
        return {"below_share": None, "below_max_m": None, "covered_share": 0.0}
    lat, lon = to_latlon(origin, north[ok], east[ok])
    elev = dem.elevation(lat, lon)
    covered = np.isfinite(elev)
    under = depth[ok][covered] + elev[covered]  # elevation is negative below sea level
    below = under > BELOW_FLOOR_MARGIN_M
    return {
        "below_share": float(below.mean()) if covered.any() else None,
        "below_max_m": float(np.max(under[below])) if below.any() else 0.0,
        "covered_share": float(covered.mean()),
    }


def score(
    t: NDArray[np.float64],
    north: NDArray[np.float64],
    east: NDArray[np.float64],
    depth: NDArray[np.float64],
    origin: tuple[float, float],
    fixes: Sequence[ScoreFix],
    v_max: float,
    dem: Dem | None = None,
) -> dict[str, Any]:
    """One track's score: ``metrics`` (provenance metrics by ``score-track``) and ``fixes``
    (each fix's miss). ``t`` is Unix seconds."""
    start = next(f for f in fixes if f.kind == "start")
    end = next((f for f in fixes if f.kind == "end"), None)
    misses = fix_misses(t, north, east, fixes)
    length = path_length(north, east)
    end_miss = next((m["miss_m"] for m in misses if m["kind"] == "end"), None)
    interior = [m for m, f in zip(misses, fixes, strict=True) if f.kind not in ("start", "end")]
    # Only a fix the placement did not pin to tests the track.
    held = [m["miss_m"] for m in interior if not m["used"] and m["miss_m"] is not None]
    box = prism(t, north, east, start, end, v_max)
    speeds = window_speeds(t, north, east)

    def pct(q: float) -> float | None:
        return float(np.percentile(speeds, q)) if speeds.size else None

    def metric(name: str, value: float | None, unit: str) -> dict[str, Any]:
        return provenance.metric(name, value, unit, by=BY)

    metrics = [
        metric("path_length", length, "m"),
        metric("end_fix_miss", end_miss, "m"),
        metric(
            "end_fix_miss_pct_path",
            None if end_miss is None or length <= 0 else 100.0 * end_miss / length,
            "%",
        ),
        metric("interior_fix_miss_median", float(np.median(held)) if held else None, "m"),
        metric("interior_fix_count", float(len(held)), ""),
        metric("prism_outside_share", box["outside_share"], ""),
        metric("required_speed", box["required_speed_m_s"], "m/s"),
        metric("speed_p50", pct(50), "m/s"),
        metric("speed_p95", pct(95), "m/s"),
        metric("speed_max", float(np.max(speeds)) if speeds.size else None, "m/s"),
        metric(
            "speed_over_bound_share",
            float((speeds > v_max).mean()) if speeds.size else None,
            "",
        ),
    ]
    if dem is not None:
        floor = seafloor(origin, north, east, depth, dem)
        metrics += [
            metric("below_seafloor_share", floor["below_share"], ""),
            metric("below_seafloor_max", floor["below_max_m"], "m"),
            metric("dem_covered_share", floor["covered_share"], ""),
        ]
    return {"metrics": metrics, "fixes": misses}
