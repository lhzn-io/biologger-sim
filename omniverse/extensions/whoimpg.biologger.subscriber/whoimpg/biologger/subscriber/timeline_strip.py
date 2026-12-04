# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""The HUD timeline strip: the whole record as plots along the bottom of the viewport, with a
playhead that scrubs the replay.

Modeled on biologger-portal's studio strip. Each series is drawn as a band per pixel column,
from the lowest to the highest value among that column's samples, so a dive or a burst of
effort shows at any zoom. Depth is drawn downward, like a dive profile. The strip is drawn
once into an image (NumPy), so 4 million samples cost one texture upload, and redrawn only
when new samples arrive or the series shown change; the playhead is a separate marker moved
every frame. The strip is a borderless window kept along the bottom of the viewport window,
shown and hidden with the HUD.

Clicking or dragging on the plot sets the viewer's replay time (``set_replay_time``), not
Kit's timeline: moving Kit's timeline re-syncs the whole stage (about 2.4 s per move with the
30 m DEM). The play button advances the replay time at the chosen speed.

The HUD's readouts in replay come from ``history_readout`` here too, so the HUD and the
strip's readout agree at the playhead.

The functions above ``TimelineStrip`` use NumPy only, so they are tested without Kit.
"""

from __future__ import annotations

import math
import time
from bisect import bisect_right
from dataclasses import dataclass
from typing import Any

import numpy as np

RASTER_WIDTH = 1200  # image columns; the widget stretches it to the viewport's width
RASTER_HEIGHT = 72
PLOT_HEIGHT = 72  # pixels on screen
STRIP_MARGIN = 16
WINDOW_HEIGHT = 140  # the strip window: buttons, plot and time labels
REDRAW_S = 2.0  # at most this often while samples are still arriving
SPEED_WINDOW_S = 1.0  # speed is the distance moved over this window, so tag noise averages out
PLAY_SPEEDS = (1.0, 10.0, 60.0, 600.0)
BACKGROUND_RGBA = (0, 0, 0, 120)
# Light text on a near-black box, as the HUD's own text (omni.ui colors are 0xAABBGGRR)
TOOLTIP_STYLE = {
    "background_color": 0xF0181818,
    "border_color": 0xFF707070,
    "border_width": 1,
    "color": 0xFFEEEEEE,
    "font_size": 13,
    "padding": 6,
}


@dataclass(frozen=True)
class StripSeries:
    key: str
    label: str
    unit: str
    rgb: tuple[int, int, int]
    digits: int
    down: bool = False  # larger values drawn lower (depth)


# Colors match the portal's studio strip (Tailwind 400s)
SERIES = (
    StripSeries("depth", "depth", "m", (96, 165, 250), 0, down=True),
    StripSeries("odba", "ODBA", "", (250, 204, 21), 2),
    StripSeries("speed", "speed", "m/s", (52, 211, 153), 2),
    StripSeries("pitch", "pitch", "°", (244, 114, 182), 0),
    StripSeries("roll", "roll", "°", (167, 139, 250), 0),
)
DEFAULT_SHOWN = ("depth",)


class HistoryArrays:
    """NumPy copies of an animal's sample history (lists ``times``, ``pos`` as (x, y, depth)
    in meters, ``rot`` as (roll, pitch, heading) in degrees, ``odba``), extended by only the
    samples added since the last call: converting 4 million tuples at once takes seconds.
    The lists may be mid-append, so all are cut to the shortest. A different history object
    or a shorter one starts over."""

    def __init__(self) -> None:
        self._hist: dict | None = None
        self._n = 0
        self._t = np.empty(0)
        self._pos = np.empty((0, 3))
        self._rot = np.empty((0, 2))
        self._odba = np.empty(0)

    def update(self, hist: dict) -> int:
        """Brings the copies up to date; returns the sample count."""
        n = min(len(hist["times"]), len(hist["pos"]), len(hist["rot"]), len(hist["odba"]))
        if hist is not self._hist or n < self._n:
            self._hist, self._n = hist, 0
        if n > self._n:
            if n > len(self._t):
                cap = max(n, 2 * len(self._t), 1024)
                self._t = np.resize(self._t, cap)
                self._pos = np.resize(self._pos, (cap, 3))
                self._rot = np.resize(self._rot, (cap, 2))
                self._odba = np.resize(self._odba, cap)
            a, k = self._n, n - self._n
            self._t[a:n] = np.fromiter(hist["times"][a:n], dtype=np.float64, count=k)
            self._pos[a:n] = np.array(hist["pos"][a:n], dtype=np.float64).reshape(k, 3)
            self._rot[a:n] = np.array(
                [(r[0], r[1]) if len(r) > 1 else (math.nan, math.nan) for r in hist["rot"][a:n]],
                dtype=np.float64,
            ).reshape(k, 2)
            self._odba[a:n] = np.fromiter(hist["odba"][a:n], dtype=np.float64, count=k)
            self._n = n
        return self._n

    def arrays(self, t0: float, with_speed: bool) -> dict[str, np.ndarray]:
        """Times (s from ``t0``) and the series in SERIES (speed only when asked for: it is
        the one computed over the whole record)."""
        n = self._n
        t = self._t[:n] - t0
        out = {
            "t": t,
            "depth": self._pos[:n, 2],
            "odba": self._odba[:n],
            "roll": self._rot[:n, 0],
            "pitch": self._rot[:n, 1],
        }
        out["speed"] = window_speed(t, self._pos[:n]) if with_speed else np.full(n, np.nan)
        return out


def window_speed(t: np.ndarray, pos: np.ndarray, window_s: float = SPEED_WINDOW_S) -> np.ndarray:
    """3D speed (m/s) at each sample over the preceding ``window_s``; NaN before a full window."""
    n = len(t)
    speed = np.full(n, np.nan)
    if n < 2:
        return speed
    j = np.searchsorted(t, t - window_s, side="right") - 1  # last sample at least window_s back
    ok = j >= 0
    i = np.nonzero(ok)[0]
    dt = t[i] - t[j[ok]]
    d = np.linalg.norm(pos[i] - pos[j[ok]], axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        speed[i] = np.where(dt > 0, d / dt, np.nan)
    return speed


def column_envelope(
    t: np.ndarray, values: np.ndarray, t_end: float, width: int
) -> tuple[np.ndarray, np.ndarray]:
    """Lowest and highest value (NaN where empty) in each of ``width`` equal time columns
    from 0 to ``t_end``. ``t`` must be sorted."""
    lo = np.full(width, np.nan)
    hi = np.full(width, np.nan)
    keep = np.isfinite(values)
    t, values = t[keep], values[keep]
    if len(t) == 0 or t_end <= 0:
        return lo, hi
    col = np.clip((t / t_end * width).astype(np.int64), 0, width - 1)
    starts = np.r_[0, np.nonzero(np.diff(col))[0] + 1]
    cols = col[starts]
    lo[cols] = np.minimum.reduceat(values, starts)
    hi[cols] = np.maximum.reduceat(values, starts)
    return lo, hi


def _to_row(v: np.ndarray, vmin: float, span: float, down: bool, height: int) -> np.ndarray:
    """Image row (0 at the top) of each value on a scale from vmin to vmin + span, 2 pixels
    clear of the edges; larger values lower when ``down``."""
    pad = 2
    f = (v - vmin) / span
    f = f if down else 1.0 - f
    return pad + f * (height - 1 - 2 * pad)


def rasterize(
    arrays: dict[str, np.ndarray],
    shown: tuple[str, ...],
    width: int = RASTER_WIDTH,
    height: int = RASTER_HEIGHT,
) -> np.ndarray:
    """The strip image, RGBA uint8 (height, width, 4): each shown series a band per column on
    its own vertical scale, drawn in SERIES order over a translucent background."""
    img = np.empty((height, width, 4), dtype=np.uint8)
    img[:] = BACKGROUND_RGBA
    t = arrays["t"]
    if len(t) == 0:
        return img
    t_end = float(t[-1]) if t[-1] > 0 else 1.0
    rows = np.arange(height)[:, None]
    for s in SERIES:
        if s.key not in shown:
            continue
        values = arrays[s.key]
        lo, hi = column_envelope(t, values, t_end, width)
        finite = values[np.isfinite(values)]
        if len(finite) == 0:
            continue
        vmin, vmax = float(finite.min()), float(finite.max())
        span = vmax - vmin if vmax > vmin else 1.0
        a, b = (_to_row(v, vmin, span, s.down, height) for v in (lo, hi))
        top = np.floor(np.fmin(a, b))
        bottom = np.ceil(np.fmax(a, b))
        mask = (rows >= top[None, :]) & (rows <= bottom[None, :])  # NaN columns stay False
        img[mask] = (*s.rgb, 235)
    return img


def fraction_of(t_s: float, t_end: float) -> float:
    """Playhead position (0 to 1) of ``t_s`` seconds in a record ending at ``t_end``."""
    return 0.0 if t_end <= 0 else min(max(t_s / t_end, 0.0), 1.0)


def value_at(arrays: dict[str, np.ndarray], key: str, t_s: float) -> float:
    """The series value at the last sample at or before ``t_s`` (NaN before the first)."""
    t = arrays["t"]
    i = int(np.searchsorted(t, t_s, side="right")) - 1
    return float(arrays[key][i]) if 0 <= i < len(t) else math.nan


@dataclass(frozen=True)
class HistoryReadout:
    """An animal's readouts at a replay time, from its sample history (see history_readout).
    ``i`` is the sample shown and ``j`` the sample ``SPEED_WINDOW_S`` before it (None before
    a full window), indices into the history lists."""

    i: int
    j: int | None
    depth: float
    rot: tuple[float, ...]
    odba: float
    speed: float  # m/s over the window; 0 without one
    h_speed: float
    v_speed: float  # positive descending


def history_readout(
    hist: dict, at: float, window_s: float = SPEED_WINDOW_S
) -> HistoryReadout | None:
    """Readouts at record time ``at`` (stream seconds): the last sample at or before it (the
    first sample before the record starts), with speeds over the preceding ``window_s``, as the
    strip's speed series. Lists as in HistoryArrays; None without samples."""
    times = hist["times"]
    n = min(len(times), len(hist["pos"]), len(hist["rot"]), len(hist["odba"]))
    if n == 0:
        return None
    i = max(bisect_right(times, at, 0, n) - 1, 0)
    j: int | None = bisect_right(times, times[i] - window_s, 0, i + 1) - 1
    x, y, d = hist["pos"][i]
    speed = h_speed = v_speed = 0.0
    if j is not None and j >= 0 and times[i] > times[j]:
        x0, y0, d0 = hist["pos"][j]
        dt = times[i] - times[j]
        h = math.hypot(x - x0, y - y0)
        speed = math.hypot(h, d - d0) / dt
        h_speed = h / dt
        v_speed = (d - d0) / dt
    else:
        j = None
    return HistoryReadout(
        i=i,
        j=j,
        depth=float(d),
        rot=tuple(hist["rot"][i]),
        odba=float(hist["odba"][i]),
        speed=speed,
        h_speed=h_speed,
        v_speed=v_speed,
    )


