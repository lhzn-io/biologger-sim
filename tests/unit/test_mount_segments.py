# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Tests for calibration.mount_segments (a tag package that moved during the deployment)."""

import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from biologger_sim.core import provenance
from biologger_sim.core.types import CalibrationConfig, SensorSigns
from biologger_sim.functions.rotation import xb
from biologger_sim.io.data_loader import SENSOR_CHANNELS, apply_mount_yaw, apply_sensor_signs
from biologger_sim.processors.lab import PostFactoProcessor, attachment_angles, yaw_matrix

DIP = math.radians(66.0)
T0 = datetime(2026, 7, 3, 8, 0, tzinfo=timezone.utc).timestamp()
MOVE = "2026-07-03T09:00:00Z"
N = 400  # records per posture


def _rot(heading: float, pitch: float, roll: float) -> np.ndarray:
    """Body (forward, right, down) to world (north, east, down); angles in degrees."""
    h, p, r = (math.radians(a) for a in (heading, pitch, roll))
    rz = np.array([[math.cos(h), -math.sin(h), 0], [math.sin(h), math.cos(h), 0], [0, 0, 1]])
    ry = np.array([[math.cos(p), 0, math.sin(p)], [0, 1, 0], [-math.sin(p), 0, math.cos(p)]])
    rx = np.array([[1, 0, 0], [0, math.cos(r), -math.sin(r)], [0, math.sin(r), math.cos(r)]])
    m: np.ndarray = rz @ ry @ rx
    return m


def _body(heading: float, pitch: float) -> pd.DataFrame:
    """Readings in the animal's frame (MK10 signs negated back), N records at one posture."""
    to_body = _rot(heading, pitch, 0.0).T
    up = to_body @ np.array([0.0, 0.0, -1.0]) * 9.8
    field = to_body @ np.array([math.cos(DIP), 0.0, math.sin(DIP)])
    row = dict(zip(SENSOR_CHANNELS, [*up, *(-field)], strict=True))
    frame: pd.DataFrame = apply_sensor_signs(pd.DataFrame([row] * N), SensorSigns.NEGATED)
    return frame


def _mounted(body: pd.DataFrame, yaw: float, tilt_deg: float) -> pd.DataFrame:
    """The same readings from a tag rolled by ``tilt_deg`` on the animal and turned by ``yaw``.

    The sim takes the animal's frame back as tag @ yaw_matrix(yaw) @ xb(roll), so the tag reads
    body @ xb(tilt).T @ yaw_matrix(yaw).T.
    """
    out = body.copy()
    for a in ("a", "m"):
        cols = [f"int {a}{c}" for c in "XYZ"]
        out[cols] = out[cols].to_numpy() @ xb(math.radians(tilt_deg)).T
    mounted: pd.DataFrame = apply_mount_yaw(out, -yaw)
    return mounted


def _deployment() -> tuple[pd.DataFrame, list[tuple[float, float]]]:
    """Before the move: reversed, level on the animal. After: turned 54 deg and rolled 30 deg.

    Each mount sees the fish pitched up 20 deg and down 20 deg for equal times, so its mean
    posture is level and the attachment fit sees only the mount.
    """
    postures = [(30.0, 20.0), (30.0, -20.0), (250.0, 20.0), (250.0, -20.0)]
    parts = []
    for i, (h, p) in enumerate(postures):
        yaw, tilt = (180.0, 0.0) if i < 2 else (54.0, 30.0)
        parts.append(_mounted(_body(h, p), yaw, tilt))
    return pd.concat(parts, ignore_index=True), postures


def _process(df: pd.DataFrame, cal: CalibrationConfig) -> tuple[PostFactoProcessor, dict]:
    df = apply_mount_yaw(df, cal.mount_yaw_deg)  # as the loader does
    proc = PostFactoProcessor(
        cal_cfg=cal,
        compute_mag_offsets=False,
        locked_mag_offset_x=0.0,
        locked_mag_offset_y=0.0,
        locked_mag_offset_z=0.0,
        locked_mag_sphere_radius=1.0,
    )
    proc.batch_accel_data = df[["int aX", "int aY", "int aZ"]].to_numpy().tolist()
    proc.batch_mag_data = df[["int mX", "int mY", "int mZ"]].to_numpy().tolist()
    proc.batch_timestamps = [T0 + i * 4.5 for i in range(len(df))]  # move after 2 postures
    proc._compute_attachment_angles_batch()
    proc._process_batch_data()
    assert proc.batch_results is not None
    return proc, proc.batch_results


