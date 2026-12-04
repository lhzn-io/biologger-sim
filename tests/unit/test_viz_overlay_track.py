# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Tests for the Kit-free parts of the viewer's trail overlay (loaded by path: the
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
_spec = importlib.util.spec_from_file_location("viz_overlay_track", EXT / "overlay_track.py")
assert _spec is not None and _spec.loader is not None
ot = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ot  # dataclasses look the module up while it loads
_spec.loader.exec_module(ot)


class TestChunkRanges:
    def test_pieces_share_their_ends(self) -> None:
        assert ot.chunk_ranges(10, 4) == [(0, 4), (3, 7), (6, 10)]
        assert ot.chunk_ranges(4, 4) == [(0, 4)]

    def test_no_piece_under_two_points(self) -> None:
        assert ot.chunk_ranges(1, 4) == []
        assert ot.chunk_ranges(5, 4) == [(0, 4), (3, 5)]
        assert all(b - a <= 4000 for a, b in ot.chunk_ranges(26037, 4000))


class TestTimeIndices:
    def test_one_point_per_step_and_the_last(self) -> None:
        ts = 1000.0 + np.arange(0, 100, 0.04)  # 25 Hz for 100 s
        idx = ot.time_indices(ts, 25.0)
        assert idx[0] == 0 and idx[-1] == len(ts) - 1
        assert len(idx) == 5  # bins at 1000, 1025, 1050, 1075, and the last sample
        assert np.all(np.diff(np.floor(ts[idx[:-1]] / 25.0)) == 1)

    def test_bins_align_to_time_zero(self) -> None:
        # Two segments sharing an end sample pick the same points as one would
        ts = np.arange(0.0, 200.0, 0.5)
        whole = ts[ot.time_indices(ts, 25.0)]
        a, b = ts[:201], ts[200:]
        parts = np.union1d(a[ot.time_indices(a, 25.0)], b[ot.time_indices(b, 25.0)])
        assert set(whole) <= set(parts)

    def test_empty(self) -> None:
        assert len(ot.time_indices(np.empty(0), 25.0)) == 0


class TestResampleIndices:
    def test_fine_inside_the_window(self) -> None:
        ts = np.arange(0.0, 3600.0, 0.04)
        idx = ot.resample_indices(ts, 25.0, (1000.0, 1100.0), 1.0)
        inside = ts[idx][(ts[idx] >= 1000.0) & (ts[idx] <= 1100.0)]
        outside = ts[idx][(ts[idx] < 1000.0) | (ts[idx] > 1100.0)]
        assert len(inside) == 101  # one per second, both ends included
        assert np.all(np.diff(idx) > 0)
        assert len(outside) < 3600 / 25 + 2

    def test_no_window(self) -> None:
        ts = np.arange(0.0, 100.0, 0.04)
        assert list(ot.resample_indices(ts, 25.0, None, 1.0)) == list(ot.time_indices(ts, 25.0))


class TestDetailSwitch:
    def test_hysteresis(self) -> None:
        assert not ot.want_detail(False, 5.0)
        assert ot.want_detail(False, 6.0)
        assert ot.want_detail(True, 5.0)
        assert not ot.want_detail(True, 3.9)
        assert ot.want_detail(True, math.nan) and not ot.want_detail(False, math.nan)

    def test_window_kept_in_its_middle_half(self) -> None:
        win = (100.0, 1900.0)  # centered on 1000, half 900
        assert ot.keep_window(win, 1450.0, 900.0)
        assert not ot.keep_window(win, 1451.0, 900.0)


class TestBlockMeans:
    def test_mean_over_each_block(self) -> None:
        values = np.array([0.0, 2.0, 4.0, 6.0, 8.0])
        idx = np.array([0, 2, 4])
        assert list(ot.block_means(values, idx)) == [1.0, 5.0, 8.0]


class TestMeanPoints:
    def test_block_means_with_exact_ends(self) -> None:
        pos = np.c_[np.arange(6.0), np.zeros(6), np.zeros(6)]
        out = ot.mean_points(pos, np.array([0, 2, 5]))
        assert list(out[:, 0]) == [0.0, 3.0, 5.0]  # first exact, mean of 2..4, last exact

    def test_empty(self) -> None:
        assert ot.mean_points(np.zeros((3, 3)), np.empty(0, dtype=int)).shape == (0, 3)


class TestCatmullRom:
    def test_passes_through_the_points(self) -> None:
        pts = np.array([[0.0, 0.0, 0.0], [1.0, 1.0, 0.0], [2.0, 0.0, 0.0], [3.0, 1.0, 0.0]])
        rgb = np.arange(12.0).reshape(4, 3)
        out, colors = ot.catmull_rom(pts, rgb, 4)
        assert out.shape == (13, 3) and colors.shape == (13, 3)
        assert np.allclose(out[::4], pts)
        assert list(colors[5]) == list(rgb[1])

    def test_straight_points_stay_straight(self) -> None:
        pts = np.c_[np.arange(5.0), np.zeros(5), np.zeros(5)]
        out, _ = ot.catmull_rom(pts, np.zeros((5, 3)), 6)
        assert np.allclose(out[:, 1:], 0.0) and np.all(np.diff(out[:, 0]) > 0)

    def test_too_few_points(self) -> None:
        pts = np.zeros((1, 3))
        assert ot.catmull_rom(pts, pts, 6)[0] is pts