def clock(t_s: float) -> str:
    """T+ h:mm:ss, as the HUD clock writes it."""
    s = max(0, int(t_s))
    return f"T+ {s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"


class TimelineStrip:
    """The strip's widgets and state. ``ext`` is the extension: the strip reads its active
    animal's history and replay head and calls set_replay_head (see module notes)."""

    def __init__(self, ext: Any) -> None:
        self._ext = ext
        self.shown: tuple[str, ...] = DEFAULT_SHOWN
        self.playing = False
        self.speed_index = 1  # 10x
        self._history_arrays = HistoryArrays()
        self._arrays: dict[str, np.ndarray] | None = None
        self._n = -1
        self._eid: Any = None
        self._raster_t = 0.0
        self._dirty = True
        self._provider: Any = None
        self._window: Any = None
        self._geometry: tuple[float, float, float] | None = None
        self._placer: Any = None
        self._plot: Any = None
        self._widgets: dict[str, Any] = {}
        self._dragging = False
        self._last_tick = time.monotonic()
        self._readout_t = 0.0

    # data ---------------------------------------------------------------------------
    def _history(self) -> tuple[dict | None, Any]:
        eid = getattr(self._ext, "_active_eid", None)
        hist = self._ext._entity_history.get(eid) if eid is not None else None
        if hist is None and self._ext._entity_history:
            eid, hist = next(iter(self._ext._entity_history.items()))
        return hist, eid

    def t_end(self) -> float:
        a = self._arrays
        return float(a["t"][-1]) if a is not None and len(a["t"]) else 0.0

    def head(self) -> float:
        """Replay time shown, in seconds from the session start (the latest sample when live)."""
        ext = self._ext
        if ext._live_sync_active and ext._replay_time is None:
            return max(0.0, float(ext._latest_timestamp - ext._session_start_time))
        return float(ext._replay_head())

    def _refresh_data(self, now: float) -> None:
        hist, eid = self._history()
        if hist is None:
            return
        n = len(hist["times"])
        changed = eid != self._eid or n != self._n
        if not (changed or self._dirty) or (now - self._raster_t < REDRAW_S and not self._dirty):
            return
        self._history_arrays.update(hist)
        self._arrays = self._history_arrays.arrays(
            self._ext._session_start_time, with_speed="speed" in self.shown
        )
        self._n, self._eid = n, eid
        self._raster_t = now
        self._dirty = False
        self._upload(rasterize(self._arrays, self.shown))

    def _upload(self, img: np.ndarray) -> None:
        if self._provider is None:
            return
        h, w = img.shape[:2]
        try:
            self._provider.set_data_array(img, [w, h])
        except Exception:
            self._provider.set_bytes_data(img.ravel().tolist(), [w, h])

    # actions ------------------------------------------------------------------------
    def toggle_series(self, key: str) -> None:
        shown = [k for k in self.shown if k != key]
        if key not in self.shown:
            shown.append(key)
        self.shown = tuple(shown)
        self._dirty = True
        if self._window is not None:
            self._window.frame.rebuild()

    def toggle_play(self) -> None:
        self.playing = not self.playing
        if self.playing and self.head() >= self.t_end() - 0.5:
            self._ext.set_replay_head(0.0)  # play from the start once at the end
        self._update_buttons()

    def cycle_speed(self) -> None:
        self.speed_index = (self.speed_index + 1) % len(PLAY_SPEEDS)
        self._update_buttons()

    def seek_fraction(self, f: float) -> None:
        self._ext.set_replay_head(min(max(f, 0.0), 1.0) * self.t_end())

    # per frame ----------------------------------------------------------------------
    def tick(self, visible: bool = True) -> None:
        now = time.monotonic()
        dt = min(now - self._last_tick, 0.25)
        self._last_tick = now
        self._place_window(visible)
        self._refresh_data(now)
        end = self.t_end()
        if self.playing and end > 0:
            t = self.head() + dt * PLAY_SPEEDS[self.speed_index]
            if t >= end:
                t, self.playing = end, False
                self._update_buttons()
            self._ext.set_replay_head(t)
        head = self.head()
        if self._placer is not None and self._plot is not None:
            width = float(self._plot.computed_width or 0.0)
            self._placer.offset_x = fraction_of(head, end) * max(width - 2.0, 0.0)
        if now - self._readout_t > 0.1:
            self._readout_t = now
            self._update_readout(head)

    def _update_readout(self, head: float) -> None:
        w = self._widgets.get("readout")
        if w is None or self._arrays is None:
            return
        parts = [clock(head)]
        for s in SERIES:
            if s.key in self.shown:
                v = value_at(self._arrays, s.key, head)
                if math.isfinite(v):
                    parts.append(f"{s.label} {v:.{s.digits}f} {s.unit}")
        w.text = "   ".join(parts)
        e = self._widgets.get("end")
        if e is not None:
            e.text = clock(self.t_end())

    def _update_buttons(self) -> None:
        p = self._widgets.get("play")
        if p is not None:
            p.text = "Pause" if self.playing else "Play"
        s = self._widgets.get("speed")
        if s is not None:
            s.text = f"{PLAY_SPEEDS[self.speed_index]:g}x"

    # window -------------------------------------------------------------------------
    def _place_window(self, visible: bool) -> None:
        """Keeps the strip's borderless window along the bottom of the viewport window (in
        Kit's window units, which follow the viewport as it is docked or resized)."""
        import omni.ui as ui
        from omni.kit.viewport.utility import get_active_viewport_window

        vp = get_active_viewport_window()
        show = bool(visible and vp is not None and vp.visible)
        if self._window is None:
            if not show:
                return
            flags = (
                ui.WINDOW_FLAGS_NO_TITLE_BAR
                | ui.WINDOW_FLAGS_NO_RESIZE
                | ui.WINDOW_FLAGS_NO_MOVE
                | ui.WINDOW_FLAGS_NO_SCROLLBAR
                | ui.WINDOW_FLAGS_NO_COLLAPSE
                | ui.WINDOW_FLAGS_NO_DOCKING
                | ui.WINDOW_FLAGS_NO_SAVED_SETTINGS
            )
            self._window = ui.Window(
                "Biologger Timeline", width=400, height=WINDOW_HEIGHT, flags=flags
            )
            self._window.frame.set_build_fn(self._build_window)
            self._geometry = None
        if self._window.visible != show:
            self._window.visible = show
        if not show or vp is None:
            return
        geometry = (
            float(vp.position_x) + STRIP_MARGIN,
            float(vp.position_y) + float(vp.height) - WINDOW_HEIGHT - STRIP_MARGIN,
            max(float(vp.width) - 2 * STRIP_MARGIN, 200.0),
        )
        if geometry != self._geometry:
            self._geometry = geometry
            self._window.position_x, self._window.position_y, self._window.width = geometry
            self._window.height = WINDOW_HEIGHT

    def destroy(self) -> None:
        if self._window is not None:
            self._window.frame.set_build_fn(lambda: None)
            self._window.visible = False
            self._window.destroy()
        self._window = None
        self._plot = self._placer = None
        self._widgets = {}

    # layout -------------------------------------------------------------------------
    def _build_window(self) -> None:
        import omni.ui as ui

        with ui.ZStack():
            ui.Rectangle(style={"background_color": 0x5A000000, "border_radius": 5})
            with ui.HStack():
                ui.Spacer(width=10)
                with ui.VStack():
                    ui.Spacer(height=6)
                    self.build()
                    ui.Spacer()
                ui.Spacer(width=10)

    def build(self) -> None:
        """Draws the strip's contents."""
        import omni.ui as ui

        self._widgets = {}
        label = {"font_size": 13, "color": 0xFFDDDDDD}

        def button(bg: int = 0xFF3A3A3A, fg: int = 0xFFDDDDDD) -> dict:
            # Selector form: a flat style would pass the button's gray background and text
            # color to its tooltip too, gray on gray
            return {
                "Button": {"background_color": bg, "border_radius": 3},
                "Button.Label": {"color": fg, "font_size": 12},
                "Tooltip": TOOLTIP_STYLE,
            }

        with ui.VStack(height=0, spacing=3):
            with ui.HStack(height=20, spacing=4):
                self._widgets["play"] = ui.Button(
                    "Pause" if self.playing else "Play",
                    width=52,
                    style=button(),
                    clicked_fn=self.toggle_play,
                    tooltip="Play the replay from the playhead",
                )
                self._widgets["speed"] = ui.Button(
                    f"{PLAY_SPEEDS[self.speed_index]:g}x",
                    width=46,
                    style=button(),
                    clicked_fn=self.cycle_speed,
                    tooltip="Replay speed (record seconds per second)",
                )
                ui.Spacer(width=6)
                for s in SERIES:
                    on = s.key in self.shown
                    r, g, b = s.rgb
                    abgr = 0xFF000000 | (b << 16) | (g << 8) | r
                    ui.Button(
                        s.label,
                        width=0,
                        style=button(abgr, 0xFF000000) if on else button(fg=abgr),
                        clicked_fn=lambda k=s.key: self.toggle_series(k),
                        tooltip=f"Show or hide {s.label} on the strip",
                    )
                ui.Spacer(width=10)
                self._widgets["readout"] = ui.Label("", style=label)
            with ui.ZStack(
                height=PLOT_HEIGHT,
                opaque_for_mouse_events=True,
                mouse_pressed_fn=self._pressed,
                mouse_moved_fn=self._moved,
                mouse_released_fn=self._released,
            ):
                if self._provider is None:
                    self._provider = ui.ByteImageProvider()
                self._plot = ui.ImageWithProvider(
                    self._provider, fill_policy=ui.IwpFillPolicy.IWP_STRETCH
                )
                with ui.HStack():
                    self._placer = ui.Placer(offset_x=0, width=2)
                    with self._placer:
                        ui.Rectangle(width=2, style={"background_color": 0xFFFFFFFF})
            with ui.HStack(height=0):
                ui.Label(clock(0), width=0, style={"font_size": 11, "color": 0xFFAAAAAA})
                ui.Spacer()
                self._widgets["end"] = ui.Label(
                    clock(self.t_end()), width=0, style={"font_size": 11, "color": 0xFFAAAAAA}
                )
        self._dirty = True  # a new provider after a rebuild needs the image again

    def _seek_at(self, x: float) -> None:
        if self._plot is None:
            return
        width = float(self._plot.computed_width or 0.0)
        if width > 0:
            self.seek_fraction((x - float(self._plot.screen_position_x)) / width)

    def _pressed(self, x: float, y: float, button: int, mods: int) -> None:
        if button == 0:
            self._dragging = True
            self._seek_at(x)

    def _moved(self, x: float, y: float, *args: Any) -> None:
        if self._dragging:
            self._seek_at(x)

    def _released(self, x: float, y: float, button: int, mods: int) -> None:
        if button == 0:
            self._dragging = False
