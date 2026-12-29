# Copyright (c) 2025-2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.
#
# PostFactoProcessor - R-Compatible Post-Hoc Biologger Analysis
# ==============================================================
#
# Non-causal processor for post-facto biologger data analysis.
# Achieves perfect R tie-out (<0.1° error target) through R-compatible filtering.
#
# Key Differences from StreamingProcessor:
#   - NON-CAUSAL: Uses centered filter (R's filter(sides=2, circular=TRUE))
#     instead of lfilter (causal)
#   - R-COMPATIBLE: Exact match with gRumble R package for scientific validation
#   - FIXED MEMORY: Streaming architecture with fixed buffer size (not in-memory batch)
#   - POST-HOC: Analysis after data collection complete, not real-time
#
# Processing Architecture:
#   1. Buffering: Maintains filt_len sample window for centered filter
#   2. Gsep: R-style centered filter (sides=2, circular=TRUE) for static/dynamic separation
#   3. Orientation: R-style pitchRoll2 from static acceleration
#   4. Output: Same schema as StreamingProcessor for drop-in compatibility
#
# For complete architecture documentation, see:
#   biologger_pseudotrack/postfacto/README.md (TODO)

import logging
import math
from array import array
from collections import deque
from datetime import datetime, timezone
from typing import Any, cast

import numpy as np
from numpy.typing import NDArray

from biologger_sim.core import provenance
from biologger_sim.core.currents import CurrentDrift, compute_current_drift, make_sampler
from biologger_sim.core.depth import RAW_DEPTH_PARAMS, DepthResult, estimate_depth
from biologger_sim.core.georef import GeoReference
from biologger_sim.core.numeric_utils import safe_float
from biologger_sim.core.processor_interface import BiologgerProcessor, TrackUnavailableError
from biologger_sim.core.track_models import apply_track_model, fix_pinning_factor
from biologger_sim.core.types import (
    ClockSource,
    DeadReckoningConfig,
    DepthAlgorithm,
    DepthConfig,
    SpeedModel,
    TrackModel,
)
from biologger_sim.functions.filters import gsep_batch_circular, gsep_streaming
from biologger_sim.functions.rotation import xb, yb
from biologger_sim.io.zmq_publisher import ZMQPublisher


def horizontal_fraction(pitch_rad: NDArray[np.float64]) -> NDArray[np.float64]:
    """cos(pitch): the fraction of the through-water speed that is horizontal. A record
    without a pitch (NaN) counts as level, so it moves as it would without the projection."""
    return np.nan_to_num(np.cos(np.asarray(pitch_rad, dtype=np.float64)), nan=1.0)


def yaw_matrix(deg: float) -> NDArray[np.float64]:
    """Row-vector rotation about z: ``v @ yaw_matrix(deg)`` turns x toward y by ``deg``, as
    ``apply_mount_yaw`` does to the sensor channels on load."""
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    return np.array([[c, s, 0.0], [-s, c, 0.0], [0.0, 0.0, 1.0]])


def attachment_angles(accel: NDArray[np.float64]) -> tuple[float, float]:
    """Attachment roll and pitch (rad) from the mean acceleration, as the R scripts compute
    them: roll from the mean y and z, then pitch from the roll-corrected mean x and z."""
    pos_mean = accel.mean(axis=0)
    roll = float(np.arctan2(pos_mean[1], pos_mean[2]))
    pos_mean2 = (accel @ xb(roll)).mean(axis=0)
    return roll, float(np.arctan(pos_mean2[0] / pos_mean2[2]))


def fill_between_logged(values: NDArray[np.float64]) -> NDArray[np.float64] | None:
    """Fills the NaNs between logged values by linear interpolation in record order, holding the
    first and last logged values flat beyond them; None when nothing was logged."""
    logged = ~np.isnan(values)
    if not logged.any():
        return None
    x = np.arange(len(values))
    filled: NDArray[np.float64] = np.where(
        logged, values, np.interp(x, x[logged], values[logged])
    ).astype(np.float64)
    return filled


# A light reading stands for an output record at most this far away in time (s). The tags log
# light every 0.5 to 1.04 s.
LIGHT_MAX_AGE_S = 2.0
# A standard export can repeat each light reading on every accelerometer record. A repeated value
# is kept once per this interval (s), so the readings held in memory stay few.
LIGHT_REPEAT_S = 0.5


def nearest_logged(
    t: NDArray[np.float64],
    t_logged: NDArray[np.float64],
    values: NDArray[np.float64],
    max_age_s: float,
) -> NDArray[np.float64] | None:
    """The logged value nearest in time to each ``t``, NaN where none lies within ``max_age_s``;
    None when nothing was logged. Each value is one logged reading, never a blend of two."""
    if len(t_logged) == 0:
        return None
    order = np.argsort(t_logged, kind="stable")
    tl, v = t_logged[order], values[order]
    after = np.clip(np.searchsorted(tl, t), 0, len(tl) - 1)
    before = np.maximum(after - 1, 0)
    near = np.where(np.abs(t - tl[before]) <= np.abs(tl[after] - t), before, after)
    out: NDArray[np.float64] = np.where(np.abs(tl[near] - t) <= max_age_s, v[near], np.nan)
    return out


