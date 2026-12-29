# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""The current and speed columns a bundle carries, and the dead-reckoning step's record.

Positions and times are synthetic (an origin in open ocean far from any deployment).
"""

from pathlib import Path
from typing import Any, ClassVar

import numpy as np
import pandas as pd
import pytest

from biologger_sim.core.currents import compute_current_drift
from biologger_sim.core.georef import GeoFix, GeoReference
from biologger_sim.core.types import CurrentCorrectionConfig, DeadReckoningConfig, SpeedModel
from biologger_sim.io.data_loader import from_standard_export
from biologger_sim.io.track_bundle import (
    COLUMNS,
    OPTIONAL_COLUMNS,
    Provenance,
    read_bundle,
    write_bundle,
)
from biologger_sim.processors.lab import (
    PostFactoProcessor,
    fill_between_logged,
    horizontal_fraction,
    nearest_logged,
)

T0 = 1_700_000_000.0
ORIGIN = GeoReference(start=GeoFix(T0, 10.0, -30.0))
FREQ = 4


class _Var:
    def __init__(self, values: np.ndarray) -> None:
        self.values = values


class _Trajectory(dict[str, _Var]):
    attrs: ClassVar[dict[str, str]] = {"forcingkit_ocean_donor": "fake"}


class FakeSampler:
    """A uniform current with an optional run of missing samples."""

    def __init__(self, missing: slice | None = None) -> None:
        self.missing = missing

    def interpolate_trajectory(
        self, lon: Any, lat: Any, time: Any, z: Any = None, **kwargs: Any
    ) -> _Trajectory:
        u = np.full(len(lon), 0.3)
        v = np.full(len(lon), -0.4)
        if self.missing is not None:
            u[self.missing] = np.nan
            v[self.missing] = np.nan
        return _Trajectory(u=_Var(u), v=_Var(v))


def _track(minutes: int = 10) -> tuple[np.ndarray, ...]:
    n = minutes * 60 * FREQ
    t = T0 + np.arange(n) / FREQ
    dt = np.full(n, 1.0 / FREQ)
    north = np.cumsum(dt)
    return t, dt, north, np.zeros(n), np.full(n, 50.0)


class TestMissingMask:
    def test_marks_records_that_lean_on_a_missing_sample(self) -> None:
        t, dt, north, east, depth = _track()
        # Samples are one a minute plus the last record: 11; the last three are missing.
        drift = compute_current_drift(
            FakeSampler(missing=slice(8, None)), t, north, east, depth, ORIGIN, dt
        )
        assert drift.n_missing == 3
        first_bad = np.flatnonzero(drift.missing)[0]
        # Records strictly between samples 7 and 8 already interpolate toward still water.
        assert t[first_bad] == pytest.approx(T0 + 7 * 60 + 1 / FREQ)
        assert drift.missing[first_bad:].all()
        assert not drift.missing[:first_bad].any()

    def test_none_missing(self) -> None:
        t, dt, north, east, depth = _track()
        drift = compute_current_drift(FakeSampler(), t, north, east, depth, ORIGIN, dt)
        assert not drift.missing.any()
        assert drift.missing.shape == t.shape


def _rows(n: int = 40, with_current: bool = True) -> pd.DataFrame:
    s = np.arange(n) / FREQ
    df: pd.DataFrame = pd.DataFrame(
        {
            "timestamp": T0 + s,
            "pseudo_x": s,
            "pseudo_y": np.zeros(n),
            "Depth": np.full(n, 5.0),
            "heading_degrees": np.zeros(n),
            "speed_through_water": np.full(n, 1.0),
        }
    )
    if with_current:
        df["current_u"] = 0.3
        df["current_v"] = -0.4
        missing = np.zeros(n)
        missing[9] = 1.0  # one native record, at t = 2.25 s
        df["current_missing"] = missing
    return df


class TestBundleColumns:
    def write(self, tmp_path: Path, rows: pd.DataFrame) -> dict[str, Any]:
        prov = Provenance(deployment_id="SYN001", sim_id="syn", run_id="r1")
        return write_bundle(tmp_path, rows, ORIGIN, prov, rate_hz=1.0)

    def test_written_after_the_fixed_columns(self, tmp_path: Path) -> None:
        meta = self.write(tmp_path, _rows())
        names = [c["name"] for c in meta["columns"]]
        current = ["current_east_m_s", "current_north_m_s", "current_missing", "speed_m_s"]
        assert names == [n for n, _, _ in COLUMNS] + current
        units = {c["name"]: c["unit"] for c in meta["columns"]}
        assert units["current_east_m_s"] == "m/s" and units["current_missing"] == "flag"
        optional = {n for n, _, _ in OPTIONAL_COLUMNS}
        assert all("description" in c for c in meta["columns"] if c["name"] in optional)
        _, cols = read_bundle(tmp_path)
        assert cols["current_east_m_s"] == pytest.approx(np.full(meta["count"], 0.3))
        assert cols["current_north_m_s"] == pytest.approx(np.full(meta["count"], -0.4))
        assert cols["speed_m_s"] == pytest.approx(np.full(meta["count"], 1.0))

    def test_missing_flag_marks_the_stretch(self, tmp_path: Path) -> None:
        self.write(tmp_path, _rows())
        _, cols = read_bundle(tmp_path)
        # Output samples are native records 0, 4, 8, ...; record 9 (t = 2.25 s) lies between
        # output samples 2 and 3, so sample 3 carries the flag for that stretch.
        assert list(cols["current_missing"]) == [0, 0, 0, 1, 0, 0, 0, 0, 0, 0]

    def test_vertical_current_after_north(self, tmp_path: Path) -> None:
        rows = _rows()
        rows["current_w"] = 0.002
        meta = self.write(tmp_path, rows)
        names = [c["name"] for c in meta["columns"]]
        assert names[names.index("current_north_m_s") + 1] == "current_up_m_s"
        _, cols = read_bundle(tmp_path)
        assert cols["current_up_m_s"] == pytest.approx(np.full(meta["count"], 0.002))

    def test_temperature_after_speed(self, tmp_path: Path) -> None:
        rows = _rows()
        rows["temperature_c"] = np.linspace(24.0, 9.5, len(rows))
        meta = self.write(tmp_path, rows)
        names = [c["name"] for c in meta["columns"]]
        assert names[names.index("speed_m_s") + 1] == "temperature_c"
        units = {c["name"]: c["unit"] for c in meta["columns"]}
        assert units["temperature_c"] == "degC"
        _, cols = read_bundle(tmp_path)
        assert cols["temperature_c"][0] == pytest.approx(24.0)
        assert np.all(np.diff(cols["temperature_c"]) < 0)

    def test_absent_without_a_correction(self, tmp_path: Path) -> None:
        meta = self.write(tmp_path, _rows(with_current=False))
        names = [c["name"] for c in meta["columns"]]
        assert "current_east_m_s" not in names and "current_missing" not in names
        assert names[-1] == "speed_m_s"
        raw = b"".join((tmp_path / ch["file"]).read_bytes() for ch in meta["data"]["chunks"])
        assert len(raw) == len(names) * meta["count"] * 4 == meta["data"]["bytes"]


class TestProcessorColumns:
    def test_current_missing_reaches_the_batch(self) -> None:
        proc = PostFactoProcessor(
            dr_cfg=DeadReckoningConfig(
                current_correction=CurrentCorrectionConfig(forcingkit_url="http://fk.test")
            ),
            georef=ORIGIN,
            current_sampler=FakeSampler(missing=slice(8, None)),
        )
        t, dt, north, east, depth = _track()
        proc.batch_results = {"pseudo_x": north, "pseudo_y": east, "Depth": depth}
        proc._add_current_drift(t, dt)
        flag = proc.batch_results["current_missing"]
        assert flag.dtype == np.float64
        assert flag[0] == 0.0 and flag[-1] == 1.0


class TestTemperature:
    def test_fills_between_logged_values(self) -> None:
        nan = float("nan")
        out = fill_between_logged(np.array([nan, 20.0, nan, nan, 17.0, nan]))
        assert out is not None
        # held flat at the ends, linear between
        assert list(out) == pytest.approx([20.0, 20.0, 19.0, 18.0, 17.0, 17.0])

    def test_nothing_logged(self) -> None:
        assert fill_between_logged(np.full(4, np.nan)) is None

    def test_collected_in_batch_mode(self) -> None:
        proc = PostFactoProcessor(dr_cfg=DeadReckoningConfig(), georef=ORIGIN, r_exact_mode=True)
        assert proc.batch_temperature_data == []


class TestLight:
    def test_takes_the_nearest_reading_and_never_blends(self) -> None:
        t = np.array([0.0, 0.4, 0.6, 1.0, 5.0, 9.0])
        out = nearest_logged(t, np.array([0.0, 1.0, 10.0]), np.array([50.0, 95.0, 60.0]), 2.0)
        assert out is not None
        # 5.0 s is 4 s from any reading (a recording gap)
        assert out == pytest.approx([50.0, 50.0, 95.0, 95.0, np.nan, 60.0], nan_ok=True)

    def test_nothing_logged(self) -> None:
        assert nearest_logged(np.array([0.0, 1.0]), np.array([]), np.array([]), 2.0) is None

    def test_keeps_changes_and_thins_repeats(self) -> None:
        proc = PostFactoProcessor(dr_cfg=DeadReckoningConfig(), georef=ORIGIN, r_exact_mode=True)
        # 50 Hz records: 50 held for 1 s, one record at 95, then nothing logged
        for i, v in enumerate([50.0] * 50 + [95.0] + [float("nan")] * 10):
            proc._collect_light(i / 50, v)
        assert list(proc.batch_light_data) == [50.0, 50.0, 95.0]
        assert list(proc.batch_light_times) == pytest.approx([0.0, 0.5, 1.0])

    def test_column_after_temperature(self, tmp_path: Path) -> None:
        rows = _rows()
        rows["temperature_c"] = 20.0
        rows["light_level"] = np.where(np.arange(len(rows)) % 8 == 0, 95.0, np.nan)
        prov = Provenance(deployment_id="SYN001", sim_id="syn", run_id="r1")
        meta = write_bundle(tmp_path, rows, ORIGIN, prov, rate_hz=1.0)
        names = [c["name"] for c in meta["columns"]]
        assert names[names.index("temperature_c") + 1] == "light_level"
        _, cols = read_bundle(tmp_path)
        assert np.nanmax(cols["light_level"]) == 95.0 and np.isnan(cols["light_level"]).any()

    @pytest.mark.parametrize("name", ["light", "lightlevel"])
    def test_standard_export_names(self, name: str) -> None:
        df = pd.DataFrame(
            {
                "datetime_utc": ["2022-08-13T02:35:00Z"] * 2,
                "accelX_total_raw_g": [0.0, 0.0],
                "accelY_total_raw_g": [0.0, 0.0],
                "accelZ_total_raw_g": [1.0, 1.0],
                name: [159.5, np.nan],
            }
        )
        assert from_standard_export(df)["Light Level"].iloc[0] == 159.5


class TestDeadReckoningStep:
    def step(self, cfg: DeadReckoningConfig) -> dict[str, Any]:
        record = PostFactoProcessor(dr_cfg=cfg).provenance_record()
        return dict(next(s for s in record["pipeline"] if s["step"] == "dead_reckoning"))

    def test_records_the_constant_speed_actually_used(self) -> None:
        s = self.step(DeadReckoningConfig(speed_model=SpeedModel.ODBA_SCALED))
        assert s["method"] == "constant"
        assert s["params"]["constant_speed_m_s"] == 1.0
        assert s["params"]["configured_speed_model"] == "odba_scaled"
        assert "odba_speed_factor" not in s["params"]

    def test_constant_configured(self) -> None:
        s = self.step(DeadReckoningConfig(speed_model=SpeedModel.CONSTANT, constant_speed_m_s=0.8))
        assert s["method"] == "constant"
        assert s["params"]["constant_speed_m_s"] == 0.8
        assert "configured_speed_model" not in s["params"]
        assert s["params"]["pitch_projection"] is False

    def test_records_pitch_projection(self) -> None:
        s = self.step(DeadReckoningConfig(pitch_projection=True))
        assert s["params"]["pitch_projection"] is True


class TestHorizontalFraction:
    def test_cos_of_pitch_up_or_down(self) -> None:
        pitch = np.radians([0.0, 60.0, -60.0, 90.0])
        np.testing.assert_allclose(horizontal_fraction(pitch), [1.0, 0.5, 0.5, 0.0], atol=1e-12)

    def test_missing_pitch_counts_as_level(self) -> None:
        np.testing.assert_allclose(horizontal_fraction(np.array([np.nan, 0.0])), [1.0, 1.0])
