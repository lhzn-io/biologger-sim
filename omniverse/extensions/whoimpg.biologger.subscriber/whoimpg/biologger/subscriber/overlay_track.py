# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""The trail drawn as a screen-space line instead of USD tubes.

With ``look/trailOverlay`` on (the HUD's "Trail as overlay" box), each animal's whole trail,
up to the animal as drawn, is an omni.ui.scene polyline a constant few pixels wide in the
viewport's own scene view, and the USD tubes are hidden. The path tracer then draws no
trail at all.

The line follows biologger-portal's 3D view (web/src/viewer/detail.ts). It runs through one
point per ``BASE_STEP_S`` of record, which turns tight turning into straight chords. Once
the path over one such step spans ``DETAIL_ON_PX`` on screen at the animal, the
``DETAIL_HALF_S`` either side of the animal are drawn through one point per
``DETAIL_STEP_S`` instead, until that size drops under ``DETAIL_OFF_PX``. The stretch is
kept while the animal stays within its middle half, so it is not rebuilt every frame.

Two sets of curves per animal: the whole baked segments before the detail stretch (or before
the animal's segment), rebuilt only when that set changes, and the rest up to the animal,
rebuilt when the animal moves. Each point's color is the mean ODBA over the samples up to
the next point.

The overlay has no depth test: it draws over the seafloor, the surface and the animal. So
it does not cross the animal, the line stops short of the animal's position (its tag point)
by the model's reach from the tag point to its far end (``AnimalTrail.trim_cm``), plus the
distance the animal moves on screen in ``RENDER_LAG_S``: the renderer shows the animal a few
frames after the overlay draws for the same time. It is not in renderer captures
(``/agent/capture``) either.

Kit imports are deferred, so the array helpers can be unit tested outside Kit.
"""

from __future__ import annotations

import contextlib
import math
import time
from dataclasses import dataclass
from typing import Any

import numpy as np

# Portal values (detail.ts), in record seconds and screen pixels
BASE_STEP_S = 25.0  # one point per 25 s: about 6,300 points for a 44 h record
DETAIL_STEP_S = 2.0
DETAIL_HALF_S = 900.0
DETAIL_ON_PX = 6.0
DETAIL_OFF_PX = 4.0
# Points per omni.ui.scene curve. A thick polyline takes about 4 ImGui vertices per point,
# and one 26,000-point curve on screen at once crashed Kit in ImDrawList::AddPolyline
# (ImGui's 16-bit vertex index allows 65,535 vertices per draw command)
CHUNK_POINTS = 4000
# Points per span of the Catmull-Rom spline drawn through the stretch up to the animal
SPLINE_SUBDIVISIONS = 6
# Record seconds before the newest sample redrawn every frame (the head); the rest of the
# stretch is redrawn once per bin. Must exceed BASE_STEP_S, so body bins are complete
HEAD_S = 60.0
# Wall seconds the rendered animal trails the overlay; the trim grows by the animal's
# on-screen speed times this. SPEED_TAU_S smooths that speed; a step longer than
# SPEED_JUMP_CM (a scrub or a jump to a time) is not motion and is skipped
RENDER_LAG_S = 0.25
SPEED_TAU_S = 0.3
SPEED_JUMP_CM = 1000.0
THICKNESS_PX = 2.0
FRAME_NAME = "whoimpg.biologger.overlay_track"

Arrays = tuple[np.ndarray, np.ndarray, np.ndarray]  # times (n,), positions (n, 3), ODBA (n,)


@dataclass
class AnimalTrail:
    """One animal's trail as the overlay takes it (positions in scene cm, unexaggerated)."""

    segments: list[Arrays]  # baked segments, in time order; each starts with the last's end
    active: Arrays  # samples since the last bake (starts with the last segment's end)
    cutoff: float | None  # timeline mode: the replay time (record seconds); live: None
    center: float  # the animal's time as drawn
    tip: np.ndarray | None  # the animal's position as drawn, (3,)
    trim_cm: float = 0.0  # line left off before the tip (the model's reach); 0: none


def chunk_ranges(n: int, chunk: int) -> list[tuple[int, int]]:
    """``[a, b)`` ranges covering ``n`` points in pieces of at most ``chunk``; consecutive
    pieces share one point so the drawn line has no gaps. Nothing under 2 points."""
    chunk = max(chunk, 2)
    out = []
    a = 0
    while n - a >= 2:
        b = min(a + chunk, n)
        out.append((a, b))
        if b == n:
            break
        a = b - 1
    return out


def time_indices(ts: np.ndarray, step_s: float) -> np.ndarray:
    """Indices of the first sample in each ``step_s`` of record time (bins aligned to time
    zero, so neighbouring segments agree), and of the last sample."""
    n = len(ts)
    if n == 0:
        return np.empty(0, dtype=int)
    bins = np.floor(ts / step_s)
    idx = np.r_[0, np.flatnonzero(np.diff(bins)) + 1]
    if idx[-1] != n - 1:
        idx = np.r_[idx, n - 1]
    return np.asarray(idx, dtype=int)


def resample_indices(
    ts: np.ndarray, step_s: float, window: tuple[float, float] | None, detail_s: float
) -> np.ndarray:
    """``time_indices`` at ``step_s``, and at ``detail_s`` inside ``window`` (record times)."""
    idx = time_indices(ts, step_s)
    if window is None or len(ts) == 0:
        return idx
    lo, hi = np.searchsorted(ts, window[0]), np.searchsorted(ts, window[1], side="right")
    if hi - lo < 1:
        return idx
    fine = lo + time_indices(ts[lo:hi], detail_s)
    return np.union1d(idx, fine)


def block_means(values: np.ndarray, idx: np.ndarray) -> np.ndarray:
    """Mean of ``values`` over each block that starts at one index of ``idx`` and runs to
    the next (the last index is its own block), so a color shows its block's mean effort."""
    if len(idx) == 0:
        return np.empty(0)
    sums = np.add.reduceat(values, idx)
    counts = np.diff(np.r_[idx, len(values)])
    return np.asarray(sums / np.maximum(counts, 1), dtype=float)


def mean_points(pos: np.ndarray, idx: np.ndarray) -> np.ndarray:
    """Mean position (n, 3) over each block of ``idx`` (as ``block_means``), with the first
    and last samples kept exactly, so neighboring runs meet and the line ends at the end.
    A single raw sample per block would keep the depth sensor's steps as a saw-tooth."""
    if len(idx) == 0:
        return np.empty((0, 3))
    sums = np.add.reduceat(pos, idx, axis=0)
    counts = np.diff(np.r_[idx, len(pos)])
    out = np.asarray(sums / np.maximum(counts, 1)[:, None], dtype=float)
    out[0] = pos[idx[0]]
    out[-1] = pos[idx[-1]]
    return out


def catmull_rom(points: np.ndarray, colors: np.ndarray, sub: int) -> tuple[np.ndarray, np.ndarray]:
    """A uniform Catmull-Rom spline through ``points`` (n, 3), ``sub`` points per span (the
    first of each span is the point itself), ending at the last point. Each span keeps the
    color of its first point. The ends are extended by reflection."""
    n = len(points)
    if n < 2 or sub < 2:
        return points, colors
    ext = np.vstack([2.0 * points[0] - points[1], points, 2.0 * points[-1] - points[-2]])
    p0, p1, p2, p3 = (ext[i : i + n - 1][:, None, :] for i in range(4))
    t = (np.arange(sub) / sub)[None, :, None]
    curve = 0.5 * (
        2.0 * p1
        + (p2 - p0) * t
        + (2.0 * p0 - 5.0 * p1 + 4.0 * p2 - p3) * t**2
        + (3.0 * p1 - p0 - 3.0 * p2 + p3) * t**3
    )
    out = np.vstack([curve.reshape(-1, 3), points[-1:]])
    rgb = np.vstack([np.repeat(colors[:-1], sub, axis=0), colors[-1:]])
    return out, rgb


def split_body_head(
    p: np.ndarray, rgb: np.ndarray, tip: np.ndarray | None, sub: int, cut: int | None = None
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Splits resampled points ``p`` (bin means, the last one the newest sample) into a body
    and a head, each as (points, colors), splined with ``sub`` points per span when ``sub``
    is 2 or more.

    The body holds the first ``cut`` points (complete bins; default all but the last two),
    which stay put while samples arrive; the head runs from the body's end through the
    later complete bins to the newest sample and ``tip``. The still-filling bin's mean is
    left out of the head, so the head does not jitter."""
    if tip is not None:
        tip = np.asarray(tip, dtype=float).reshape(1, 3)
    empty = (np.empty((0, 3)), np.empty((0, 3)))
    cut = len(p) - 2 if cut is None else min(cut, len(p) - 2)
    if cut < 2:
        pts = p if tip is None else np.vstack([p, tip])
        cols = rgb if tip is None else np.vstack([rgb, rgb[-1:]])
        return (*empty, *catmull_rom(pts, cols, sub))
    body_p, body_c = catmull_rom(p[:cut], rgb[:cut], sub)
    head_p = np.vstack([p[cut - 2 : -2], p[-1:]] + ([] if tip is None else [tip]))
    head_c = np.vstack([rgb[cut - 2 : -2], rgb[-1:]] + ([] if tip is None else [rgb[-1:]]))
    if sub >= 2:
        # The span from p[-4] only gives the spline its tangent at p[-3]; drop it
        head_p, head_c = catmull_rom(head_p, head_c, sub)
        return body_p, body_c, head_p[sub:], head_c[sub:]
    return body_p, body_c, head_p[1:], head_c[1:]


def trim_end(
    points: np.ndarray, colors: np.ndarray, length: float
) -> tuple[np.ndarray, np.ndarray]:
    """Removes the last ``length`` of a line, measured along it, ending it at an
    interpolated point (empty if the line is shorter)."""
    if length <= 0.0 or len(points) < 2:
        return points, colors
    seg = np.linalg.norm(np.diff(points, axis=0), axis=1)
    s = np.concatenate([np.cumsum(seg[::-1])[::-1], [0.0]])
    keep = int(np.searchsorted(-s, -length, side="left"))  # points with s > length
    if keep == 0:
        return points[:0], colors[:0]
    k = keep - 1  # last kept point; the cut lies on the segment to point k + 1
    f = (s[k] - length) / max(s[k] - s[k + 1], 1e-12)
    end = points[k] + f * (points[k + 1] - points[k])
    return np.vstack([points[:keep], end]), np.vstack([colors[:keep], colors[k : k + 1]])


def smoothed_speed(speed: float, step_cm: float, dt_s: float) -> float:
    """Updates an exponentially smoothed speed (cm per wall second, time constant
    ``SPEED_TAU_S``) with a step of ``step_cm`` over ``dt_s``; jumps leave it unchanged."""
    if dt_s <= 0.0 or step_cm > SPEED_JUMP_CM:
        return speed
    a = 1.0 - math.exp(-dt_s / SPEED_TAU_S)
    return speed + a * (step_cm / dt_s - speed)


def want_detail(on: bool, path_px: float) -> bool:
    """Whether to draw the detail stretch, given whether it is drawn now and the size on
    screen (px) of the path over one base step at the animal (the gap between the two
    thresholds keeps it from flickering)."""
    if not math.isfinite(path_px):
        return on
    return path_px >= DETAIL_OFF_PX if on else path_px >= DETAIL_ON_PX


def keep_window(window: tuple[float, float], center: float, half: float) -> bool:
    """Whether ``window`` still serves the animal at ``center``: within its middle half."""
    return abs(center - (window[0] + window[1]) / 2) <= half / 2


def clip_arrays(arrays: Arrays, cutoff: float | None) -> Arrays:
    """The samples at or before ``cutoff`` (all of them for None)."""
    if cutoff is None:
        return arrays
    n = int(np.searchsorted(arrays[0], cutoff, side="right"))
    return arrays[0][:n], arrays[1][:n], arrays[2][:n]


def merge_arrays(parts: list[Arrays]) -> Arrays:
    """One time-ordered run from ``parts`` whose times may overlap (a baked segment and the
    active buffer share samples): sorted by time, each time kept once (its first sample)."""
    ts = np.concatenate([p[0] for p in parts])
    pos = np.concatenate([p[1] for p in parts])
    odba = np.concatenate([p[2] for p in parts])
    if len(ts) > 1 and not np.all(np.diff(ts) > 0):
        _, keep = np.unique(ts, return_index=True)  # sorted times, first occurrence
        ts, pos, odba = ts[keep], pos[keep], odba[keep]
    return ts, pos, odba


@dataclass
class _AnimalState:
    static: Any = None  # sc.Transform holding the whole baked segments' curves
    dynamic: Any = None  # sc.Transform holding the rest's complete bins
    head: Any = None  # sc.Transform holding the last complete bin to the animal
    body_key: Any = None
    static_key: Any = None
    dynamic_key: Any = None
    detail: bool = False
    window: tuple[float, float] | None = None
    static_points: int = 0
    dynamic_points: int = 0
    head_points: int = 0
    trim_cm: float = 0.0
    speed_cm_s: float = 0.0  # the tip's smoothed on-screen speed, per wall second
    last_tip: np.ndarray | None = None
    last_wall: float = 0.0


class OverlayTrack:
    """The viewport scene view that holds the overlay polylines."""

    def __init__(self, colors_fn: Any) -> None:
        self._colors = colors_fn  # ODBA (n,) -> RGB (n, 3)
        self._window: Any = None
        self._frame: Any = None
        self._view: Any = None
        # Base points of each baked segment, by id of its arrays (the arrays are held too,
        # so an id is never reused while cached)
        self._base: dict[int, tuple[Arrays, float, np.ndarray, np.ndarray]] = {}
        self._animals: dict[int, _AnimalState] = {}
        self.last_build_ms = 0.0

    @property
    def vertex_count(self) -> int:
        return sum(
            a.static_points + a.dynamic_points + a.head_points for a in self._animals.values()
        )

    @property
    def trim_cm(self) -> float:
        """The longest line length left off behind an animal in the last update."""
        return max((a.trim_cm for a in self._animals.values()), default=0.0)

    @property
    def detail(self) -> bool:
        return any(a.detail for a in self._animals.values())

    def update(self, animals: dict[int, AnimalTrail], vexag: float) -> None:
        """Draws each animal's trail; animals not listed are cleared."""
        if not self._ensure_view():
            return
        for eid in list(self._animals):
            if eid not in animals:
                self._clear_animal(self._animals.pop(eid))
        project = self._projector(vexag)
        for eid, trail in animals.items():
            self._update_animal(self._animal_state(eid), trail, vexag, project)

    # one animal ------------------------------------------------------------------------
    def _update_animal(
        self, st: _AnimalState, trail: AnimalTrail, vexag: float, project: Any
    ) -> None:
        segs = trail.segments
        ends = np.array([s[0][-1] for s in segs]) if segs else np.empty(0)
        # Segments wholly before the animal; the one it is in (or the active samples) is
        # drawn with the rest
        n_whole = (
            len(segs)
            if trail.cutoff is None
            else int(np.searchsorted(ends, trail.cutoff, side="right"))
        )
        split = (
            float(segs[n_whole][0][0])
            if n_whole < len(segs)
            else float(trail.active[0][0])
            if len(trail.active[0])
            else math.inf
        )

        st.detail = want_detail(st.detail, self._step_px(trail, segs, n_whole, vexag, project))
        if st.detail:
            if st.window is None or not keep_window(st.window, trail.center, DETAIL_HALF_S):
                st.window = (trail.center - DETAIL_HALF_S, trail.center + DETAIL_HALF_S)
            split = min(split, st.window[0])
        else:
            st.window = None
        k = int(np.searchsorted(ends, split, side="right"))
        k = min(k, n_whole)

        static_key = (vexag, k, id(segs[k - 1]) if k else 0)
        if static_key != st.static_key:
            t0 = time.perf_counter()
            st.static_key = static_key
            parts = [self._segment_base(s, vexag) for s in segs[:k]]
            pos = np.vstack([p for p, _ in parts]) if parts else np.empty((0, 3))
            rgb = np.vstack([c for _, c in parts]) if parts else np.empty((0, 3))
            st.static_points = self._draw(st.static, pos, rgb)
            self.last_build_ms = (time.perf_counter() - t0) * 1000.0

        # The rest, from the last whole segment's end to the animal
        rest = [clip_arrays(s, trail.cutoff) for s in segs[k:]] + [
            clip_arrays(trail.active, trail.cutoff)
        ]
        rest = [r for r in rest if len(r[0])]
        n_rest = sum(len(r[0]) for r in rest)
        tip = trail.tip
        now = time.perf_counter()
        if tip is not None and st.last_tip is not None:
            step = float(np.linalg.norm(np.asarray(tip) - st.last_tip))
            st.speed_cm_s = smoothed_speed(st.speed_cm_s, step, now - st.last_wall)
        st.last_tip = None if tip is None else np.asarray(tip, dtype=float).copy()
        st.last_wall = now
        trim = trail.trim_cm + RENDER_LAG_S * st.speed_cm_s if tip is not None else 0.0
        dynamic_key = (
            static_key,
            st.window,
            trail.cutoff,
            n_rest,
            None if tip is None else tuple(tip),
            round(trim, -1),  # 10 cm steps, so the margin settles to 0 once paused
        )
        if dynamic_key == st.dynamic_key:
            return
        st.dynamic_key = dynamic_key
        none = np.empty((0, 3))
        if not rest:
            st.body_key = None
            st.dynamic_points = self._draw(st.dynamic, none, none)
            st.head_points = self._draw(st.head, none, none)
            return
        ts, pos, odba = merge_arrays(rest)
        idx = resample_indices(ts, BASE_STEP_S, st.window, DETAIL_STEP_S)
        scale = np.array([1.0, vexag, 1.0])
        p = mean_points(pos, idx) * scale
        rgb = self._colors(block_means(odba, idx))
        sub = SPLINE_SUBDIVISIONS if st.window is not None else 1
        # Bins starting more than HEAD_S before the newest sample go in the body
        cut = int(np.searchsorted(ts[idx[:-1]], ts[-1] - HEAD_S, side="right"))
        body_p, body_c, head_p, head_c = split_body_head(
            p, rgb, None if tip is None else np.asarray(tip, dtype=float) * scale, sub, cut
        )
        # The body changes only when the cut moves to the next bin
        body_key = (static_key, st.window, cut, int(idx[0]), int(idx[min(cut, len(idx) - 1)]))
        if body_key != st.body_key:
            st.body_key = body_key
            st.dynamic_points = self._draw(st.dynamic, body_p, body_c)
        # No depth test: stop short of the animal so the line does not cross its body
        st.trim_cm = trim
        head_p, head_c = trim_end(head_p, head_c, st.trim_cm)
        st.head_points = self._draw(st.head, head_p, head_c)

    def _segment_base(self, seg: Arrays, vexag: float) -> tuple[np.ndarray, np.ndarray]:
        cached = self._base.get(id(seg))
        if cached is None or cached[0] is not seg or cached[1] != vexag:
            ts, pos, odba = seg
            idx = time_indices(ts, BASE_STEP_S)
            cached = (
                seg,
                vexag,
                mean_points(pos, idx) * np.array([1.0, vexag, 1.0]),
                self._colors(block_means(odba, idx)),
            )
            self._base[id(seg)] = cached
        return cached[2], cached[3]

    def _step_px(
        self, trail: AnimalTrail, segs: list[Arrays], n_whole: int, vexag: float, project: Any
    ) -> float:
        """Screen size (px) of the animal's path over the last ``BASE_STEP_S``."""
        if project is None or trail.tip is None:
            return math.nan
        # The samples around the animal: its own segment or the active ones, and the one before
        near = [s for s in segs[max(n_whole - 1, 0) : n_whole + 1]] + [trail.active]
        ts = np.concatenate([s[0] for s in near])
        pos = np.concatenate([s[1] for s in near])
        if len(ts) == 0:
            return math.nan
        i = int(np.clip(np.searchsorted(ts, trail.center - BASE_STEP_S), 0, len(ts) - 1))
        a = project(np.asarray(trail.tip, dtype=float) * np.array([1.0, vexag, 1.0]))
        b = project(pos[i] * np.array([1.0, vexag, 1.0]))
        if a is None or b is None:
            return math.nan
        return math.hypot(a[0] - b[0], a[1] - b[1])

    # drawing ---------------------------------------------------------------------------
    def _draw(self, container: Any, pos: np.ndarray, rgb: np.ndarray) -> int:
        import omni.ui.scene as sc

        container.clear()
        if len(pos) < 2:
            return 0
        rgba = np.hstack([rgb, np.ones((len(rgb), 1))])
        with container:
            for a, b in chunk_ranges(len(pos), CHUNK_POINTS):
                sc.Curve(
                    pos[a:b].tolist(),
                    colors=rgba[a:b].tolist(),
                    thicknesses=[THICKNESS_PX] * (b - a),
                    curve_type=sc.Curve.CurveType.LINEAR,
                    tessellation=2,
                )
        return len(pos)

    def _projector(self, vexag: float) -> Any:
        """World (scene cm, exaggerated) to viewport pixels, or None without a viewport."""
        try:
            from pxr import Gf

            api = self._window.viewport_api
            m = api.world_to_ndc
            w, h = api.resolution
        except Exception:
            return None

        def project(p: np.ndarray) -> tuple[float, float] | None:
            ndc = m.Transform(Gf.Vec3d(float(p[0]), float(p[1]), float(p[2])))
            if not (-1.0 <= ndc[2] <= 1.0):
                return None  # behind the camera or beyond the far plane
            return ndc[0] * w / 2.0, ndc[1] * h / 2.0

        return project

    def _animal_state(self, eid: int) -> _AnimalState:
        st = self._animals.get(eid)
        if st is None:
            import omni.ui.scene as sc

            st = _AnimalState()
            with self._view.scene:
                st.static = sc.Transform()
                st.dynamic = sc.Transform()
                st.head = sc.Transform()
            self._animals[eid] = st
        return st

    def _clear_animal(self, st: _AnimalState) -> None:
        for c in (st.static, st.dynamic, st.head):
            if c is not None:
                c.clear()
        st.static_key = st.dynamic_key = st.body_key = None
        st.static_points = st.dynamic_points = st.head_points = 0

    def _ensure_view(self) -> bool:
        if self._view is not None:
            return True
        import omni.ui.scene as sc
        from omni.kit.viewport.utility import get_active_viewport_window

        win = get_active_viewport_window()
        if win is None:
            return False
        self._window = win
        self._frame = win.get_frame(FRAME_NAME)
        with self._frame:
            self._view = sc.SceneView()
        win.viewport_api.add_scene_view(self._view)
        return True

    def clear(self) -> None:
        """Empties the overlay (the scene view stays attached)."""
        for st in self._animals.values():
            self._clear_animal(st)
            st.detail, st.window = False, None

    def destroy(self) -> None:
        if self._view is not None and self._window is not None:
            # The viewport may already be gone
            with contextlib.suppress(Exception):
                self._window.viewport_api.remove_scene_view(self._view)
            self._view.scene.clear()
        if self._frame is not None:
            self._frame.clear()
        self._view = self._frame = self._window = None
        self._animals.clear()
        self._base.clear()
