# Copyright (c) 2025-2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

import itertools
import warnings
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import AwareDatetime, BaseModel, Field, model_validator


class ProcessingMode(str, Enum):
    """
    Defines the processing mode for the pipeline.

    LAB: Post-hoc analysis using acausal filters (filtfilt) for maximum accuracy.
         Matches R implementation.
    SIMULATION: Real-time simulation using causal filters (lfilter/EMA).
                Simulates on-tag processing constraints.
    """

    LAB = "LAB"
    SIMULATION = "SIMULATION"


class CalibrationMode(str, Enum):
    """
    Defines how sensor calibration parameters are determined.

    BATCH_COMPUTE: Calculate from the full dataset (R-style, acausal).
    FIXED: Use pre-determined constants (Real-time/Tag-style).
    """

    BATCH_COMPUTE = "batch_compute"
    FIXED = "fixed"


class SpeedModel(str, Enum):
    """
    Defines the model used for speed estimation (dead reckoning).
    """

    CONSTANT = "constant"
    ODBA_SCALED = "odba_scaled"


class TrackModel(str, Enum):
    """
    Defines how the horizontal track is placed relative to the deployment's position fixes.

    DEAD_RECKONING: The pseudo track as integrated, anchored at the start fix.

    FIX_PINNED: The pseudo track rotated and scaled so it starts and ends on the fixes.
    Use when heading is trustworthy.

    FIX_INTERPOLATION: Linear in time between the fixes (the Brownian bridge mean). Use when
    heading is unreliable; depth and orientation still come from the tag.
    """

    DEAD_RECKONING = "dead_reckoning"
    FIX_PINNED = "fix_pinned"
    FIX_INTERPOLATION = "fix_interpolation"


class SensorSigns(str, Enum):
    """
    Sign convention of the recorded accelerometer and magnetometer, against the R pipeline's.

    R_SCRIPT: as the R pseudotrack script assumes. The accelerometer reports gravity (z = +1 g
              on a level tag, before the attachment correction) and the magnetometer reports
              the field.
    NEGATED: both are recorded with the opposite sign and are negated on load. The Wildlife
             Computers MK10 accelerometer reports specific force (at rest X = 0, Y = 0,
             Z = -9.8 m/s/s, with +Z pointing out of the base; MK10 user guide, Sensor
             Configuration), and on RED001 the magnetometer then reads opposite to the field:
             with the accelerometer's own sign, the field would dip 63 degrees upward. Left as
             recorded, pitch comes out with the wrong sign and the heading mirrored north to
             south (180 minus the true heading); a fix-pinned track keeps the mirrored shape.
    """

    R_SCRIPT = "r_script"
    NEGATED = "negated"


