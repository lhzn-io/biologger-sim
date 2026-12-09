# Copyright (c) 2025-2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

import bisect
import logging
import math
from collections import deque
from collections.abc import Sequence
from typing import Any, cast

import numpy as np
from scipy.signal import butter, lfilter, lfilter_zi

from biologger_sim.core.ins import INSSolution
from biologger_sim.core.numeric_utils import safe_float
from biologger_sim.core.processor_interface import BiologgerProcessor
from biologger_sim.functions.depth_smoother import DepthSmoother
from biologger_sim.functions.rotation import xb, yb
from biologger_sim.io.zmq_publisher import ZMQPublisher
from biologger_sim.processors.lab import yaw_matrix

# A row-vector rotation as nine floats (row-major), so the per-record turn stays scalar math.
Rotation = tuple[float, float, float, float, float, float, float, float, float]


def mount_rotation(
    yaw_deg: float, roll_deg: float | None, pitch_deg: float | None
) -> Rotation | None:
    """``yaw_matrix(yaw) @ Xb(roll) @ Yb(pitch)`` as nine floats, the angles that are given;
    None when nothing turns."""
    m = yaw_matrix(yaw_deg)
    if roll_deg is not None and pitch_deg is not None:
        m = m @ xb(math.radians(roll_deg)) @ yb(math.radians(pitch_deg))
    elif yaw_deg % 360.0 == 0.0:
        return None
    return cast(Rotation, tuple(float(v) for v in m.ravel()))


def turn(x: float, y: float, z: float, m: Rotation | None) -> tuple[float, float, float]:
    """The row vector (x, y, z) times the rotation m (unchanged when m is None)."""
    if m is None:
        return x, y, z
    return (
        x * m[0] + y * m[3] + z * m[6],
        x * m[1] + y * m[4] + z * m[7],
        x * m[2] + y * m[5] + z * m[8],
    )


