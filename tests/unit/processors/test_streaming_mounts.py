# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Simulation Mode with calibration.mount_segments: each mount turned by its own rotation."""

import logging
import math
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pytest

from biologger_sim.core.types import CalibrationConfig
from biologger_sim.functions.rotation import xb, yb
from biologger_sim.processors.lab import yaw_matrix
from biologger_sim.processors.streaming import StreamingProcessor

MOVE = datetime(2026, 7, 3, 9, 58, tzinfo=timezone.utc)
T_MOVE = MOVE.timestamp()


def _record(t: float, acc: tuple[float, float, float], mag: tuple[float, float, float]) -> Any:
    """One record in 0.1 g units at Unix time t."""
    return {
        "timestamp": t,
        "int aX": acc[0],
        "int aY": acc[1],
        "int aZ": acc[2],
        "int mX": mag[0],
        "int mY": mag[1],
        "int mZ": mag[2],
        "Depth": 10.0,
    }


def _proc(cal: CalibrationConfig) -> StreamingProcessor:
    # A long filter keeps every record in warmup, where the static estimate is the record itself.
    return StreamingProcessor(
        filt_len=1000,
        freq=1,
        locked_attachment_roll_deg=cal.locked_attachment_roll_deg,
        locked_attachment_pitch_deg=cal.locked_attachment_pitch_deg,
        locked_mag_offset_x=0.0,
        locked_mag_offset_y=0.0,
        locked_mag_offset_z=0.0,
        locked_mag_sphere_radius=1.0,
        mount_yaw_deg=cal.mount_yaw_deg,
        mount_segments=cal.mount_segments,
    )


ACC = (3.0, -2.0, 9.0)
MAG = (0.4, 0.1, 0.9)


def test_one_mount_matches_the_attachment_rotation() -> None:
    """Without moves the record turns by Xb(roll) then Yb(pitch), as before."""
    cal = CalibrationConfig(locked_attachment_roll_deg=-10.0, locked_attachment_pitch_deg=7.0)
    res = _proc(cal).process(_record(T_MOVE, ACC, MAG))
    want = np.array(ACC) @ xb(math.radians(-10.0)) @ yb(math.radians(7.0)) / 10.0
    got = [res["X_Static"], res["Y_Static"], res["Z_Static"]]
    assert got == pytest.approx(want.tolist(), abs=1e-12)


def test_each_mount_uses_its_yaw_and_angles() -> None:
    """Records from the move on turn by the new yaw less mount_yaw_deg (the loader already
    applied that), then by the move's own locked angles; records before keep the first mount."""
    cal = CalibrationConfig.model_validate(
        {
            "mount_yaw_deg": 180.0,
            "locked_attachment_roll_deg": -10.0,
            "locked_attachment_pitch_deg": -20.0,
            "mount_segments": [
                {
                    "start_utc": MOVE.isoformat(),
                    "mount_yaw_deg": 55.0,
                    "locked_attachment_roll_deg": -135.5,
                    "locked_attachment_pitch_deg": 20.4,
                }
            ],
        }
    )
    proc = _proc(cal)
    before = proc.process(_record(T_MOVE - 1.0, ACC, MAG))
    after = proc.process(_record(T_MOVE, ACC, MAG))
    first = np.array(ACC) @ xb(math.radians(-10.0)) @ yb(math.radians(-20.0)) / 10.0
    second = (
        np.array(ACC)
        @ yaw_matrix(55.0 - 180.0)
        @ xb(math.radians(-135.5))
        @ yb(math.radians(20.4))
        / 10.0
    )
    for res, want in ((before, first), (after, second)):
        got = [res["X_Static"], res["Y_Static"], res["Z_Static"]]
        assert got == pytest.approx(want.tolist(), abs=1e-12)


def test_magnetometer_turns_with_the_mount() -> None:
    """A tag turned 180 deg about z at the move (no attachment angles) reads the same field
    with x and y negated; the heading is the same on both sides once each mount is turned."""
    cal = CalibrationConfig.model_validate(
        {
            "locked_attachment_roll_deg": 0.0,
            "locked_attachment_pitch_deg": 0.0,
            "mount_segments": [
                {
                    "start_utc": MOVE.isoformat(),
                    "mount_yaw_deg": 180.0,
                    "locked_attachment_roll_deg": 0.0,
                    "locked_attachment_pitch_deg": 0.0,
                }
            ],
        }
    )
    proc = _proc(cal)
    level = (0.0, 0.0, 10.0)
    before = proc.process(_record(T_MOVE - 1.0, level, MAG))
    after = proc.process(_record(T_MOVE, level, (-MAG[0], -MAG[1], MAG[2])))
    assert after["heading_degrees"] == pytest.approx(before["heading_degrees"], abs=1e-9)


def test_mount_without_angles_turns_by_yaw_and_warns(caplog: pytest.LogCaptureFixture) -> None:
    cal = CalibrationConfig.model_validate(
        {"mount_segments": [{"start_utc": MOVE.isoformat(), "mount_yaw_deg": 90.0}]}
    )
    with caplog.at_level(logging.WARNING):
        proc = _proc(cal)
    assert "no locked attachment angles" in caplog.text
    res = proc.process(_record(T_MOVE + 5.0, ACC, MAG))
    want = np.array(ACC) @ yaw_matrix(90.0) / 10.0
    got = [res["X_Static"], res["Y_Static"], res["Z_Static"]]
    assert got == pytest.approx(want.tolist(), abs=1e-12)