class CurrentCorrectionConfig(BaseModel):
    """
    Ocean-current drift added to the dead-reckoned track (post-facto mode).

    The tag measures the animal's motion through the water, and the water itself moves. With a
    forcingkit URL set, the simulator samples ocean u and v along the thinned track at the
    animal's depth and adds their displacement to each dead-reckoning step, before the track
    model places the track. Needs the deployment's start fix and the optional
    ``forcingkit-client`` package (``pip install biologger-sim[currents]``, Python 3.11+).
    ``ocean_store`` reads a local parent-ocean store instead of the service. Off when both
    are None.
    """

    forcingkit_url: str | None = None
    # A local parent-ocean store in forcingkit's z-v3 layout (u, v on time, z, lat, lon), read
    # directly instead of the service: model output the service does not serve, such as a
    # regional ocean model's run. Takes precedence over forcingkit_url.
    ocean_store: Path | None = None
    # The ocean model forcingkit should use ("necofs", "doppio", "hycom"); None lets it pick the
    # finest model covering the box, with fallback. A store from any other model is refused.
    # Needs a forcingkit service that takes the donor option; not with ocean_store.
    donor: str | None = None
    # One forcing sample per interval; the parent ocean resolves hours and kilometers.
    sample_interval_s: float = Field(default=60.0, gt=0.0)
    # Levels of the parent-ocean store: (spacing_m, down_to_m) bands from the surface down, with
    # vertical_spacing_m below the last band. Uniform 10 m levels lost NECOFS's near-surface
    # shear: against its own sigma profiles they differed by a median 6.0 cm/s (p95 20 cm/s) in
    # the top 25 m, 1.24 km of drift over WHOI.001 (2026-12-04); with these bands, and fewer
    # levels, it is a median 0.3 cm/s (p95 1.3 cm/s). None asks for uniform levels every
    # vertical_spacing_m. Needs a forcingkit service that takes z_bands (an older one ignores it
    # and serves uniform levels). A local ocean_store keeps its own levels, so neither applies.
    z_bands: list[tuple[float, float]] | None = Field(
        default_factory=lambda: [(1.0, 10.0), (2.0, 60.0), (5.0, 150.0), (10.0, 300.0)]
    )
    vertical_spacing_m: float = Field(default=25.0, gt=0.0)
    # The current is requested in windows of this many seconds (one forcing store each), which
    # bounds memory on long or wide tracks; None asks for the whole track at once.
    window_s: float | None = Field(default=21600.0, gt=0.0)
    # Client-side chunk cache; None uses forcingkit-client's default.
    cache_dir: Path | None = None
    # Seconds to wait for the service to build a store that is not cached yet.
    timeout_s: float = Field(default=1800.0, gt=0.0)
    # The current is sampled where the placed track is: the first pass samples along the
    # through-water track, each later pass along the track the previous pass placed, until the
    # placed track moves less than convergence_m between passes or max_passes is reached.
    # max_passes 1 is the single pass along the through-water track (before 2026-11-18).
    # 30 covers the multi-day tracks: the 19A0564 whale shark pinned run settled in 22 passes,
    # WHOI.001 pinned in 13 (2026-11-20); 6 and then 12 left both unsettled.
    max_passes: int = Field(default=30, ge=1)
    convergence_m: float = Field(default=50.0, gt=0.0)

    @model_validator(mode="after")
    def _donor_needs_the_service(self) -> "CurrentCorrectionConfig":
        if self.donor and self.ocean_store is not None:
            raise ValueError(
                "current_correction.donor picks a forcingkit model; not with ocean_store"
            )
        return self

    @property
    def enabled(self) -> bool:
        return bool(self.forcingkit_url or self.ocean_store)


class DeadReckoningConfig(BaseModel):
    """Configuration for dead reckoning and speed estimation."""

    # Left unset, the mode decides (PipelineConfig): odba_scaled when streaming, constant in Lab
    # Mode, whose post-facto dead reckoning implements only constant_speed_m_s.
    speed_model: SpeedModel = SpeedModel.ODBA_SCALED
    constant_speed_m_s: float = 1.0
    # Lab Mode: integrate speed x cos(pitch), the horizontal part of the through-water speed.
    # Off (the default) keeps the R scripts' integration, which treats all speed as horizontal.
    pitch_projection: bool = False
    odba_speed_factor: float = 2.0
    track_model: TrackModel = TrackModel.DEAD_RECKONING
    # Bound for the space-time prism; None uses the species default (core/species.py).
    max_sustained_speed_m_s: float | None = None
    current_correction: CurrentCorrectionConfig = Field(default_factory=CurrentCorrectionConfig)


class MountSegment(BaseModel):
    """A tag package move: from ``start_utc`` on, the tag sits on the animal differently."""

    start_utc: AwareDatetime
    # The tag's rotation about its own z axis from this move on (as mount_yaw_deg).
    mount_yaw_deg: float = 0.0
    # This mount's attachment roll and pitch, after its yaw, for Simulation Mode (as
    # locked_attachment_*_deg, which hold before the first move). Lab Mode computes each
    # mount's angles from its own records and ignores these.
    locked_attachment_roll_deg: float | None = None
    locked_attachment_pitch_deg: float | None = None