class StreamingProcessor(BiologgerProcessor):
    """
    Causal (real-time) streaming processor for digital twin and on-tag simulation.
    """

    def __init__(
        self,
        filt_len: int = 48,
        freq: int = 16,
        debug_level: int = 0,
        locked_attachment_roll_deg: float | None = None,
        locked_attachment_pitch_deg: float | None = None,
        locked_mag_offset_x: float | None = None,
        locked_mag_offset_y: float | None = None,
        locked_mag_offset_z: float | None = None,
        locked_mag_sphere_radius: float | None = None,
        ema_fast_alpha: float = 0.2,
        ema_slow_alpha: float = 0.02,
        ema_cross_threshold: float = 0.5,
        zmq_publisher: ZMQPublisher | None = None,
        eid: int | None = None,
        sim_id: str = "default",
        tag_id: str | None = None,
        dead_reckoning_speed_model: str = "odba_scaled",
        dead_reckoning_constant_speed: float = 1.0,
        dead_reckoning_odba_factor: float = 2.0,
        highpass_cutoff: float = 0.1,
        start_location: tuple[float, float] | None = None,
        topobathykit_url: str | None = None,
        mount_yaw_deg: float = 0.0,
        mount_segments: Sequence[Any] | None = None,
        **kwargs: Any,
    ) -> None:
        self.filt_len = filt_len
        self.freq = freq
        self.dt = 1.0 / freq
        self.debug_level = debug_level
        self.zmq_publisher = zmq_publisher
        self.eid = eid
        self.sim_id = sim_id
        self.tag_id = tag_id
        self.start_location = start_location
        self.topobathykit_url = topobathykit_url

        self.logger = logging.getLogger(__name__)
        if debug_level > 0:
            self.logger.setLevel(logging.DEBUG)

        self.ema_fast_alpha = ema_fast_alpha
        self.ema_slow_alpha = ema_slow_alpha
        self.ema_cross_threshold = ema_cross_threshold

        # Locked Calibration
        self.locked_attachment_roll_rad = (
            math.radians(locked_attachment_roll_deg)
            if locked_attachment_roll_deg is not None
            else None
        )
        self.locked_attachment_pitch_rad = (
            math.radians(locked_attachment_pitch_deg)
            if locked_attachment_pitch_deg is not None
            else None
        )

        # Package moves (calibration.mount_segments): mount k holds from mount_starts[k - 1]
        # (Unix s). The loader turned every record by mount_yaw_deg, so a later mount turns by
        # its yaw less that one, then by its own locked attachment angles. A mount without
        # them gets its yaw only.
        moves = list(mount_segments or [])
        self.mount_starts = [m.start_utc.timestamp() for m in moves]
        self.mount_rotations: list[Rotation | None] = [
            mount_rotation(0.0, locked_attachment_roll_deg, locked_attachment_pitch_deg)
        ]
        for m in moves:
            roll, pitch = m.locked_attachment_roll_deg, m.locked_attachment_pitch_deg
            if roll is None or pitch is None:
                logging.getLogger(__name__).warning(
                    f"Mount from {m.start_utc.isoformat()} has no locked attachment angles; "
                    "Simulation Mode turns it by its yaw only"
                )
                roll = pitch = None
            self.mount_rotations.append(
                mount_rotation(float(m.mount_yaw_deg) - float(mount_yaw_deg), roll, pitch)
            )

        # Lock mag offset if all values provided, else None
        self.locked_mag_offset: tuple[float, float, float, float] | None = None
        if all(
            x is not None
            for x in [
                locked_mag_offset_x,
                locked_mag_offset_y,
                locked_mag_offset_z,
                locked_mag_sphere_radius,
            ]
        ):
            self.locked_mag_offset = (
                float(locked_mag_offset_x or 0),
                float(locked_mag_offset_y or 0),
                float(locked_mag_offset_z or 0),
                float(locked_mag_sphere_radius or 1),
            )

        self.accel_buffer: deque[tuple[float, float, float]] = deque(maxlen=filt_len)
        self.accel_sum = [0.0, 0.0, 0.0]

        self.gravity = 9.81
        # INSSolution provides full Kalman filter depth estimation (match reference)
        self.ins_solution = INSSolution(sample_rate=freq, biological_constraints=None)
        self.current_time = 0.0  # Accumulated time for INSSolution

        self.dead_reckoning_speed_model = dead_reckoning_speed_model
        self.dead_reckoning_constant_speed = dead_reckoning_constant_speed
        self.dead_reckoning_odba_factor = dead_reckoning_odba_factor

        nyquist = 0.5 * freq
        self.highpass_b, self.highpass_a = butter(2, highpass_cutoff / nyquist, btype="high")
        self.highpass_zi_init = False

        self.record_count = 0
        self.pseudo_x = 0.0
        self.pseudo_y = 0.0
        self.last_timestamp: float | None = None

        self.depth_smoother = DepthSmoother(freq=freq)
        self.logger.info(f"StreamingProcessor initialized: filt_len={filt_len}, freq={freq}Hz")

    def reset(self) -> None:
        self.accel_buffer.clear()
        self.accel_sum = [0.0, 0.0, 0.0]
        self.record_count = 0
        self.pseudo_x = 0.0
        self.pseudo_y = 0.0
        self.highpass_zi_init = False
        self.ins_solution.reset()
        self.current_time = 0.0

    def process(self, record: dict[str, Any] | Any) -> dict[str, Any]:
        self.record_count += 1

        def get_field(record: dict[str, Any], q: str, u: str) -> float:
            return safe_float(record.get(q, record.get(u, 0.0)))

        # 1. Input Acquisition
        # Data is in 0.1g units
        ax_m = get_field(record, '"int aX"', "int aX")
        ay_m = get_field(record, '"int aY"', "int aY")
        az_m = get_field(record, '"int aZ"', "int aZ")
        if ax_m is None or ay_m is None or az_m is None:
            return {}
        # Ensure data is valid for math operations
        ax_m = float(ax_m)
        ay_m = float(ay_m)
        az_m = float(az_m)
        depth_raw = get_field(record, '"Depth"', "Depth")
        ts = record.get("timestamp", 0.0)

        # 2. Attachment Correction: Xb(roll) then Yb(pitch), after the mount's yaw when the
        # tag moved (the mount is the one whose start is at or before the record)
        mount = self.mount_rotations[
            bisect.bisect_right(self.mount_starts, safe_float(ts)) if self.mount_starts else 0
        ]
        ax_att, ay_att, az_att = turn(ax_m, ay_m, az_m, mount)

        # 3. Window Management (O(1))
        if len(self.accel_buffer) == self.filt_len:
            old = self.accel_buffer[0]
            self.accel_sum[0] -= old[0]
            self.accel_sum[1] -= old[1]
            self.accel_sum[2] -= old[2]

        self.accel_buffer.append((ax_att, ay_att, az_att))
        self.accel_sum[0] += ax_att
        self.accel_sum[1] += ay_att
        self.accel_sum[2] += az_att

        # Dead Reckoning Timing
        actual_dt = self.dt if self.last_timestamp is None else ts - self.last_timestamp
        if actual_dt <= 0:
            actual_dt = self.dt
        self.last_timestamp = ts

        # 4. Gsep & Static Components
        # During warmup: use raw accel as static approximation, 0 for dynamic
        # After warmup: proper Gsep separation
        warmup = len(self.accel_buffer) < self.filt_len
        if warmup:
            # Warmup: use raw acceleration as static estimate (assumes low motion at start)
            static_x, static_y, static_z = ax_att, ay_att, az_att
            # No dynamic separation yet - use 0 (reasonable for deployment start)
            dyn_x, dyn_y, dyn_z = 0.0, 0.0, 0.0
            odba_g = 0.0
        else:
            div = self.filt_len
            static_x, static_y, static_z = (
                self.accel_sum[0] / div,
                self.accel_sum[1] / div,
                self.accel_sum[2] / div,
            )
            dyn_x, dyn_y, dyn_z = ax_att - static_x, ay_att - static_y, az_att - static_z
            odba_g = (abs(dyn_x) + abs(dyn_y) + abs(dyn_z)) / 10.0

        # 5. Orientation (R-style)
        # static_x/y/z are always valid: raw accel during warmup, Gsep-averaged after
        ax_g, ay_g, az_g = static_x / 10.0, static_y / 10.0, static_z / 10.0

        mag_yz = math.sqrt(ay_g**2 + az_g**2)
        pitch_rad = -math.atan2(ax_g, mag_yz)
        roll_rad = math.atan2(ay_g, az_g) if abs(az_g) > 1e-6 or abs(ay_g) > 1e-6 else 0.0
        sp, cp = math.sin(pitch_rad), math.cos(pitch_rad)
        sr, cr = math.sin(roll_rad), math.cos(roll_rad)

        # 6. World-frame vertical acceleration (matching pseudotrack exactly)
        # Rotation: -sin(p)*ax + cos(p)*sin(r)*ay + cos(p)*cos(r)*az
        accel_world_z = -sp * ax_g + cp * sr * ay_g + cp * cr * az_g

        # Remove gravity: For level sensor, accel_world_z ≈ 1.0g, so subtract 1g
        accel_z_no_gravity = accel_world_z * self.gravity - self.gravity

        # 7. High-pass Filter (bias removal)
        # Use lfilter with zi state to support 4th order filter correctly
        # (Manual implementation was truncated to 2nd order)
        if not self.highpass_zi_init:
            # Initialize filter state matching reference
            # Use accel_z_no_gravity for initialization (assumes steady state at start)
            self.highpass_zi = lfilter_zi(self.highpass_b, self.highpass_a) * accel_z_no_gravity
            self.highpass_zi_init = True

        accel_z_filtered_array, self.highpass_zi = lfilter(
            self.highpass_b, self.highpass_a, [accel_z_no_gravity], zi=self.highpass_zi
        )
        accel_z_filtered = accel_z_filtered_array[0]
        # 8. Depth Processing via INSSolution (full Kalman predict+update cycle)
        # Update accumulated time for INSSolution
        self.current_time += actual_dt

        # During warmup (Gsep window not yet full), use 0.0 vertical accel to avoid unreliable
        # predictions. INS still runs to build up state, just without integrating it.
        if warmup:
            # Warmup: run INS but don't integrate unreliable vertical acceleration
            accel_world = np.array([0.0, 0.0, 0.0])
        else:
            # Post-warmup: full INS pipeline with filtered vertical acceleration
            accel_world = np.array([0.0, 0.0, accel_z_filtered])

        depth_measurement = depth_raw if not math.isnan(depth_raw) else None
        ins_result = self.ins_solution.update(
            accel_world, depth_measurement, actual_dt, self.current_time
        )
        depth_kalman_filtered = ins_result["depth_kalman_filtered"]

        # Apply multi-scale depth smoothing to KF output
        # Pass ODBA in 0.1g units to match pseudotrack's DepthSmoother thresholds
        odba_01g = abs(dyn_x) + abs(dyn_y) + abs(dyn_z)
        final_depth = self.depth_smoother.update(depth_kalman_filtered, odba_01g)

        # 9. Magnetometer & Heading (R-style)
        heading_deg = float("nan")
        if self.locked_mag_offset is not None:
            # Unpack with explicit None->0.0 fallback for type safety
            ox = self.locked_mag_offset[0] or 0.0
            oy = self.locked_mag_offset[1] or 0.0
            oz = self.locked_mag_offset[2] or 0.0
            orad = self.locked_mag_offset[3] or 1.0  # Avoid div by zero
            mx_val = get_field(record, '"int mX"', "int mX")
            my_val = get_field(record, '"int mY"', "int mY")
            mz_val = get_field(record, '"int mZ"', "int mZ")
            mx_n = (mx_val - ox) / orad
            my_n = (my_val - oy) / orad
            mz_n = (mz_val - oz) / orad

            # Attachment correction, the mount's as for the accelerometer
            mx_att_m, my_att_m, mz_att_m = turn(mx_n, my_n, mz_n, mount)

            # World Rotation (v @ Yb(-p) @ Xb(r))
            # Yb(-p): angle = -p. sin(-p) = -sp.
            # x' = x*c - z*(-s) = x*c + z*s
            # z' = x*(-s) + z*c = -x*s + z*c
            mx_m_p = mx_att_m * cp + mz_att_m * sp
            mz_m_p = -mx_att_m * sp + mz_att_m * cp
            my_m_w = my_att_m * cr - mz_m_p * sr
            mx_m_w = mx_m_p
            heading_deg = math.degrees(math.atan2(-my_m_w, mx_m_w))

        # 10. Dead Reckoning Integration
        speed = (
            max(0.0, odba_g * self.dead_reckoning_odba_factor)
            if self.dead_reckoning_speed_model == "odba_scaled"
            else self.dead_reckoning_constant_speed
        )
        dist = speed * actual_dt
        self.pseudo_x += (
            dist * math.cos(math.radians(heading_deg)) if not math.isnan(heading_deg) else 0.0
        )
        self.pseudo_y += (
            dist * math.sin(math.radians(heading_deg)) if not math.isnan(heading_deg) else 0.0
        )

        # 11. Derived Metrics & Publishing
        vedba_g = math.sqrt(dyn_x**2 + dyn_y**2 + dyn_z**2) / 10.0

        # Helper to sanitize NaN values for ZMQ (extension can't handle NaN in trail rendering)
        def nan_to_zero(x: float) -> float:
            return 0.0 if math.isnan(x) else x

        # 11b. Terrain / Altitude Processing
        seafloor_elevation = None
        altitude_above_seafloor = None

        # Try to find GPS coordinates
        # Common keys: "Latitude", "Longitude", "lat", "lon"
        lat = get_field(record, "Latitude", "lat")
        lon = get_field(record, "Longitude", "lon")

        if lat != 0.0 and lon != 0.0:
            pass  # We have valid GPS
        elif self.start_location is not None:
            # Estimate via Dead Reckoning (flat earth approx around start).
            # pseudo_x integrates cos(heading), so it is north; pseudo_y is east.
            start_lat, start_lon = self.start_location
            r_earth = 6371000.0
            lat_rad = math.radians(start_lat)
            d_lat = self.pseudo_x / r_earth
            # avoid div by zero at poles
            cos_lat = math.cos(lat_rad)
            d_lon = 0.0 if abs(cos_lat) < 1e-6 else self.pseudo_y / (r_earth * cos_lat)

            lat = start_lat + math.degrees(d_lat)
            lon = start_lon + math.degrees(d_lon)

        if lat != 0.0 and lon != 0.0:
            try:
                # Lazy init terrain client if needed (or init in __init__)
                if not hasattr(self, "terrain_client"):
                    from biologger_sim.io.topobathymetry_client import TopobathymetryClient

                    self.terrain_client = (
                        TopobathymetryClient(base_url=self.topobathykit_url)
                        if self.topobathykit_url
                        else TopobathymetryClient()
                    )
                    self._terrain_initialized = False

                # Prefetch logical grid once at startup (radius 1 = 3x3 tiles, ~10km area)
                if not self._terrain_initialized:
                    self.terrain_client.prefetch_grid(lat, lon, zoom=11, radius=1)
                    self._terrain_initialized = True

                # Fetch elevation (MSL)
                # Typically negative underwater. e.g. -100m.
                topo_z = self.terrain_client.get_elevation_bilinear(lat, lon)

                if topo_z is not None:
                    seafloor_elevation = topo_z
                    # Distance = AnimalDepth_MSL - Seafloor_MSL
                    # AnimalDepth_MSL = -Depth (since Depth is positive down)
                    # e.g. Depth=20 -> AnimalZ = -20. Seafloor = -100.
                    # Dist = -20 - (-100) = 80m.
                    altitude_above_seafloor = (-nan_to_zero(final_depth)) - seafloor_elevation

            except Exception as e:
                # Swallow terrain errors to keep loop running
                if self.record_count % 100 == 0:
                    self.logger.warning(f"Terrain lookup failed: {e}")

        result = {
            "record_count": self.record_count,
            "timestamp": ts,
            "Depth": nan_to_zero(final_depth),
            "roll_degrees": nan_to_zero(math.degrees(roll_rad)),
            "pitch_degrees": nan_to_zero(math.degrees(pitch_rad)),
            "heading_degrees": nan_to_zero(heading_deg),
            "pseudo_x": self.pseudo_x,
            "pseudo_y": self.pseudo_y,
            "latitude": lat if lat != 0.0 else None,
            "longitude": lon if lon != 0.0 else None,
            "Seafloor_Elevation": seafloor_elevation,
            "Altitude_Above_Seafloor": altitude_above_seafloor,
            "ODBA": nan_to_zero(odba_g),
            "VeDBA": nan_to_zero(vedba_g),
            "velocity": nan_to_zero(speed),
            "vertical_velocity": 0.0,  # TODO: Expose from KF
            "X_Dynamic": nan_to_zero(dyn_x / 10.0),
            "Y_Dynamic": nan_to_zero(dyn_y / 10.0),
            "Z_Dynamic": nan_to_zero(dyn_z / 10.0),
            "X_Static": nan_to_zero(static_x / 10.0),
            "Y_Static": nan_to_zero(static_y / 10.0),
            "Z_Static": nan_to_zero(static_z / 10.0),
        }

        if self.zmq_publisher:
            assert self.eid is not None
            self.zmq_publisher.publish_state(self.eid, self.sim_id, self.tag_id, result)

        return result

    def calibrate_from_batch_data(self) -> None:
        pass

    def get_performance_summary(self) -> dict[str, Any]:
        return {"processor_type": "StreamingProcessor", "records_processed": self.record_count}

    def update_config(self, config_updates: dict[str, Any]) -> None:
        pass

    def get_current_state(self) -> dict[str, Any]:
        return {
            "record_count": self.record_count,
            "X_Track": self.pseudo_x,
            "Y_Track": self.pseudo_y,
        }