class TestSplitBodyHead:
    def test_body_and_head_meet_and_end_at_the_tip(self) -> None:
        p = np.c_[np.arange(8.0), np.zeros(8), np.zeros(8)]
        rgb = np.zeros((8, 3))
        p[-2, 1] = 3.0  # the still-filling bin, off the line
        tip = np.array([7.5, 0.0, 0.0])
        body_p, _, head_p, _ = ot.split_body_head(p, rgb, tip, 4)
        assert np.allclose(body_p[-1], p[-3])  # the body ends at the last complete bin
        assert np.allclose(head_p[0], p[-3]) and np.allclose(head_p[-1], tip)
        assert np.allclose(head_p[:, 1], 0.0)  # the filling bin is left out

    def test_body_unchanged_by_new_samples(self) -> None:
        p = np.c_[np.arange(8.0), np.zeros(8), np.zeros(8)]
        later = p.copy()
        later[-2:, 1] = 5.0  # the filling bin and the newest sample move
        a = ot.split_body_head(p, np.zeros((8, 3)), None, 4)[0]
        b = ot.split_body_head(later, np.zeros((8, 3)), None, 4)[0]
        assert np.array_equal(a, b)

    def test_few_points_all_head(self) -> None:
        p = np.zeros((3, 3))
        body_p, _, head_p, _ = ot.split_body_head(p, np.zeros((3, 3)), np.ones(3), 1)
        assert len(body_p) == 0 and len(head_p) == 4


class TestSplitBodyHeadCut:
    def test_head_starts_at_the_cut(self) -> None:
        p = np.c_[np.arange(10.0), np.zeros(10), np.zeros(10)]
        body_p, _, head_p, _ = ot.split_body_head(p, np.zeros((10, 3)), None, 1, 4)
        assert len(body_p) == 4 and np.allclose(head_p[0], p[3])
        assert np.allclose(head_p[-1], p[-1])

    def test_cut_capped_at_complete_bins(self) -> None:
        p = np.c_[np.arange(6.0), np.zeros(6), np.zeros(6)]
        a = ot.split_body_head(p, np.zeros((6, 3)), None, 1, 99)
        b = ot.split_body_head(p, np.zeros((6, 3)), None, 1)
        assert all(np.array_equal(x, y) for x, y in zip(a, b, strict=True))


class TestTrimEnd:
    def test_cuts_at_length_along_the_line(self) -> None:
        pts = np.c_[np.arange(5.0), np.zeros(5), np.zeros(5)]  # 0..4, ends at x=4
        p, c = ot.trim_end(pts, np.arange(15.0).reshape(5, 3), 1.5)
        assert np.allclose(p[-1], [2.5, 0, 0]) and len(p) == len(c) == 4

    def test_too_short_is_empty(self) -> None:
        pts = np.c_[np.arange(3.0), np.zeros(3), np.zeros(3)]
        p, c = ot.trim_end(pts, np.zeros((3, 3)), 5.0)
        assert len(p) == 0 and len(c) == 0


class TestSmoothedSpeed:
    def test_converges_to_the_steady_speed(self) -> None:
        v = 0.0
        for _ in range(200):
            v = ot.smoothed_speed(v, 10.0, 0.02)  # 500 cm/s
        assert abs(v - 500.0) < 1.0

    def test_decays_when_still(self) -> None:
        v = 500.0
        for _ in range(100):
            v = ot.smoothed_speed(v, 0.0, 0.02)
        assert v < 1.0

    def test_jump_and_zero_dt_ignored(self) -> None:
        assert ot.smoothed_speed(300.0, 5000.0, 0.02) == 300.0
        assert ot.smoothed_speed(300.0, 10.0, 0.0) == 300.0


class TestMergeArrays:
    def test_overlapping_parts_become_one_ordered_run(self) -> None:
        a = (np.array([0.0, 1.0, 2.0]), np.arange(9.0).reshape(3, 3), np.array([1.0, 2.0, 3.0]))
        b = (np.array([1.5, 2.0, 3.0]), np.ones((3, 3)), np.array([9.0, 9.0, 4.0]))
        ts, pos, odba = ot.merge_arrays([a, b])
        assert list(ts) == [0.0, 1.0, 1.5, 2.0, 3.0]
        assert list(odba) == [1.0, 2.0, 9.0, 3.0, 4.0]  # a repeated time keeps its first
        assert pos.shape == (5, 3) and list(pos[3]) == [6.0, 7.0, 8.0]

    def test_ordered_parts_unchanged(self) -> None:
        a = (np.array([0.0, 1.0]), np.zeros((2, 3)), np.zeros(2))
        b = (np.array([2.0]), np.zeros((1, 3)), np.zeros(1))
        assert list(ot.merge_arrays([a, b])[0]) == [0.0, 1.0, 2.0]


class TestClipArrays:
    def test_up_to_the_cutoff(self) -> None:
        arrays = (np.array([0.0, 1.0, 2.0]), np.zeros((3, 3)), np.array([1.0, 2.0, 3.0]))
        ts, pos, odba = ot.clip_arrays(arrays, 1.0)
        assert list(ts) == [0.0, 1.0] and pos.shape == (2, 3) and list(odba) == [1.0, 2.0]
        assert ot.clip_arrays(arrays, None) is arrays