class CalibrationConfig(BaseModel):
    """Configuration for sensor calibration."""

    attachment_angle_mode: CalibrationMode = Field(
        default=CalibrationMode.BATCH_COMPUTE,
        description="Method for determining attachment angle.",
    )
    magnetometer_mode: CalibrationMode = Field(
        default=CalibrationMode.BATCH_COMPUTE,
        description="Method for determining magnetometer offsets.",
    )

    # Fixed values (optional, used if mode is FIXED)
    locked_attachment_roll_deg: float | None = None
    locked_attachment_pitch_deg: float | None = None

    locked_mag_offset_x: float | None = None
    locked_mag_offset_y: float | None = None
    locked_mag_offset_z: float | None = None
    locked_mag_sphere_radius: float | None = None

    # Sign convention of the recorded accelerometer and magnetometer. With NEGATED, the raw
    # channels are negated on load, so locked attachment angles and magnetometer offsets
    # refer to the negated values.
    sensor_signs: SensorSigns = SensorSigns.R_SCRIPT

    # Rotation of the tag about its own z axis on the animal, in degrees: 0 for a tag mounted
    # with +x forward, 180 for one mounted reversed (+x toward the tail). The accelerometer and
    # magnetometer x and y are rotated back on load, after sensor_signs. A reversed tag left
    # at 0 reads pitch with the wrong sign and the heading 180 degrees off; WHOI.002_20260626's
    # small Axy reads that way until its package moved on 2026-07-03.
    mount_yaw_deg: float = 0.0

    # Package moves (Lab Mode). Each entry starts a new mount at start_utc with its own
    # mount_yaw_deg; mount_yaw_deg above holds before the first. The attachment roll and pitch
    # are then computed for each mount from its own records, whatever attachment_angle_mode
    # says. WHOI.002_20260626's small Axy moved on 2026-07-03 at 09:59 UTC.
    mount_segments: list[MountSegment] = Field(default_factory=list)

    @model_validator(mode="after")
    def _mounts_in_order(self) -> "CalibrationConfig":
        starts = [m.start_utc for m in self.mount_segments]
        if any(b <= a for a, b in itertools.pairwise(starts)):
            raise ValueError("calibration.mount_segments start_utc values must increase")
        return self

    # Fit and remove an accelerometer offset that grows linearly with depth (per axis, with a
    # common scale), so that the static acceleration measures 1 g at every depth. For tags
    # whose accelerometer shifts under pressure, such as WHOI.001's Axy (+0.06 g per 100 m on
    # x); see io.data_loader.correct_accel_depth_bias.
    accel_depth_bias: bool = False


class DepthAlgorithm(str, Enum):
    """
    Defines the algorithm used for depth estimation.

    ACAUSAL_INTERP: Post-hoc, full-batch interpolation (R-compatible).
    CAUSAL_SAMPLE_HOLD: Simple hold/nearest neighbor for real-time.
    PITCH_FUSED: Depth from swim speed and pitch, corrected by the readings (Lab Mode).
    """

    ACAUSAL_INTERP = "acausal_interpolate"
    CAUSAL_SAMPLE_HOLD = "causal_sample_hold"
    OFF = "off"
    PITCH_FUSED = "pitch_fused"


class DepthReadings(str, Enum):
    """How pitch_fused finds the depth sensor's readings in the depth column.

    RAW: records with a depth value, where the column is NaN between readings.
    HELD: the start of each run of equal values, for a column that holds each reading until
    the next (sample-and-hold).
    SLOPE_CHANGES: slope breaks, for a column already interpolated between readings.
    AUTO: RAW when at most half the records hold a value; else HELD when the value changes,
    at the median, only every 3 records or more; else SLOPE_CHANGES.
    """

    AUTO = "auto"
    RAW = "raw"
    HELD = "held"
    SLOPE_CHANGES = "slope_changes"


class DepthSmoother(str, Enum):
    """pitch_fused's backward pass: RTS (Rauch-Tung-Striebel), or NONE (forward filter only)."""

    RTS = "rts"
    NONE = "none"


class ClockSource(str, Enum):
    """
    Defines the source of time steps for integration.

    FIXED_FREQ: Use fixed 1/sampling_rate_hz steps. (R-Compatible)
    SENSOR_TIME: Use actual differential timestamps from sensor data.
    """

    FIXED_FREQ = "fixed_frequency"
    SENSOR_TIME = "sensor_timestamps"


class PitchFusedConfig(BaseModel):
    """Parameters of the pitch_fused depth filter (core.depth.pitch_fused).

    The q_* values are process-noise densities: the standard deviation each state gains per
    square-root second.
    """

    depth_readings: DepthReadings = DepthReadings.AUTO
    # Swim speed the filter relaxes toward (m/s); None takes dead_reckoning.constant_speed_m_s.
    speed_prior_m_s: float | None = Field(default=None, gt=0)
    speed_tau_s: float = Field(default=120.0, gt=0)  # relaxation time of the speed (s)
    q_depth_m: float = Field(default=0.05, ge=0)  # m per sqrt(s)
    q_speed_m_s: float = Field(default=0.05, ge=0)  # m/s per sqrt(s)
    q_pitch_offset_deg: float = Field(default=0.5, ge=0)  # deg per sqrt(s)
    sigma_sensor_m: float = Field(default=0.1, ge=0)  # sensor noise beyond its quantum (m)
    # A 0 m reading says "shallower than one sensor step", not "at 0 m".
    surface_censor: bool = True
    smoother: DepthSmoother = DepthSmoother.RTS
    step_s: float = Field(default=0.1, gt=0)  # filter time step (s), a whole number of records