class PostFactoProcessor(BiologgerProcessor):
    """
    Post-facto (non-causal) biologger processor for R-compatibility.

    This processor uses R's centered moving average filter (filter(sides=2, circular=TRUE))
    to achieve exact tie-out with the gRumble R package. Unlike StreamingProcessor which uses
    causal lfilter (trailing window), this uses a centered window looking both forward and
    backward in time, which is only possible for post-hoc analysis.

    Memory Footprint:
        - Fixed size: O(filt_len) samples (48 samples @ 16Hz for 3s window)
        - Independent of dataset size (unlike batch/ which loads all data)

    Validation Target:
        - <0.1° error vs R (pitch, roll, heading)
        - Exact ODBA/VeDBA match
    """

    def __init__(
        self,
        filt_len: int = 48,
        freq: int = 16,
        debug_level: int = 0,
        r_exact_mode: bool = False,
        compute_attachment_angles: bool = True,
        locked_attachment_roll_deg: float | None = None,
        locked_attachment_pitch_deg: float | None = None,
        compute_mag_offsets: bool = True,
        locked_mag_offset_x: float | None = None,
        locked_mag_offset_y: float | None = None,
        locked_mag_offset_z: float | None = None,
        locked_mag_sphere_radius: float | None = None,
        depth_cfg: DepthConfig | None = None,
        zmq_publisher: ZMQPublisher | None = None,
        eid: int | None = None,
        sim_id: str | None = None,
        tag_id: str | None = None,
        clock_source: ClockSource = ClockSource.FIXED_FREQ,
        dr_cfg: DeadReckoningConfig | None = None,
        georef: GeoReference | None = None,
        **kwargs: Any,
    ) -> None:
        """
        Initialize PostFactoProcessor.

        Args:
            filt_len (int): Filter window length in samples (default 48 = 3s @ 16Hz)
            freq (int): Sampling frequency in Hz (default 16Hz)
            debug_level (int): Debug verbosity (0=off, 1=basic, 2=detailed)
            r_exact_mode (bool): Enable full R-exact compatibility (batch calibration
                from full dataset)
            compute_attachment_angles (bool): Compute attachment angles from data (True)
                or use locked values (False)
            locked_attachment_roll_deg (float): Pre-computed attachment roll angle
                (degrees)
            locked_attachment_pitch_deg (float): Pre-computed attachment pitch angle
            compute_mag_offsets (bool): Compute magnetometer offsets from data (True)
                or use locked values (False)
            locked_mag_offset_x (float): Pre-computed mag X-axis hard iron offset
            locked_mag_offset_y (float): Pre-computed mag Y-axis hard iron offset
            locked_mag_offset_z (float): Pre-computed mag Z-axis hard iron offset
            locked_mag_sphere_radius (float): Pre-computed mag calibration sphere radius
            depth_cfg (DepthConfig | None): Depth estimation configuration
            zmq_publisher (ZMQPublisher | None): Optional ZMQ publisher for real-time viz
            eid (int | None): Entity identifier for ZMQ publishing
            sim_id (str | None): Simulation view name for ZMQ publishing
            clock_source (ClockSource): Time step source for integration
                (FIXED_FREQ or SENSOR_TIME).
            dr_cfg (DeadReckoningConfig | None): Pseudo-track speed and track model
            georef (GeoReference | None): Deployment fixes used to place the track
            **kwargs: Additional parameters (for compatibility)
        """
        self.filt_len = filt_len
        self.freq = freq
        self.debug_level = debug_level
        self.r_exact_mode = r_exact_mode
        self.clock_source = clock_source
        self.true_integration = clock_source == ClockSource.SENSOR_TIME
        self.compute_attachment_angles = compute_attachment_angles
        self.compute_mag_offsets = compute_mag_offsets

        # Handle Depth Configuration
        if depth_cfg is None:
            depth_cfg = DepthConfig()

        # The estimators that need the whole depth column (the batch keeps it in r_exact_mode)
        enable_depth_interpolation = depth_cfg.algorithm in (
            DepthAlgorithm.ACAUSAL_INTERP,
            DepthAlgorithm.PITCH_FUSED,
        )
        self.enable_depth_interpolation = enable_depth_interpolation
        self.depth_cfg = depth_cfg
        # Set in _process_batch_data when the batch carried a depth column to estimate from.
        self.depth_result: DepthResult | None = None

        self.zmq_publisher = zmq_publisher
        self.eid = eid
        self.sim_id = sim_id
        self.tag_id = tag_id
        self.dr_cfg = dr_cfg if dr_cfg is not None else DeadReckoningConfig()
        self.georef = georef
        self.track_model_used = self.dr_cfg.track_model  # updated after batch calibration
        self.heading_correction_deg = 0.0  # set when a fix-pinned track rotates the heading
        # forcingkit sampler for the current correction; None builds one from the config.
        self.current_sampler: Any | None = kwargs.get("current_sampler")
        self.current_drift: CurrentDrift | None = None
        # Provenance for the track bundle, set by _add_current_drift and _place_track.
        self.current_correction_record: dict[str, Any] = {"configured": False, "applied": False}
        self.track_model_params: dict[str, float] = {}
        # Package moves (calibration.mount_segments, passed as cal_cfg): mount k holds from
        # mount_starts[k] (Unix s). The loader applied calibration.mount_yaw_deg to every
        # record, so each later mount is turned by its yaw less that one.
        cal_cfg = kwargs.get("cal_cfg")
        moves = list(getattr(cal_cfg, "mount_segments", None) or [])
        self.mount_starts = np.array([-np.inf, *(m.start_utc.timestamp() for m in moves)])
        self.mount_yaw_deg = [
            float(getattr(cal_cfg, "mount_yaw_deg", 0.0) or 0.0),
            *(float(m.mount_yaw_deg) for m in moves),
        ]
        # Per mount: the rotation into the animal's frame, and what the run records about it.
        self.mount_rotations: list[NDArray[np.float64]] = []
        self.mount_record: list[dict[str, Any]] = []
        self.track_quality: dict[str, float | None] = {}

        # Locked calibration parameters (for streaming mode)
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
        self.locked_mag_offset = (
            np.array(
                [
                    locked_mag_offset_x,
                    locked_mag_offset_y,
                    locked_mag_offset_z,
                    locked_mag_sphere_radius,
                ]
            )
            if all(
                x is not None
                for x in [
                    locked_mag_offset_x,
                    locked_mag_offset_y,
                    locked_mag_offset_z,
                    locked_mag_sphere_radius,
                ]
            )
            else None
        )

        # Computed calibration parameters (set during batch processing)
        self.computed_attachment_roll_rad: float | None = None
        self.computed_attachment_pitch_rad: float | None = None
        self.computed_mag_offset: NDArray[np.float64] | None = None

        # Circular buffer for R-style centered filter (needs filt_len samples)
        self.accel_buffer: deque[tuple[float, float, float]] = deque(maxlen=filt_len)
        self.mag_buffer: deque[tuple[float, float, float]] | None = (
            deque(maxlen=filt_len)
            if compute_mag_offsets or self.locked_mag_offset is not None
            else None
        )
        self.depth_buffer: deque[float] | None = deque() if enable_depth_interpolation else None

        # Record buffer for delayed processing (to align with centered filter output)
        # The centered filter introduces a delay of filt_len // 2 samples
        # We need to buffer the original records to emit them with the correct filtered values
        self.record_buffer: deque[dict[str, Any]] = deque(maxlen=filt_len)

        # Batch calibration data storage (only used in r_exact_mode)
        self.batch_accel_data: list[list[float]] | None = [] if r_exact_mode else None
        self.batch_mag_data: list[list[float]] | None = [] if r_exact_mode else None
        self.batch_depth_data: list[float] | None = (
            [] if r_exact_mode and enable_depth_interpolation else None
        )
        self.batch_velocity_data: list[float] | None = [] if r_exact_mode else None
        # Water temperature from the tag's external sensor, where the export has it.
        self.batch_temperature_data: list[float] | None = [] if r_exact_mode else None
        # Light readings and their times, on any record that has one (some tags log light on
        # records without acceleration).
        self.batch_light_times = array("d")
        self.batch_light_data = array("d")
        self.batch_timestamps: list[float] | None = [] if r_exact_mode else None
        self.batch_results: dict[str, Any] | None = None  # Store pre-computed results for Pass 2
        self.calibration_complete = False

        # Record counter
        self.record_count = 0
        self.valid_record_indices: set[int] = set()
        self.processing_idx = 0

        # Dead Reckoning State
        self.pseudo_x = 0.0
        self.pseudo_y = 0.0

        # Sub-second Interpolation State
        self.last_ts = -1.0
        self.sub_sec_idx = 0

        # Logger
        self.logger = logging.getLogger(__name__)
        if debug_level > 0:
            self.logger.setLevel(logging.DEBUG)

        self.logger.info(
            f"PostFactoProcessor initialized: filt_len={filt_len}, freq={freq}Hz, "
            f"r_exact_mode={r_exact_mode}, clock_source={clock_source}, "
            f"compute_attachment_angles={compute_attachment_angles}, "
            f"compute_mag_offsets={compute_mag_offsets}, "
            f"enable_depth_interpolation={enable_depth_interpolation}"
        )

    def _compute_attachment_angles_batch(self) -> None:
        """
        Compute attachment angles from full dataset using R-style colMeans approach.

        This implements the two-step rotation correction from
        swordRED_pseudotrack-clean.R (lines 135-147):
        1. Calculate roll from mean Y/Z components
        2. Apply Xb(roll) rotation, recalculate mean
        3. Calculate pitch from rotated mean X/Z components
        """
        if not self.batch_accel_data:
            self.logger.warning(
                "No batch acceleration data collected for attachment angle computation"
            )
            return

        # Convert list of [x, y, z] to numpy array
        accel_array = np.array(self.batch_accel_data)

        # Step 1: Calculate mean acceleration (R's colMeans)
        pos_mean = accel_array.mean(axis=0)

        # Step 2: Calculate roll from Y/Z components
        roll = np.arctan2(pos_mean[1], pos_mean[2])

        if self.debug_level >= 1:
            self.logger.debug(f"Batch calibration - posMean_Accel: {np.round(pos_mean, 3)}")
            self.logger.debug(f"Batch calibration - roll: {roll:.6f} rad ({np.degrees(roll):.2f}°)")

        # Step 3: Rotate accelerometer data by roll (R's %*% Xb(roll))
        accel_rotated = accel_array @ xb(roll)

        # Step 4: Recalculate mean from rotated data
        pos_mean2 = accel_rotated.mean(axis=0)

        if self.debug_level >= 1:
            self.logger.debug(f"Batch calibration - posMean_AccelR: {np.round(pos_mean2, 3)}")

        # Step 5: Calculate pitch from rotated X/Z components
        pitch = np.arctan(pos_mean2[0] / pos_mean2[2])

        if self.debug_level >= 1:
            self.logger.debug(
                f"Batch calibration - pitch: {pitch:.6f} rad ({np.degrees(pitch):.2f}°)"
            )

        # Store computed values
        self.computed_attachment_roll_rad = roll
        self.computed_attachment_pitch_rad = pitch

        self.logger.info(
            f"Computed attachment angles: roll={np.degrees(roll):.3f}°, "
            f"pitch={np.degrees(pitch):.3f}°"
        )

    def _compute_mag_offset_batch(self) -> None:
        """
        Compute magnetometer hard iron offsets from full dataset using R's MagOffset function.

        This implements MagOffset from swordRED_pseudotrack-clean.R (lines 21-33):
        Hard iron calibration using least squares to find sphere center and radius.
        """
        if not self.batch_mag_data:
            self.logger.warning("No batch magnetometer data collected for offset computation")
            return

        # Convert list of [x, y, z] to numpy array
        mag_array = np.array(self.batch_mag_data)

        # R's MagOffset function:
        # A = cbind(Mag[,1]*2, Mag[,2]*2, Mag[,3]*2, 1)
        # f = matrix(Mag[,1]^2 + Mag[,2]^2 + Mag[,3]^2, ncol=1)
        # C = solve(crossprod(A), crossprod(A, f))
        # rad = sqrt((C[1]^2 + C[2]^2 + C[3]^2) + C[4])

        a_mat = np.column_stack(
            [
                mag_array[:, 0] * 2,
                mag_array[:, 1] * 2,
                mag_array[:, 2] * 2,
                np.ones(len(mag_array)),
            ]
        )
        f = (mag_array[:, 0] ** 2 + mag_array[:, 1] ** 2 + mag_array[:, 2] ** 2).reshape(-1, 1)

        # Solve: C = (A^T A)^-1 (A^T f)
        c_vec = np.linalg.solve(a_mat.T @ a_mat, a_mat.T @ f).flatten()

        # Calculate sphere radius
        rad = np.sqrt(c_vec[0] ** 2 + c_vec[1] ** 2 + c_vec[2] ** 2 + c_vec[3])

        # Store as [offset_x, offset_y, offset_z, radius]
        self.computed_mag_offset = np.array([c_vec[0], c_vec[1], c_vec[2], rad])

        if self.debug_level >= 1:
            self.logger.debug(
                f"Batch calibration - MagOffset: {np.round(self.computed_mag_offset, 3)}"
            )

        self.logger.info(
            f"Computed mag offsets: x={c_vec[0]:.3f}, y={c_vec[1]:.3f}, "
            f"z={c_vec[2]:.3f}, radius={rad:.3f}"
        )

    def calibrate_from_batch_data(self) -> None:
        """
        Perform batch calibration from collected data.

        This should be called after the first pass through the dataset in r_exact_mode.
        Computes attachment angles and magnetometer offsets from full dataset.
        """
        if not self.r_exact_mode:
            self.logger.warning("calibrate_from_batch_data called but r_exact_mode is False")
            return

        self.logger.info("Starting batch calibration from full dataset...")

        # Compute attachment angles if requested
        if self.compute_attachment_angles and self.batch_accel_data:
            self._compute_attachment_angles_batch()

        # Compute magnetometer offsets if requested
        if self.compute_mag_offsets and self.batch_mag_data:
            self._compute_mag_offset_batch()

        # Pre-compute all results for Pass 2
        self._process_batch_data()

        self.calibration_complete = True
        self.logger.info("Batch calibration complete")

    def _process_batch_data(self) -> None:
        """
        Process the entire batch of data using R-exact methods (circular filtering).
        Populates self.batch_results.
        """
        if not self.batch_accel_data:
            return

        self.logger.info("Processing full batch with circular Gsep...")
        accel_data = np.array(self.batch_accel_data)

        # Get attachment angles
        att_roll, att_pitch = self._get_attachment_angles()

        # Rotate accelerometer data: per mount when the tag moved, else by the one attachment
        mount_rows = self._mount_rows(len(accel_data))
        if mount_rows is not None:
            self._fit_mounts(accel_data, mount_rows)
            accel_rotated = self._apply_mounts(accel_data, mount_rows)
        elif att_roll is not None and att_pitch is not None:
            # Apply Xb(roll) then Yb(pitch) rotation (R-style: Data %*% Rotation)
            accel_rotated = accel_data @ xb(att_roll)
            accel_rotated = accel_rotated @ yb(att_pitch)
        else:
            accel_rotated = accel_data

        # Apply Gsep with circular wrapping
        static, dynamic, odba, vedba = gsep_batch_circular(accel_rotated, self.filt_len)

        # Compute pitch/roll from static components (R's pitchRoll2)
        static_mag = np.sqrt(np.sum(static**2, axis=1))
        # Avoid division by zero
        static_mag[static_mag == 0] = 1.0
        static_norm = static / static_mag[:, np.newaxis]

        pitch_deg = -np.degrees(
            np.arctan2(static_norm[:, 0], np.sqrt(static_norm[:, 1] ** 2 + static_norm[:, 2] ** 2))
        )
        roll_deg = np.degrees(np.arctan2(static_norm[:, 1], static_norm[:, 2]))

        # Store results
        self.batch_results = {
            "static": static,
            "dynamic": dynamic,
            "ODBA": odba,
            "VeDBA": vedba,
            "pitch_deg": pitch_deg,
            "roll_deg": roll_deg,
            "pitch_rad": np.radians(pitch_deg),
            "roll_rad": np.radians(roll_deg),
            "accel_rotated": accel_rotated,
        }

        # Depth and vertical velocity (core.depth; acausal_interpolate is the R recipe), only
        # when the batch kept the depth column (acausal_interpolate or pitch_fused in
        # r_exact_mode).
        if self.batch_depth_data:
            self.depth_result = estimate_depth(
                self.depth_cfg,
                np.asarray(self.batch_timestamps, dtype=np.float64),
                self.batch_depth_data,
                self.batch_results["pitch_rad"],
                self.dr_cfg.constant_speed_m_s,
                self.freq,
            )
            self.batch_results["Depth"] = self.depth_result.depth
            self.batch_results["vertical_velocity"] = self.depth_result.vertical_velocity
            self.batch_results["depth_rate_m_s"] = self.depth_result.depth_rate_m_s
            if self.depth_result.speed_m_s is not None:
                self.batch_results["speed_from_depth_m_s"] = self.depth_result.speed_m_s
            if self.depth_result.depth_sigma_m is not None:
                self.batch_results["depth_sigma_m"] = self.depth_result.depth_sigma_m

        # Water temperature: tags log it at 1 Hz or slower between accelerometer records, so the
        # gaps are filled by linear interpolation between logged values (held flat before the
        # first and after the last), as depth is; no smoothing. Absent when nothing was logged.
        if self.batch_temperature_data:
            temp_arr = fill_between_logged(np.array(self.batch_temperature_data, dtype=np.float64))
            if temp_arr is not None:
                self.batch_results["temperature_c"] = temp_arr

        # Light level: the nearest reading in time, not interpolated, because a flash or a camera
        # light changes it within one reading.
        light = nearest_logged(
            np.asarray(self.batch_timestamps or [], dtype=np.float64),
            np.asarray(self.batch_light_times, dtype=np.float64),
            np.asarray(self.batch_light_data, dtype=np.float64),
            LIGHT_MAX_AGE_S,
        )
        if light is not None:
            self.batch_results["light_level"] = light

        # Store velocity if available (with interpolation)
        if self.batch_velocity_data:
            vel_arr = np.array(self.batch_velocity_data)
            # Interpolate NaNs if present
            nans = np.isnan(vel_arr)
            if np.any(nans):
                x = np.arange(len(vel_arr))
                # Only interpolate if we have at least some valid data
                if np.any(~nans):
                    vel_arr[nans] = np.interp(x[nans], x[~nans], vel_arr[~nans])

            # Apply smoothing (same as depth)
            window_size = int(self.freq * 5)
            if len(vel_arr) >= window_size:
                kernel = np.ones(window_size) / window_size
                pad_width = window_size // 2
                vel_padded = np.pad(vel_arr, pad_width, mode="edge")
                vel_smoothed = np.convolve(vel_padded, kernel, mode="valid")

                if len(vel_smoothed) > len(vel_arr):
                    vel_smoothed = vel_smoothed[: len(vel_arr)]

                vel_arr = vel_smoothed

            self.batch_results["velocity"] = vel_arr

        # Also process magnetometer if available
        if self.batch_mag_data:
            mag_data = np.array(self.batch_mag_data)
            mag_offset = self._get_mag_offset()

            if mag_offset is not None:
                # Apply hard iron offset and normalization
                # mag_offset is [x, y, z, radius]
                mag_adj = (mag_data - mag_offset[:3]) / mag_offset[3]

                # Rotate by attachment angles (per mount when the tag moved)
                if mount_rows is not None:
                    mag_rotated = self._apply_mounts(mag_adj, mount_rows)
                elif att_roll is not None and att_pitch is not None:
                    mag_rotated = mag_adj @ xb(att_roll)
                    mag_rotated = mag_rotated @ yb(att_pitch)
                else:
                    mag_rotated = mag_adj

                # Correct for pitch/roll (per-row local rotation)
                # R-style: Mag %*% Yb(-pitch) %*% Xb(roll)
                heading_deg = np.zeros(len(mag_data))

                # R-style Local Rotation Corrected Magnetometer
                # We use the row-vector convention: v_corr = v_rot @ Yb(-pitch) @ Xb(roll)
                for i in range(len(mag_data)):
                    p_rad = np.radians(pitch_deg[i])
                    r_rad = np.radians(roll_deg[i])

                    # Apply Yb(-p) then Xb(r)
                    # v_corr = v_rot @ Yb(-p) @ Xb(r)

                    m_vec = mag_rotated[i]
                    m_corr = m_vec @ yb(-p_rad)
                    m_corr = m_corr @ xb(r_rad)

                    # Heading
                    heading_deg[i] = math.degrees(math.atan2(-m_corr[1], m_corr[0]))

                self.batch_results["heading_deg"] = heading_deg
                self.batch_results["heading_rad"] = np.radians(heading_deg)
                self.batch_results["mag_rotated"] = mag_rotated

                # Calculate Pseudo Track (Dead Reckoning)
                # R: dat$pseudo_x <- cumsum(cos(dat$heading_radians) * (1 / freq) * 1)
                # pseudo_x is north, pseudo_y east. Constant speed (default 1 m/s, as in R);
                # speed_model odba_scaled is not wired here yet.
                # Uses REAL TIMESTAMPS when true integration is on, eliminating velocity jitter
                speed = self.dr_cfg.constant_speed_m_s
                dt = 1.0 / self.freq
                # The through-water speed used for every record, for the bundle and viewers.
                self.batch_results["speed_through_water"] = np.full(
                    len(self.batch_results["heading_rad"]), speed
                )
                # With pitch_projection only the horizontal part, speed x cos(pitch), moves
                # the track; speed_through_water stays the speed along the body axis.
                horizontal: float | NDArray[np.float64] = (
                    speed * horizontal_fraction(self.batch_results["pitch_rad"])
                    if self.dr_cfg.pitch_projection
                    else speed
                )

                if self.batch_timestamps and len(self.batch_timestamps) == len(
                    self.batch_accel_data
                ):
                    ts_arr = np.array(self.batch_timestamps)
                    # Calculate actual dt between samples
                    # Prepend assumption for first sample
                    dt_arr = np.diff(ts_arr, prepend=ts_arr[0] - (1.0 / self.freq))

                    # Calculate Clock Drift
                    # drift = Actual - Synthetic
                    # Synthetic = Start + i * (1/freq)
                    synthetic_ts = ts_arr[0] + np.arange(len(ts_arr)) * (1.0 / self.freq)
                    drift_arr = ts_arr - synthetic_ts

                    self.batch_results["clock_drift_sec"] = drift_arr

                    # Use real dt (True Integration) or fixed dt (R-Compat)
                    dt_vector = dt_arr if self.true_integration else np.full(len(dt_arr), dt)

                    self.batch_results["pseudo_x"] = np.cumsum(
                        np.cos(self.batch_results["heading_rad"]) * horizontal * dt_vector
                    )
                    self.batch_results["pseudo_y"] = np.cumsum(
                        np.sin(self.batch_results["heading_rad"]) * horizontal * dt_vector
                    )
                    self._require_heading()
                    self._add_current_drift(ts_arr, dt_vector)
                    self._place_track(ts_arr)
                else:
                    n_ts = len(self.batch_timestamps or [])
                    raise TrackUnavailableError(
                        f"{self.tag_id or 'this deployment'}: the batch has no timestamps "
                        f"matching the accelerometer samples ({n_ts} timestamps for "
                        f"{len(self.batch_accel_data)} samples), so the track cannot be "
                        "placed in time."
                    )

    def _mount_rows(self, n: int) -> list[NDArray[np.intp]] | None:
        """The record indices of each mount, or None when the tag never moved.

        A record without a timestamp counts as the first mount.
        """
        if len(self.mount_starts) < 2:
            return None
        ts = np.asarray(self.batch_timestamps or [], dtype=np.float64)
        if len(ts) != n:
            raise ValueError(
                f"{self.tag_id or 'this deployment'}: mount_segments need a timestamp for every "
                f"record ({len(ts)} timestamps for {n} records)"
            )
        k = np.searchsorted(self.mount_starts, np.nan_to_num(ts, nan=-np.inf), side="right") - 1
        return [np.flatnonzero(k == i) for i in range(len(self.mount_starts))]

    def _fit_mounts(self, accel: NDArray[np.float64], rows: list[NDArray[np.intp]]) -> None:
        """Each mount's rotation into the animal's frame: its yaw relative to the first, then
        the attachment roll and pitch computed from that mount's own records."""
        self.mount_rotations, self.mount_record = [], []
        base = self.mount_yaw_deg[0]
        for k, r in enumerate(rows):
            turn = yaw_matrix(self.mount_yaw_deg[k] - base)
            entry: dict[str, Any] = {
                "start_utc": None
                if k == 0
                else datetime.fromtimestamp(
                    float(self.mount_starts[k]), tz=timezone.utc
                ).isoformat(),
                "mount_yaw_deg": self.mount_yaw_deg[k],
                "records": len(r),
            }
            if len(r) == 0:
                self.mount_rotations.append(turn)
                entry.update(attachment_roll_deg=None, attachment_pitch_deg=None)
            else:
                roll, pitch = attachment_angles(accel[r] @ turn)
                self.mount_rotations.append(turn @ xb(roll) @ yb(pitch))
                entry.update(
                    attachment_roll_deg=round(math.degrees(roll), 3),
                    attachment_pitch_deg=round(math.degrees(pitch), 3),
                )
                self.logger.info(
                    f"Mount {k}: yaw {self.mount_yaw_deg[k]:.1f}, attachment roll "
                    f"{entry['attachment_roll_deg']:.3f}, "
                    f"pitch {entry['attachment_pitch_deg']:.3f} deg ({len(r)} records)"
                )
            self.mount_record.append(entry)

    def _apply_mounts(
        self, data: NDArray[np.float64], rows: list[NDArray[np.intp]]
    ) -> NDArray[np.float64]:
        """Rows of ``data`` (accelerometer, or offset-corrected magnetometer) in the animal's
        frame, each turned by its mount's rotation."""
        out = np.array(data, dtype=np.float64, copy=True)
        for r, m in zip(rows, self.mount_rotations, strict=True):
            out[r] = out[r] @ m
        return out

    def _require_heading(self) -> None:
        """Fails clearly when the track model needs a heading the data cannot give.

        A tag without a magnetometer (columns missing or empty) has no heading, so every
        dead-reckoned position is NaN. Dead reckoning and fix pinning then have nothing to
        place; fix interpolation needs only the fixes and goes ahead.
        """
        res = self.batch_results
        assert res is not None  # set by calibrate_from_batch_data before this is called
        if np.isfinite(res["heading_rad"]).any():
            return
        model = self.dr_cfg.track_model
        why = (
            f"{self.tag_id or 'this deployment'}: no heading, because the magnetometer "
            "columns are missing or empty"
        )
        if model in (TrackModel.DEAD_RECKONING, TrackModel.FIX_PINNED):
            raise TrackUnavailableError(
                f"{why}; track_model {model.value} needs a dead-reckoned track. Use "
                "track_model: fix_interpolation, which needs only the start and end fixes."
            )
        self.logger.warning(f"{why}; the {model.value} track is placed from the fixes alone")

    def _add_current_drift(
        self, ts_arr: NDArray[np.float64], dt_vector: NDArray[np.float64]
    ) -> None:
        """Adds ocean-current drift to the batch pseudo track, when configured.

        Keeps the through-water track as pseudo_x_water / pseudo_y_water and the per-record
        current as current_u / current_v. A failure (no service, no package, no coverage) logs
        and leaves the track uncorrected, so a replay never depends on the service being up.
        """
        cfg = self.dr_cfg.current_correction
        if not cfg.enabled:
            self.current_correction_record = {"configured": False, "applied": False}
            return
        record: dict[str, Any] = {
            "configured": True,
            "applied": False,
            "forcingkit_url": cfg.forcingkit_url,
            "sample_interval_s": cfg.sample_interval_s,
            "vertical_spacing_m": cfg.vertical_spacing_m,
            "z_bands": [list(b) for b in cfg.z_bands] if cfg.z_bands else None,
            "window_s": cfg.window_s,
        }
        self.current_correction_record = record
        res = self.batch_results
        assert res is not None  # set by calibrate_from_batch_data before this is called
        if self.georef is None:
            self.logger.warning("Current correction needs a start fix; track left uncorrected")
            record["error"] = "no start fix"
            return
        if not np.isfinite(res["pseudo_x"]).any():
            self.logger.warning("Current correction needs a dead-reckoned track; none (no heading)")
            record["error"] = "no dead-reckoned track (no heading)"
            return
        water_n, water_e = res["pseudo_x"], res["pseudo_y"]
        # Pass 1 samples along the through-water track; each later pass samples along the track
        # the previous pass placed (the track model applied to water track plus drift), so the
        # current comes from where the track ends up. Stops when the placed track moves less
        # than convergence_m between passes.
        at_n, at_e = water_n, water_e
        shifts: list[float] = []
        try:
            sampler = self.current_sampler or make_sampler(cfg)
            store = getattr(sampler, "provenance", None)
            if isinstance(store, dict):  # a local store: its name, path tail, commit, run time
                record["ocean_store"] = store
            # A named model goes to forcingkit with every request; the store it serves must be
            # that model's (an older service ignores the option and picks its own).
            ocean_options: dict[str, Any] = {"vertical_spacing_m": cfg.vertical_spacing_m}
            # Finer levels near the surface (CurrentCorrectionConfig.z_bands), only when set, so
            # a request without them is the one a uniform-level service has always answered.
            if cfg.z_bands:
                ocean_options["z_bands"] = [list(b) for b in cfg.z_bands]
            if cfg.donor:
                ocean_options["donor"] = cfg.donor
                record["donor_requested"] = cfg.donor
            for _ in range(cfg.max_passes):
                drift = compute_current_drift(
                    sampler,
                    ts_arr,
                    at_n,
                    at_e,
                    res.get("Depth"),
                    self.georef,
                    dt_vector,
                    sample_interval_s=cfg.sample_interval_s,
                    window_s=cfg.window_s,
                    **ocean_options,
                )
                served = drift.attrs.get("forcingkit_ocean_donor")
                if cfg.donor and served != cfg.donor:
                    raise ValueError(
                        f"asked forcingkit for the {cfg.donor} model and was served {served!r}"
                    )
                placed_n, placed_e, _ = apply_track_model(
                    self.dr_cfg.track_model,
                    ts_arr,
                    water_n,
                    water_e,
                    self.georef,
                    drift.drift_north,
                    drift.drift_east,
                )
                shifts.append(float(np.max(np.hypot(placed_n - at_n, placed_e - at_e))))
                at_n, at_e = placed_n, placed_e
                if len(shifts) > 1 and shifts[-1] <= cfg.convergence_m:
                    break
        except Exception as e:
            self.logger.error(f"Current correction failed, track left uncorrected: {e}")
            record["error"] = str(e)
            return
        if len(shifts) > 1 and shifts[-1] > cfg.convergence_m:
            self.logger.warning(
                f"Current sampling did not settle in {cfg.max_passes} passes: the placed track "
                f"still moved {shifts[-1]:.0f} m on the last pass"
            )
        res["pseudo_x_water"] = res["pseudo_x"]
        res["pseudo_y_water"] = res["pseudo_y"]
        res["pseudo_x"] = res["pseudo_x"] + drift.drift_north
        res["pseudo_y"] = res["pseudo_y"] + drift.drift_east
        res["current_u"], res["current_v"] = drift.u, drift.v
        res["current_missing"] = drift.missing.astype(np.float64)
        if drift.w is not None:
            res["current_w"] = drift.w
        self.current_drift = drift
        # How the portal names and credits the model: a local store's own identity attributes; a
        # forcingkit donor is named by its id (donor_used). w_source says whether the vertical
        # current is the model's own ("model") or computed from continuity ("continuity").
        store_info = record.get("ocean_store") or {}
        identity = {
            "donor_label": store_info.get("model_label"),
            "donor_credit": store_info.get("model_credit"),
            "donor_caveat": store_info.get("caveat"),
            "w_source": store_info.get("w_source") or drift.attrs.get("forcingkit_ocean_w_source"),
        }
        record.update(
            {
                "applied": True,
                # The donor forcingkit actually used, which can differ from the one asked for
                # (July 2025 fell back from NECOFS to HYCOM).
                "donor_used": drift.attrs.get("forcingkit_ocean_donor"),
                "samples": drift.n_samples,
                "missing": drift.n_missing,
                # Whether the parent gave a vertical velocity (exported as current_up_m_s).
                "vertical": drift.w is not None,
                **{k: v for k, v in identity.items() if v},
                "missing_policy": "still water",
                # Largest move of the placed track per pass; the first is from the through-water
                # track. Converged when the last is within convergence_m.
                "passes": len(shifts),
                "pass_shift_max_m": [round(s, 1) for s in shifts],
                "convergence_m": cfg.convergence_m,
                "converged": len(shifts) > 1 and shifts[-1] <= cfg.convergence_m,
                "drift_end_m": {
                    "north": float(drift.drift_north[-1]),
                    "east": float(drift.drift_east[-1]),
                },
                "forcingkit_attrs": drift.attrs,
            }
        )
        self.logger.info(
            f"Current correction: {drift.n_samples} samples ({drift.n_missing} missing), "
            f"drift at end {drift.drift_north[-1]:.0f} m N, {drift.drift_east[-1]:.0f} m E, "
            f"donor {drift.attrs.get('forcingkit_ocean_donor', '?')}"
        )

    def _place_track(self, ts_arr: NDArray[np.float64]) -> None:
        """Applies the configured track model to the batch pseudo track.

        Keeps the integrated track as pseudo_x_raw / pseudo_y_raw and replaces pseudo_x /
        pseudo_y (north, east meters from the start fix) with the placed track.
        """
        res = self.batch_results
        assert res is not None  # set by calibrate_from_batch_data before this is called
        res["pseudo_x_raw"] = res["pseudo_x"]
        res["pseudo_y_raw"] = res["pseudo_y"]
        # With the current applied, the track model places the through-water track and adds the
        # drift unrotated (core/track_models.py); pin_args carries both for the pinning factor.
        drift = self.current_drift if "pseudo_x_water" in res else None
        if drift is not None:
            pin_args: tuple[Any, ...] = (
                res["pseudo_x_water"],
                res["pseudo_y_water"],
                self.georef,
                drift.drift_north,
                drift.drift_east,
            )
        else:
            pin_args = (res["pseudo_x"], res["pseudo_y"], self.georef)
        north, east, used = apply_track_model(self.dr_cfg.track_model, ts_arr, *pin_args)
        res["pseudo_x"], res["pseudo_y"] = north, east
        self.track_model_used = used
        self.logger.info(f"Track model: {used.value} (configured {self.dr_cfg.track_model.value})")

        self.track_model_params = {}
        if used == TrackModel.FIX_PINNED and self.georef is not None:
            k_pin = fix_pinning_factor(ts_arr, *pin_args)
            if k_pin is not None:
                self.track_model_params = {
                    "scale": float(abs(k_pin)),
                    "rotation_deg": math.degrees(float(np.angle(k_pin))),
                }
        self.track_quality = self._end_fix_misses(
            ts_arr, res["pseudo_x_raw"], res["pseudo_y_raw"], north, east
        )

        # Pinning rotates the through-water track; rotate the heading the same way so the body
        # points along its path through the water. The rotation is the fixes' estimate of a
        # constant magnetometer heading bias, recorded as heading_correction_deg; the raw
        # heading is kept as heading_deg_raw.
        self.heading_correction_deg = 0.0
        if used == TrackModel.FIX_PINNED and self.georef is not None and "heading_deg" in res:
            k = fix_pinning_factor(ts_arr, *pin_args)
            if k is not None:
                rot = float(np.angle(k))
                res["heading_deg_raw"] = res["heading_deg"]
                corrected = np.angle(np.exp(1j * (res["heading_rad"] + rot)))
                res["heading_rad"] = corrected
                res["heading_deg"] = np.degrees(corrected)
                self.heading_correction_deg = math.degrees(rot)
                self.logger.info(
                    f"Heading corrected by {self.heading_correction_deg:.1f} deg to match the "
                    "fix-pinned track"
                )

    def _end_fix_misses(
        self,
        ts_arr: NDArray[np.float64],
        raw_north: NDArray[np.float64],
        raw_east: NDArray[np.float64],
        north: NDArray[np.float64],
        east: NDArray[np.float64],
    ) -> dict[str, float | None]:
        """Distance from the end fix to the track at the fix time, before and after placement.

        "Before" is the dead-reckoned track (with the current correction, when applied); for a
        fix-pinned track "after" is zero by construction. Both None without an end fix.
        """
        end_ne = self.georef.end_ne() if self.georef is not None else None
        if self.georef is None or self.georef.end is None or end_ne is None:
            return {"end_fix_miss_before_placement_m": None, "end_fix_miss_m": None}
        t_end = self.georef.end.t

        def miss(n: NDArray[np.float64], e: NDArray[np.float64]) -> float | None:
            ok = np.isfinite(n) & np.isfinite(e)
            if not ok.any():
                return None  # no positions to measure (no heading for a dead-reckoned track)
            return math.hypot(
                float(np.interp(t_end, ts_arr[ok], n[ok])) - end_ne[0],
                float(np.interp(t_end, ts_arr[ok], e[ok])) - end_ne[1],
            )

        return {
            "end_fix_miss_before_placement_m": miss(raw_north, raw_east),
            "end_fix_miss_m": miss(north, east),
        }

    def provenance_record(self) -> dict[str, Any]:
        """The pipeline steps and metrics (:mod:`biologger_sim.core.provenance`)."""
        cfg = self.dr_cfg
        # Post-facto dead reckoning always runs at constant_speed_m_s (odba_scaled is wired
        # only in the streaming processor), so the step records constant whatever is configured.
        dr_params: dict[str, Any] = {
            "true_integration": bool(self.true_integration),
            "max_sustained_speed_m_s": cfg.max_sustained_speed_m_s,
            "constant_speed_m_s": cfg.constant_speed_m_s,
            "pitch_projection": bool(cfg.pitch_projection),
        }
        if cfg.speed_model != SpeedModel.CONSTANT:
            dr_params["configured_speed_model"] = cfg.speed_model.value
        pipeline = []
        if self.mount_record:
            pipeline.append(
                provenance.step("orientation", "per_mount", {"mounts": self.mount_record})
            )
        pipeline.append(self._depth_step())
        pipeline.append(provenance.step("dead_reckoning", SpeedModel.CONSTANT.value, dr_params))

        cc = self.current_correction_record
        if cc.get("configured"):
            cc_params = {k: v for k, v in cc.items() if k not in ("configured", "applied")}
            pipeline.append(
                provenance.step(
                    "current_correction",
                    "ocean_store" if self.dr_cfg.current_correction.ocean_store else "forcingkit",
                    cc_params,
                    status="applied" if cc.get("applied") else "failed",
                )
            )

        placement = {
            "configured": cfg.track_model.value,
            **self.track_model_params,
            "heading_correction_deg": self.heading_correction_deg,
        }
        pipeline.append(provenance.step("placement", self.track_model_used.value, placement))

        q = self.track_quality
        metrics = [
            provenance.metric(
                "end_fix_miss_before_placement", q.get("end_fix_miss_before_placement_m"), "m"
            ),
            provenance.metric("end_fix_miss", q.get("end_fix_miss_m"), "m"),
        ]
        return {"pipeline": pipeline, "metrics": metrics}

    def _depth_step(self) -> dict[str, Any]:
        """The provenance ``depth`` step: the estimator that ran, or the raw depth column."""
        if self.depth_result is not None:
            r = self.depth_result
            return provenance.step("depth", r.algorithm_used.value, dict(r.params))
        configured = self.depth_cfg.algorithm
        if configured in (DepthAlgorithm.ACAUSAL_INTERP, DepthAlgorithm.PITCH_FUSED):
            # An estimator was configured, but the batch kept no depth column to estimate from
            # (not r_exact_mode, or no records), so each record kept its raw depth.
            return provenance.step(
                "depth",
                configured.value,
                {"reason": "no batch depth column; raw depth per record"},
                status="failed",
            )
        # causal_sample_hold and off: each record keeps its raw depth, vertical velocity 0.
        return provenance.step("depth", configured.value, dict(RAW_DEPTH_PARAMS))

    def _collect_light(self, timestamp: float, value: float) -> None:
        """Keeps a light reading and its time, thinning a value repeated between readings."""
        if math.isnan(value) or math.isnan(timestamp):
            return
        times, values = self.batch_light_times, self.batch_light_data
        if times and values[-1] == value and 0 <= timestamp - times[-1] < LIGHT_REPEAT_S:
            return
        times.append(timestamp)
        values.append(value)

    def _get_attachment_angles(self) -> tuple[float | None, float | None]:
        """Get attachment angles (either computed, locked, or None)."""
        if self.computed_attachment_roll_rad is not None:
            return self.computed_attachment_roll_rad, self.computed_attachment_pitch_rad
        elif self.locked_attachment_roll_rad is not None:
            return self.locked_attachment_roll_rad, self.locked_attachment_pitch_rad
        else:
            return None, None

    def _get_mag_offset(self) -> NDArray[np.float64] | None:
        """Get magnetometer offset (either computed, locked, or None)."""
        if self.computed_mag_offset is not None:
            return self.computed_mag_offset
        elif self.locked_mag_offset is not None:
            return self.locked_mag_offset
        else:
            return None

    def process(self, data: dict[str, Any] | np.ndarray) -> dict[str, Any]:
        """
        Process a single record using non-causal filtfilt.

        Args:
            data: Raw sensor record (dict or array)

        Returns:
            Dictionary with processed state, or minimal state if record is skipped.
        """
        # Increment record count
        self.record_count += 1
        record = data if isinstance(data, dict) else cast(dict[str, Any], data)

        # Extract accelerometer data (handle both quoted and unquoted field names)
        def get_field(record: dict[str, Any], quoted_name: str, unquoted_name: str) -> Any:
            return record.get(quoted_name, record.get(unquoted_name, "nan"))

        # Extract timestamp (look for internal DateTimeP from data_loader first, then Date)
        timestamp_obj = record.get("DateTimeP")
        if timestamp_obj is not None and not isinstance(timestamp_obj, float):
            # Already a datetime object from data_loader
            try:
                timestamp = timestamp_obj.timestamp()
            except (AttributeError, ValueError):
                timestamp = float("nan")
        else:
            # Try to extract Date (Excel serial date) and convert
            date_val = safe_float(
                get_field(record, '"Date"', "Date"),
                "Date",
                self.debug_level,
                self.record_count,
            )
            if not math.isnan(date_val):
                from datetime import datetime, timedelta, timezone

                base_date = datetime(1899, 12, 30, tzinfo=timezone.utc)
                try:
                    dt = base_date + timedelta(days=date_val)
                    timestamp = dt.timestamp()
                except Exception:
                    timestamp = float("nan")
            else:
                # Try Time as fallback
                timestamp = safe_float(
                    get_field(record, '"Time"', "Time"),
                    "Time",
                    self.debug_level,
                    self.record_count,
                )

        # Sub-second interpolation
        if not math.isnan(timestamp):
            # If timestamp matches previous, increment index
            if timestamp == self.last_ts:
                self.sub_sec_idx += 1
            else:
                self.last_ts = timestamp
                self.sub_sec_idx = 0

            # Apply offset: index * period
            # e.g. at 16Hz: 0.0, 0.0625, 0.125...
            timestamp += self.sub_sec_idx * (1.0 / self.freq)

        # 1. Collection Phase (Pass 1)
        if self.r_exact_mode and not self.calibration_complete:
            # Extract raw values for batch collection
            x_accel_raw = safe_float(
                get_field(record, '"int aX"', "int aX"),
                "int aX",
                self.debug_level,
                self.record_count,
            )
            y_accel_raw = safe_float(
                get_field(record, '"int aY"', "int aY"),
                "int aY",
                self.debug_level,
                self.record_count,
            )
            z_accel_raw = safe_float(
                get_field(record, '"int aZ"', "int aZ"),
                "int aZ",
                self.debug_level,
                self.record_count,
            )
            x_mag_raw = safe_float(
                get_field(record, '"int mX"', "int mX"),
                "int mX",
                self.debug_level,
                self.record_count,
            )
            y_mag_raw = safe_float(
                get_field(record, '"int mY"', "int mY"),
                "int mY",
                self.debug_level,
                self.record_count,
            )
            z_mag_raw = safe_float(
                get_field(record, '"int mZ"', "int mZ"),
                "int mZ",
                self.debug_level,
                self.record_count,
            )

            # Extract depth data (if available)
            depth_raw = (
                safe_float(
                    get_field(record, '"Depth"', "Depth"),
                    "Depth",
                    self.debug_level,
                    self.record_count,
                )
                if self.depth_buffer is not None
                else float("nan")
            )

            # Extract velocity data (if available)
            velocity_raw = (
                safe_float(
                    get_field(record, '"velocity"', "velocity"),
                    "velocity",
                    self.debug_level,
                    self.record_count,
                )
                if self.depth_buffer is not None
                else float("nan")
            )

            # Extract water temperature (the tag's external sensor), NaN where not logged
            temperature_raw = safe_float(
                get_field(record, '"External Temperature"', "External Temperature"),
                "External Temperature",
                self.debug_level,
                self.record_count,
            )

            if self.r_exact_mode:
                self._collect_light(
                    timestamp,
                    safe_float(
                        get_field(record, '"Light Level"', "Light Level"),
                        "Light Level",
                        self.debug_level,
                        self.record_count,
                    ),
                )

            # Check for validity (R script filters out NaNs in 'int aX')
            is_valid = (
                not math.isnan(x_accel_raw)
                and not math.isnan(y_accel_raw)
                and not math.isnan(z_accel_raw)
            )

            if is_valid:
                if self.batch_accel_data is not None:
                    self.batch_accel_data.append([x_accel_raw, y_accel_raw, z_accel_raw])
                if self.batch_mag_data is not None:
                    self.batch_mag_data.append([x_mag_raw, y_mag_raw, z_mag_raw])
                if self.batch_depth_data is not None:
                    self.batch_depth_data.append(depth_raw)
                if self.batch_velocity_data is not None:
                    self.batch_velocity_data.append(velocity_raw)
                if self.batch_temperature_data is not None:
                    self.batch_temperature_data.append(temperature_raw)
                if self.batch_timestamps is not None:
                    self.batch_timestamps.append(timestamp)

                # Store that this record_count was valid for Pass 2 indexing
                self.valid_record_indices.add(self.record_count)

            # Return minimal output during collection phase
            return {
                "record_count": self.record_count,
                "timestamp": timestamp,
                "X_Accel_raw": x_accel_raw,
                "Y_Accel_raw": y_accel_raw,
                "Z_Accel_raw": z_accel_raw,
                "skipped": not is_valid,
            }

        # 2. Processing Phase (Pass 2)
        if self.r_exact_mode and self.calibration_complete and self.batch_results:
            # Check if this record was actually included in the batch calculations
            if self.record_count not in self.valid_record_indices:
                return {
                    "record_count": self.record_count,
                    "timestamp": timestamp,
                    "skipped": True,
                }

            # Map the actual record index to its position in the filtered batch results
            res = self.batch_results
            idx = self.processing_idx
            self.processing_idx += 1

            x_accel_raw = safe_float(
                get_field(record, '"int aX"', "int aX"),
                "int aX",
                self.debug_level,
                self.record_count,
            )
            y_accel_raw = safe_float(
                get_field(record, '"int aY"', "int aY"),
                "int aY",
                self.debug_level,
                self.record_count,
            )
            z_accel_raw = safe_float(
                get_field(record, '"int aZ"', "int aZ"),
                "int aZ",
                self.debug_level,
                self.record_count,
            )
            x_mag_raw = safe_float(
                get_field(record, '"int mX"', "int mX"),
                "int mX",
                self.debug_level,
                self.record_count,
            )
            y_mag_raw = safe_float(
                get_field(record, '"int mY"', "int mY"),
                "int mY",
                self.debug_level,
                self.record_count,
            )
            z_mag_raw = safe_float(
                get_field(record, '"int mZ"', "int mZ"),
                "int mZ",
                self.debug_level,
                self.record_count,
            )
            depth_raw = safe_float(
                get_field(record, '"Depth"', "Depth"),
                "Depth",
                self.debug_level,
                self.record_count,
            )
            velocity_raw = safe_float(
                get_field(record, '"velocity"', "velocity"),
                "velocity",
                self.debug_level,
                self.record_count,
            )

            # Step 1: Apply attachment angle rotation to raw accelerometer (if available)
            static = res["static"][idx]
            dynamic = res["dynamic"][idx]
            accel_rot = res["accel_rotated"][idx]

            attachment_roll, attachment_pitch = self._get_attachment_angles()

            # Calculate final depth and velocity values
            final_depth = res["Depth"][idx] if "Depth" in res else depth_raw

            final_vertical_velocity = 0.0
            if "vertical_velocity" in res:
                final_vertical_velocity = res["vertical_velocity"][idx]

            # Use 0.0 for speed calc if vertical velocity is NaN
            vv_safe = final_vertical_velocity if not math.isnan(final_vertical_velocity) else 0.0

            # Compute 3D speed from vertical velocity + assumed horizontal speed (1.0 m/s)
            # This ensures invalid input velocity doesn't zero out the HUD
            final_velocity = math.sqrt(1.0**2 + vv_safe**2)

            output = {
                "record_count": self.record_count,
                "timestamp": timestamp,
                "X_Accel_raw": x_accel_raw,
                "Y_Accel_raw": y_accel_raw,
                "Z_Accel_raw": z_accel_raw,
                "X_Mag_raw": x_mag_raw,
                "Y_Mag_raw": y_mag_raw,
                "Z_Mag_raw": z_mag_raw,
                "Depth": final_depth,
                "velocity": final_velocity,
                "vertical_velocity": final_vertical_velocity,
                "X_Accel_rotate": accel_rot[0],
                "Y_Accel_rotate": accel_rot[1],
                "Z_Accel_rotate": accel_rot[2],
                "X_Static": static[0],
                "Y_Static": static[1],
                "Z_Static": static[2],
                "X_Dynamic": dynamic[0],
                "Y_Dynamic": dynamic[1],
                "Z_Dynamic": dynamic[2],
                "ODBA": res["ODBA"][idx],
                "VeDBA": res["VeDBA"][idx],
                "pitch_degrees": res["pitch_deg"][idx],
                "roll_degrees": res["roll_deg"][idx],
                "pitch_radians": res["pitch_rad"][idx],
                "roll_radians": res["roll_rad"][idx],
            }

            if "clock_drift_sec" in res:
                output["clock_drift_sec"] = res["clock_drift_sec"][idx]

            if "heading_deg" in res:
                output["heading_degrees"] = res["heading_deg"][idx]
                output["heading_radians"] = res["heading_rad"][idx]

            if "pseudo_x" in res:
                output["pseudo_x"] = res["pseudo_x"][idx]
                output["pseudo_y"] = res["pseudo_y"][idx]

            if "current_u" in res:
                output["current_u"] = res["current_u"][idx]
                output["current_v"] = res["current_v"][idx]
                output["current_missing"] = res["current_missing"][idx]
                if "current_w" in res:
                    output["current_w"] = res["current_w"][idx]

            if "speed_through_water" in res:
                output["speed_through_water"] = res["speed_through_water"][idx]

            if "temperature_c" in res:
                output["temperature_c"] = res["temperature_c"][idx]

            if "light_level" in res:
                output["light_level"] = res["light_level"][idx]

            for key in ("depth_rate_m_s", "speed_from_depth_m_s", "depth_sigma_m"):
                if key in res:
                    output[key] = res[key][idx]

            # Publish to ZMQ if enabled
            if self.zmq_publisher and self.eid is not None and self.sim_id is not None:
                self.zmq_publisher.publish_state(self.eid, self.sim_id, self.tag_id, output)

            return output

        # Get attachment angles (for rotation)
        attachment_roll, attachment_pitch = self._get_attachment_angles()

        # Step 1: Apply attachment angle rotation to raw accelerometer (if available)
        if attachment_roll is not None and attachment_pitch is not None:
            # Create numpy array for rotation
            accel_vec = np.array([x_accel_raw, y_accel_raw, z_accel_raw])
            # Apply Xb(roll) then Yb(pitch) rotation (R-style: Data %*% Rotation)
            # Note: We use vector @ matrix to match R's row-vector convention
            accel_rotated = accel_vec @ xb(attachment_roll)
            accel_rotated = accel_rotated @ yb(attachment_pitch)
            x_accel_rotate = accel_rotated[0]
            y_accel_rotate = accel_rotated[1]
            z_accel_rotate = accel_rotated[2]
        else:
            # No attachment angle correction - use raw values
            x_accel_rotate = x_accel_raw
            y_accel_rotate = y_accel_raw
            z_accel_rotate = z_accel_raw

        # Step 2: Apply filtfilt-based Gsep to rotated accelerometer
        (
            static_x,
            static_y,
            static_z,
            dyn_x,
            dyn_y,
            dyn_z,
            odba,
            vedba,
        ) = gsep_streaming(
            x_accel_rotate,
            y_accel_rotate,
            z_accel_rotate,
            self.filt_len,
            self.accel_buffer,
        )

        # Buffer the current record for delayed emission
        # We store the raw values and the computed rotation
        buffered_record = record.copy()
        buffered_record["_x_accel_rotate"] = x_accel_rotate
        buffered_record["_y_accel_rotate"] = y_accel_rotate
        buffered_record["_z_accel_rotate"] = z_accel_rotate
        self.record_buffer.append(buffered_record)

        # If we haven't filled the buffer enough to account for the centered filter delay,
        # we can't emit a valid record yet.
        # The centered filter output corresponds to the sample at index: len(buffer) - 1 - delay
        # delay = (filt_len - 1) // 2
        delay = (self.filt_len - 1) // 2
        if len(self.record_buffer) <= delay:
            return {}  # Still warming up

        # Retrieve the record that corresponds to the current filter output
        # The filter output (static_x, etc.) corresponds to the record 'delay' samples ago
        # record_buffer[-1] is current, record_buffer[-(delay+1)] is the target
        target_record = self.record_buffer[-(delay + 1)]

        # Step 3: Compute pitch and roll from static acceleration (R-style pitchRoll2)
        # Uses xb, yb rotation functions from biologger_sim.functions.rotation
        if not math.isnan(static_x):
            # Convert static acceleration to unit vector
            static_mag = math.sqrt(static_x**2 + static_y**2 + static_z**2)
            if static_mag > 0:
                static_x_norm = static_x / static_mag
                static_y_norm = static_y / static_mag
                static_z_norm = static_z / static_mag

                # Compute pitch and roll using R-style atan2
                # pitch = atan2(xb, sqrt(yb^2 + zb^2))
                # roll = atan2(yb, zb)
                pitch_rad = math.atan2(
                    static_x_norm, math.sqrt(static_y_norm**2 + static_z_norm**2)
                )
                roll_rad = math.atan2(static_y_norm, static_z_norm)
                pitch_deg = math.degrees(pitch_rad)
                roll_deg = math.degrees(roll_rad)
            else:
                pitch_rad = float("nan")
                roll_rad = float("nan")
                pitch_deg = float("nan")
                roll_deg = float("nan")
        else:
            pitch_rad = float("nan")
            roll_rad = float("nan")
            pitch_deg = float("nan")
            roll_deg = float("nan")

        # Step 4: Process magnetometer data (if available)
        mag_offset = self._get_mag_offset()
        if mag_offset is not None and not math.isnan(x_mag_raw):
            # Apply hard iron offset and normalization
            x_mag_adj = (x_mag_raw - mag_offset[0]) / mag_offset[3]
            y_mag_adj = (y_mag_raw - mag_offset[1]) / mag_offset[3]
            z_mag_adj = (z_mag_raw - mag_offset[2]) / mag_offset[3]

            # Rotate magnetometer by attachment angles (if available)
            if attachment_roll is not None and attachment_pitch is not None:
                mag_vec = np.array([x_mag_adj, y_mag_adj, z_mag_adj])
                # Apply Xb(roll) then Yb(pitch) rotation (R-style: Data %*% Rotation)
                mag_rotated = mag_vec @ xb(attachment_roll)
                mag_rotated = mag_rotated @ yb(attachment_pitch)
                x_mag_rotate = mag_rotated[0]
                y_mag_rotate = mag_rotated[1]
                z_mag_rotate = mag_rotated[2]
            else:
                x_mag_rotate = x_mag_adj
                y_mag_rotate = y_mag_adj
                z_mag_rotate = z_mag_adj

            # Correct magnetometer for pitch/roll (R-style, per-row local rotation)
            if not math.isnan(pitch_rad) and not math.isnan(roll_rad):
                mag_vec_corr = np.array([x_mag_rotate, y_mag_rotate, z_mag_rotate])
                # Apply Yb(-pitch) then Xb(roll) rotation (R-style: Data %*% Rotation)
                mag_corrected = mag_vec_corr @ yb(-pitch_rad)
                mag_corrected = mag_corrected @ xb(roll_rad)
                x_mag_corrected = mag_corrected[0]
                y_mag_corrected = mag_corrected[1]
                z_mag_corrected = mag_corrected[2]

                # Calculate heading from corrected magnetometer
                heading_rad = math.atan2(-y_mag_corrected, x_mag_corrected)
                heading_deg = math.degrees(heading_rad)
            else:
                x_mag_corrected = float("nan")
                y_mag_corrected = float("nan")
                z_mag_corrected = float("nan")
                heading_rad = float("nan")
                heading_deg = float("nan")
        else:
            x_mag_adj = float("nan")
            y_mag_adj = float("nan")
            z_mag_adj = float("nan")
            x_mag_rotate = float("nan")
            y_mag_rotate = float("nan")
            z_mag_rotate = float("nan")
            x_mag_corrected = float("nan")
            y_mag_corrected = float("nan")
            z_mag_corrected = float("nan")
            heading_rad = float("nan")
            heading_deg = float("nan")

        # Calculate Dead Reckoning (Pseudo Track)
        if not math.isnan(heading_rad):
            # R uses constant 1 m/s speed
            speed = 1.0
            delta_t = 1.0 / self.freq
            dx = speed * math.cos(heading_rad) * delta_t
            dy = speed * math.sin(heading_rad) * delta_t
            self.pseudo_x += dx
            self.pseudo_y += dy
        else:
            # If heading is NaN, position doesn't change (or should it be NaN?)
            # For visualization, keeping last known position is usually better than NaN
            pass

        # Build output record (expanded schema for R-compatibility)
        # Use target_record for raw values to ensure alignment
        # Get batch-computed vertical velocity (R-style smoothing applied in Pass 1)
        vert_vel = 0.0
        results = self.batch_results
        if results is not None and "vertical_velocity" in results:
            vv_list = results["vertical_velocity"]
            res_idx = self.record_count - 1 - delay
            if 0 <= res_idx < len(vv_list):
                vert_vel = vv_list[res_idx]

        # Calculate 3D velocity magnitude (Horizontal 1.0 m/s + Vertical Rate)
        # This provides a non-zero, dynamic velocity readout for the HUD
        total_speed_3d = math.sqrt(1.0 + vert_vel**2)

        # Build output record (expanded schema for R-compatibility)
        # Use target_record for raw values to ensure alignment
        output = {
            "record_count": self.record_count - delay,  # Adjust count for delay
            "X_Accel_raw": safe_float(
                get_field(target_record, '"int aX"', "int aX"),
                "int aX",
                0,
                0,
            ),
            "Y_Accel_raw": safe_float(
                get_field(target_record, '"int aY"', "int aY"),
                "int aY",
                0,
                0,
            ),
            "Z_Accel_raw": safe_float(
                get_field(target_record, '"int aZ"', "int aZ"),
                "int aZ",
                0,
                0,
            ),
            "X_Mag_raw": safe_float(
                get_field(target_record, '"int mX"', "int mX"),
                "int mX",
                0,
                0,
            ),
            "Y_Mag_raw": safe_float(
                get_field(target_record, '"int mY"', "int mY"),
                "int mY",
                0,
                0,
            ),
            "Z_Mag_raw": safe_float(
                get_field(target_record, '"int mZ"', "int mZ"),
                "int mZ",
                0,
                0,
            ),
            "Depth": safe_float(
                get_field(target_record, '"Depth"', "Depth"),
                "Depth",
                0,
                0,
            ),
            "X_Accel_rotate": target_record.get("_x_accel_rotate", float("nan")),
            "Y_Accel_rotate": target_record.get("_y_accel_rotate", float("nan")),
            "Z_Accel_rotate": target_record.get("_z_accel_rotate", float("nan")),
            "X_Static": static_x,
            "Y_Static": static_y,
            "Z_Static": static_z,
            "X_Dynamic": dyn_x,
            "Y_Dynamic": dyn_y,
            "Z_Dynamic": dyn_z,
            "ODBA": odba,
            "VeDBA": vedba,
            "pitch_radians": pitch_rad,
            "roll_radians": roll_rad,
            "pitch_degrees": pitch_deg,
            "roll_degrees": roll_deg,
            "X_Mag_adj": x_mag_adj,
            "Y_Mag_adj": y_mag_adj,
            "Z_Mag_adj": z_mag_adj,
            "X_Mag_rotate": x_mag_rotate,
            "Y_Mag_rotate": y_mag_rotate,
            "Z_Mag_rotate": z_mag_rotate,
            "X_Mag_corrected": x_mag_corrected,
            "Y_Mag_corrected": y_mag_corrected,
            "Z_Mag_corrected": z_mag_corrected,
            "heading_radians": heading_rad,
            "heading_degrees": heading_deg,
            "velocity": total_speed_3d,
            "vertical_velocity": vert_vel,
            "pseudo_x": self.pseudo_x,
            "pseudo_y": self.pseudo_y,
        }

        # Publish to ZMQ if enabled
        if self.zmq_publisher and self.eid is not None and self.sim_id is not None:
            if self.debug_level >= 2:
                self.logger.debug(f"Publishing to ZMQ: {output.get('record_count')}")
            self.zmq_publisher.publish_state(self.eid, self.sim_id, self.tag_id, output)

        if self.debug_level >= 2 and self.record_count <= 10:
            self.logger.debug(f"Record #{self.record_count}: {output}")

        return output

    def reset(self) -> None:
        """Reset processor to initial state."""
        self.accel_buffer.clear()
        if self.mag_buffer is not None:
            self.mag_buffer.clear()
        if self.depth_buffer is not None:
            self.depth_buffer.clear()
        self.record_buffer.clear()
        self.record_count = 0
        self.processing_idx = 0
        self.pseudo_x = 0.0
        self.pseudo_y = 0.0
        self.logger.info("PostFactoProcessor reset")

    def get_performance_summary(self) -> dict[str, Any]:
        """Get performance metrics."""
        return {
            "processor_type": "PostFactoProcessor",
            "records_processed": self.record_count,
            "filt_len": self.filt_len,
            "buffer_size": len(self.accel_buffer),
            "buffer_max_size": self.accel_buffer.maxlen,
        }

    def update_config(self, config_updates: dict[str, Any]) -> None:
        """Update processor configuration."""
        if "filt_len" in config_updates:
            self.filt_len = config_updates["filt_len"]
            # Recreate buffer with new size
            old_buffer = list(self.accel_buffer)
            self.accel_buffer = deque(old_buffer, maxlen=self.filt_len * 2)
            self.logger.info(f"Updated filt_len to {self.filt_len}")

        if "debug_level" in config_updates:
            self.debug_level = config_updates["debug_level"]
            self.logger.info(f"Updated debug_level to {self.debug_level}")

    def get_current_state(self) -> dict[str, Any]:
        """Get current processor state."""
        return {
            "record_count": self.record_count,
            "buffer_fill": len(self.accel_buffer),
            "buffer_capacity": self.accel_buffer.maxlen,
            "ready_for_output": len(self.accel_buffer) >= self.filt_len * 2,
        }

    def get_output_schema(self) -> list[str]:
        """Get list of output fields (R-compatible expanded schema)."""
        return [
            "record_count",
            "X_Accel_raw",
            "Y_Accel_raw",
            "Z_Accel_raw",
            "X_Mag_raw",
            "Y_Mag_raw",
            "Z_Mag_raw",
            "Depth",
            "X_Accel_rotate",
            "Y_Accel_rotate",
            "Z_Accel_rotate",
            "X_Static",
            "Y_Static",
            "Z_Static",
            "X_Dynamic",
            "Y_Dynamic",
            "Z_Dynamic",
            "ODBA",
            "VeDBA",
            "pitch_radians",
            "roll_radians",
            "pitch_degrees",
            "roll_degrees",
            "X_Mag_adj",
            "Y_Mag_adj",
            "Z_Mag_adj",
            "X_Mag_rotate",
            "Y_Mag_rotate",
            "Z_Mag_rotate",
            "X_Mag_corrected",
            "Y_Mag_corrected",
            "Z_Mag_corrected",
            "heading_radians",
            "heading_degrees",
            "velocity",
            "vertical_velocity",
            "pseudo_x",
            "pseudo_y",
        ]