def _wrap(a: float) -> float:
    return (a + 180.0) % 360.0 - 180.0


class TestConfig:
    def test_default_is_no_moves(self) -> None:
        assert CalibrationConfig().mount_segments == []

    def test_parses(self) -> None:
        cal = CalibrationConfig.model_validate(
            {"mount_yaw_deg": 180, "mount_segments": [{"start_utc": MOVE, "mount_yaw_deg": 54}]}
        )
        assert cal.mount_segments[0].start_utc == datetime(2026, 7, 3, 9, tzinfo=timezone.utc)
        assert cal.mount_segments[0].mount_yaw_deg == 54.0

    def test_starts_must_increase(self) -> None:
        seg = {"start_utc": MOVE, "mount_yaw_deg": 0}
        with pytest.raises(ValidationError, match="must increase"):
            CalibrationConfig.model_validate({"mount_segments": [seg, seg]})

    def test_start_needs_a_time_zone(self) -> None:
        with pytest.raises(ValidationError):
            CalibrationConfig.model_validate(
                {"mount_segments": [{"start_utc": "2026-07-03T09:00"}]}
            )


class TestHelpers:
    def test_yaw_matrix_matches_the_loader(self) -> None:
        df = pd.DataFrame({"int aX": [1.0], "int aY": [0.5], "int aZ": [2.0]})
        out = apply_mount_yaw(df, 54.0)[["int aX", "int aY", "int aZ"]].to_numpy()
        np.testing.assert_allclose(out, df.to_numpy() @ yaw_matrix(54.0))

    def test_attachment_angles_of_a_level_tag(self) -> None:
        roll, pitch = attachment_angles(np.array([[0.0, 0.0, 9.8]] * 3))
        assert (roll, pitch) == pytest.approx((0.0, 0.0))


class TestMovedTag:
    CAL = CalibrationConfig.model_validate(
        {"mount_yaw_deg": 180.0, "mount_segments": [{"start_utc": MOVE, "mount_yaw_deg": 54.0}]}
    )

    def test_recovers_the_attitude_on_both_mounts(self) -> None:
        df, postures = _deployment()
        _, res = _process(df, self.CAL)
        for i, (h, p) in enumerate(postures):
            j = i * N + N // 2
            assert float(res["pitch_deg"][j]) == pytest.approx(p, abs=0.5), f"posture {i}"
            assert _wrap(float(res["heading_deg"][j]) - h) == pytest.approx(0.0, abs=1.0)

    def test_records_each_mount(self) -> None:
        df, _ = _deployment()
        proc, _ = _process(df, self.CAL)
        before, after = proc.mount_record
        assert before["start_utc"] is None and before["mount_yaw_deg"] == 180.0
        assert after["start_utc"] == "2026-07-03T09:00:00+00:00"
        assert before["records"] + after["records"] == len(df)
        assert abs(after["attachment_roll_deg"]) == pytest.approx(30.0, abs=0.5)
        step = proc.provenance_record()["pipeline"][0]
        assert step["step"] == "orientation" and step["method"] == "per_mount"
        provenance.validate(proc.provenance_record()["pipeline"], [])

    def test_one_mount_misreads_the_moved_part(self) -> None:
        df, postures = _deployment()
        _, res = _process(df, CalibrationConfig(mount_yaw_deg=180.0))
        j = 2 * N + N // 2  # after the move
        assert float(res["pitch_deg"][j]) != pytest.approx(postures[2][1], abs=5.0)

    def test_no_moves_adds_no_step(self) -> None:
        df, _ = _deployment()
        proc, _ = _process(df.iloc[: 2 * N], CalibrationConfig(mount_yaw_deg=180.0))
        assert proc.mount_record == []
        assert "orientation" not in [s["step"] for s in proc.provenance_record()["pipeline"]]