class DepthConfig(BaseModel):
    """Configuration for depth estimation."""

    algorithm: DepthAlgorithm = DepthAlgorithm.CAUSAL_SAMPLE_HOLD
    # acausal_interpolate: estimate each continuous stretch of the record alone, so depth is
    # not blended across a gap in the recording (core.depth.r_interp.GAP_S).
    split_at_gaps: bool = True
    pitch_fused: PitchFusedConfig = Field(default_factory=PitchFusedConfig)


class ZMQConfig(BaseModel):
    """Configuration for ZeroMQ communication."""

    port: int = 5555
    host: str = "127.0.0.1"
    topic: str = "biologger/telemetry"


class EntityConfig(BaseModel):
    """Configuration for a single simulation entity."""

    sim_id: str
    tag_id: str | None = None  # Key for biologger_meta.csv (defaults to sim_id)
    input_file: Path
    sampling_rate_hz: int = 16  # Recording frequency of this specific entity

    # Temporal alignment
    start_time_offset: float = 0.0
    metadata_file: Path | None = None

    # Processing parameters (moved from top-level for per-entity control)
    clock_source: ClockSource = ClockSource.FIXED_FREQ  # Default: R-Compatible
    strict_r_parity: bool = False  # Enforce R-compatible settings
    calibration: CalibrationConfig = Field(default_factory=CalibrationConfig)
    depth_estimation: DepthConfig = Field(default_factory=DepthConfig)
    dead_reckoning: DeadReckoningConfig = Field(default_factory=DeadReckoningConfig)

    # Output control
    save_telemetry: bool = False

    @model_validator(mode="after")
    def enforce_r_parity(self) -> "EntityConfig":
        """Resets every option core/options.py forces to its R value, if strict mode is on."""
        if self.strict_r_parity:
            from biologger_sim.core.options import enforce_r_parity

            enforce_r_parity(self)
        return self


class SimulationConfig(BaseModel):
    """Configuration for simulation-wide settings."""

    entities: list[EntityConfig] = Field(default_factory=list)
    meta_file: Path | None = None  # Global biologger_meta.csv for species lookup

    playback_speed: float = 1.0  # Real-time multiplier (CLI --speed)
    loop: bool = False
    backend: str | None = None  # "cpu", "warp", "mlx", or None (auto)
    zmq: ZMQConfig = Field(default_factory=ZMQConfig)
    topobathykit_url: str = "http://garnet.internal:9595"

    @model_validator(mode="before")
    @classmethod
    def validate_simulation_source(cls, values: Any) -> Any:
        """Ensures that either 'entities' or 'input_file' (legacy/simple) is provided."""
        entities = values.get("entities")
        input_file = values.get("input_file")

        if not entities and not input_file:
            raise ValueError("Either 'entities' list or 'input_file' must be provided")

        # If entities is empty but input_file is set, populate entities with a default
        # and wrap it in a list so the validator below sees it.
        if not entities and input_file:
            # Use the filename as a default sim_id if not explicitly provided
            default_sim_id = Path(input_file).stem if isinstance(input_file, str) else "default"
            values["entities"] = [EntityConfig(sim_id=default_sim_id, input_file=input_file)]
        return values


class PipelineConfig(BaseModel):
    """Global multi-entity pipeline configuration."""

    mode: ProcessingMode = ProcessingMode.SIMULATION
    publish_zmq: bool = True
    simulation: SimulationConfig

    @model_validator(mode="after")
    def _speed_model_for_mode(self) -> "PipelineConfig":
        """Gives Lab Mode entities the speed model their runs use.

        Post-facto dead reckoning integrates at ``constant_speed_m_s`` only. An entity that
        leaves ``speed_model`` unset gets ``constant`` here, so the config saved with a run says
        what the run did; one that asks for another model gets a warning, and the run still uses
        the constant speed.
        """
        if self.mode != ProcessingMode.LAB:
            return self
        for entity in self.simulation.entities:
            dr = entity.dead_reckoning
            if "speed_model" not in dr.model_fields_set:
                dr.speed_model = SpeedModel.CONSTANT
            elif dr.speed_model != SpeedModel.CONSTANT:
                warnings.warn(
                    f"[{entity.sim_id}] speed_model {dr.speed_model.value} applies to the "
                    "streaming processor only; post-facto dead reckoning runs at "
                    "constant_speed_m_s",
                    UserWarning,
                    stacklevel=2,
                )
        return self
