# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Tests for the Kit-free parts of the viewer's HUD timeline strip (loaded by path: the
extension package imports Kit modules)."""

import importlib.util
import math
import sys
from pathlib import Path

import numpy as np

EXT = (
    Path(__file__).parents[2]
    / "omniverse/extensions/whoimpg.biologger.subscriber/whoimpg/biologger/subscriber"
)
_spec = importlib.util.spec_from_file_location("viz_timeline_strip", EXT / "timeline_strip.py")
assert _spec is not None and _spec.loader is not None
strip = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = strip  # dataclasses look the module up while it loads
_spec.loader.exec_module(strip)


def _history(n: int, hz: float = 25.0, t0: float = 1000.0) -> dict:
    t = t0 + np.arange(n) / hz
    return {
        "times": list(t),
        # 1 m/s east, diving at 0.5 m/s
        "pos": [(i / hz, 0.0, 0.5 * i / hz) for i in range(n)],
        "rot": [(5.0, -10.0, 90.0)] * n,
        "odba": [0.1 * (i % 3) for i in range(n)],
    }


class TestHistoryArrays:
    def test_series_from_history(self) -> None:
        h = _history(100)
        ha = strip.HistoryArrays()
        assert ha.update(h) == 100
        a = ha.arrays(1000.0, with_speed=True)
        assert a["t"][0] == 0.0 and np.isclose(a["t"][-1], 99 / 25)
        assert np.isclose(a["depth"][-1], 0.5 * 99 / 25)
        assert np.all(a["roll"] == 5.0) and np.all(a["pitch"] == -10.0)
        # 1 m/s east and 0.5 m/s down over the 1 s window
        assert np.isnan(a["speed"][0])
        assert np.isclose(a["speed"][-1], math.hypot(1.0, 0.5))

    def test_extends_only_new_samples(self) -> None:
        h = _history(50)
        ha = strip.HistoryArrays()
        ha.update(h)
        more = _history(80)
        for k in ("times", "pos", "rot", "odba"):
            h[k].extend(more[k][50:])
        assert ha.update(h) == 80
        a = ha.arrays(1000.0, with_speed=False)
        assert np.allclose(a["t"], np.arange(80) / 25)
        assert np.all(np.isnan(a["speed"]))

    def test_cut_to_the_shortest_list(self) -> None:
        h = _history(10)
        h["odba"] = h["odba"][:7]  # mid-append
        assert strip.HistoryArrays().update(h) == 7


class TestEnvelope:
    def test_min_and_max_per_column(self) -> None:
        t = np.array([0.0, 0.1, 0.6, 0.7, 0.9])
        v = np.array([3.0, 1.0, 5.0, 7.0, 6.0])
        lo, hi = strip.column_envelope(t, v, 1.0, 2)
        assert list(lo) == [1.0, 5.0] and list(hi) == [3.0, 7.0]

    def test_empty_columns_are_nan_and_nan_values_ignored(self) -> None:
        t = np.array([0.0, 0.05, 0.95])
        v = np.array([2.0, np.nan, 4.0])
        lo, hi = strip.column_envelope(t, v, 1.0, 4)
        assert lo[0] == 2.0 and hi[3] == 4.0
        assert np.isnan(lo[1]) and np.isnan(hi[2])


class TestRaster:
    def test_depth_drawn_downward(self) -> None:
        a = strip.HistoryArrays()
        a.update(_history(250))
        img = strip.rasterize(a.arrays(1000.0, False), ("depth",), width=10, height=20)
        assert img.shape == (20, 10, 4) and img.dtype == np.uint8
        blue = np.all(img[..., :3] == strip.SERIES[0].rgb, axis=-1)
        rows_first = np.nonzero(blue[:, 0])[0]
        rows_last = np.nonzero(blue[:, -1])[0]
        assert rows_first.mean() < rows_last.mean()  # deeper later, so lower

    def test_hidden_series_not_drawn(self) -> None:
        a = strip.HistoryArrays()
        a.update(_history(250))
        img = strip.rasterize(a.arrays(1000.0, False), (), width=10, height=20)
        assert np.all(img == strip.BACKGROUND_RGBA)


class TestPlayhead:
    def test_fraction_and_value(self) -> None:
        assert strip.fraction_of(5.0, 10.0) == 0.5
        assert strip.fraction_of(-1.0, 10.0) == 0.0 and strip.fraction_of(20.0, 10.0) == 1.0
        a = strip.HistoryArrays()
        a.update(_history(100))
        arrays = a.arrays(1000.0, False)
        assert np.isclose(strip.value_at(arrays, "depth", 2.0), 1.0)
        assert math.isnan(strip.value_at(arrays, "depth", -1.0))

    def test_clock(self) -> None:
        assert strip.clock(3 * 3600 + 5 * 60 + 9) == "T+ 3:05:09"


class TestHistoryReadout:
    def test_sample_at_replay_time(self) -> None:
        h = _history(100)  # 4 s at 25 Hz
        r = strip.history_readout(h, 1000.0 + 2.01)
        assert r is not None
        assert r.i == 50  # the last sample at or before the time
        assert np.isclose(r.depth, 1.0) and r.rot == (5.0, -10.0, 90.0)
        assert np.isclose(r.odba, h["odba"][50])

    def test_speeds_over_the_window(self) -> None:
        r = strip.history_readout(_history(100), 1000.0 + 3.0)
        assert r is not None and r.j == 75 - 25
        assert np.isclose(r.h_speed, 1.0) and np.isclose(r.v_speed, 0.5)
        assert np.isclose(r.speed, math.hypot(1.0, 0.5))

    def test_record_edges(self) -> None:
        h = _history(100)
        early = strip.history_readout(h, 0.0)  # before the record: its first sample
        assert early is not None and early.i == 0 and early.j is None and early.speed == 0.0
        late = strip.history_readout(h, 1e9)
        assert late is not None and late.i == 99
        assert strip.history_readout({"times": [], "pos": [], "rot": [], "odba": []}, 0.0) is None
