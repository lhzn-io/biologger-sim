=========================================
Pipeline Architecture: Lab vs Simulation
=========================================

The package provides **two processing pipelines** for different stages of the research
workflow. The top-level ``mode`` key of the YAML config selects one
(:class:`~biologger_sim.core.types.PipelineConfig`). In both pipelines, the per-entity settings
sit under ``simulation.entities``.

Lab Mode (Post-Facto)
=====================

**Batch Analysis & Validation**

The Lab Mode pipeline analyzes a complete dataset in one batch. It aims to reproduce the output of
the legacy R implementation. Every entity runs through
:class:`~biologger_sim.processors.lab.PostFactoProcessor`.

Characteristics
---------------

- **Memory**: Full dataset loaded into memory.
- **Processing**: Acausal algorithms (centered moving averages).
- **Calibration**: Batch computation from the full dataset (``batch_compute``, the default), or
  locked values (``fixed``).
- **Depth**: Acausal interpolation of missing values, or the ``pitch_fused`` filter (see
  below).

Configuration
-------------

A Lab Mode config (abridged from ``config/Swordfish-RED001_20220812_19A0564-postfacto.yaml``):

.. code-block:: yaml

   mode: LAB
   simulation:
     meta_file: ../datasets/biologger_meta.csv   # start and end fixes, species
     entities:
       - sim_id: sword_postfacto
         tag_id: RED001_20220812
         sampling_rate_hz: 16
         clock_source: fixed_frequency   # sensor_timestamps integrates the recorded time steps
         input_file: path/to/tag.csv
         calibration:
           attachment_angle_mode: batch_compute   # default
           magnetometer_mode: batch_compute       # default
           sensor_signs: negated                  # r_script (default) | negated
         depth_estimation:
           algorithm: acausal_interpolate
         dead_reckoning:
           track_model: fix_pinned

Clock Drift & Jitter
--------------------
Real tag clocks often jitter, so the actual sampling interval varies. Legacy R implementations
use **Fixed Step Integration** (``dt = 1/freq``), which ignores this jitter. Fixed steps produce
smooth tracks. Measured against real time, however, such a track implies that the animal speeds
up and slows down in inverse proportion to the clock jitter.

- **Default Behavior (R-Compatibility)**: ``clock_source: fixed_frequency`` uses a fixed ``dt``
  and matches the legacy R output exactly. Velocity computed as displacement over recorded time
  shows the jitter.
- **True Integration (``clock_source: sensor_timestamps``)**: Uses the recorded time deltas, so
  the integrated path follows the tag's clock. Velocity is stable, but positions differ slightly
  from the legacy R tracks. ``strict_r_parity: true`` forces ``fixed_frequency``.

**Diagnostic Output**:
Lab Mode adds a ``clock_drift_sec`` column to the output. The column measures how far the sensor
clock deviates from an ideal clock:
``clock_drift_sec = Timestamp_Actual - (Start_Time + Index * 1/Freq)``

Simulation Mode (Real-Time)
===========================

**On-Tag Algorithm Development**

The Simulation Mode pipeline processes data in real time, one sample at a time. It uses only
causal algorithms, with no lookahead. Entities run through
:class:`~biologger_sim.processors.streaming.StreamingProcessor`. The exception is an entity with
``strict_r_parity: true``, which runs through ``PostFactoProcessor``.

Characteristics
---------------

- **Memory**: Fixed memory footprint (O(1)).
- **Processing**: Causal algorithms (e.g., ``lfilter``, EMA).
- **Calibration**: Fixed parameters (``locked_*`` values). The streaming processor has no online
  calibration.
- **Depth**: Kalman filter nowcast from the last pressure sample and the vertical acceleration.

Configuration
-------------

A Simulation Mode config (abridged from ``config/Swordfish-RED001_20220812_19A0564-causal.yaml``):

.. code-block:: yaml

   mode: SIMULATION
   simulation:
     entities:
       - sim_id: sword_causal
         calibration:
           attachment_angle_mode: fixed
           magnetometer_mode: fixed
         depth_estimation:
           algorithm: causal_sample_hold

Streaming Algorithm (12 Steps)
==============================

The ``StreamingProcessor`` (:src:`processors/streaming.py`) implements a strictly causal motion
model, kept consistent with the validated post-facto pipelines. Each step processes data as it
arrives, with an O(1) memory footprint.

1. Input Acquisition
--------------------
The processor reads raw sensor values from the input record. Accelerometer values arrive in
**0.1 g units** (1 count = 0.1 g). Magnetometer values are raw ADC counts.

.. code-block:: python

   ax_m, ay_m, az_m = record["int aX"], record["int aY"], record["int aZ"]
   depth_raw = record["Depth"]

2. Attachment Correction
------------------------
The processor applies the locked attachment roll and pitch as rotation matrices (Rx, then Ry).
The rotation aligns the sensor frame with the animal's body frame.

.. math::

   \vec{a}_{att} = \vec{a}_{raw} \cdot R_x(\phi_{att}) \cdot R_y(\theta_{att})

Where :math:`\phi_{att}` is attachment roll and :math:`\theta_{att}` is attachment pitch.

3. Window Management (Causal Gsep)
----------------------------------
A trailing moving average over ``filt_len=48`` samples (3 seconds at 16 Hz) estimates the static
(gravity) component. Dynamic acceleration is the residual. ODBA, its summed absolute value, is
the activity proxy of :cite:t:`wilson2006`; :cite:t:`qasem2012` compare it with the vector norm
(VeDBA).

.. code-block:: python

   static_x = sum(buffer_x) / filt_len
   dyn_x = ax_att - static_x
   odba_g = (|dyn_x| + |dyn_y| + |dyn_z|) / 10.0  # Convert to g

**Warmup Behavior**: Until the window holds 48 samples, the static component equals the raw
acceleration, and dynamic acceleration and ODBA are 0.

4. Dead Reckoning Timing
------------------------
The time step is the difference between consecutive record timestamps. For the first record, and
whenever the difference is not positive, the time step is the nominal ``1 / freq``. The streaming
processor does not read ``clock_source``.

5. Orientation (R-style pitchRoll2)
-----------------------------------
The processor computes pitch and roll from the static acceleration vector with R-compatible
formulas:

.. math::

   \text{pitch} = -\arctan2(a_x^{static}, \sqrt{a_y^2 + a_z^2})

   \text{roll} = \arctan2(a_y^{static}, a_z^{static})

6. World Frame Transformation
-----------------------------
The processor rotates the acceleration from the body frame to the world frame (NED convention),
keeps the vertical component and removes gravity:

.. math::

   a_z^{world} = -\sin(\text{pitch}) \cdot a_x + \cos(\text{pitch})\sin(\text{roll}) \cdot a_y + \cos(\text{pitch})\cos(\text{roll}) \cdot a_z

   a_z^{no\_gravity} = a_z^{world} \times 9.81 - 9.81

7. High-Pass Filter (Bias Removal)
----------------------------------
A 2nd-order Butterworth high-pass filter (cutoff 0.1 Hz by default, ``highpass_cutoff``) removes
sensor bias and integration drift:

.. code-block:: python

   accel_z_filtered, zi = lfilter(highpass_b, highpass_a, [accel_z_no_gravity], zi=zi)

8. INS Depth Estimation (Kalman Filter)
---------------------------------------
A 2-state Kalman Filter (depth, vertical velocity) fuses:

- **Prediction**: Vertical acceleration integration (at the sampling rate, 16 Hz for the example
  tags)
- **Update**: Sparse pressure sensor depth measurements (about 1 Hz on the example tags)

Parameters: ``process_noise_depth=1e-4``, ``process_noise_velocity=1e-3``,
``measurement_noise=0.02``

9. Multi-Scale Depth Smoothing
------------------------------
``DepthSmoother`` blends three exponential moving averages (EMAs) of the Kalman depth, with time
constants of 3 s, 12 s and 45 s. The weights depend on activity, measured as ODBA in 0.1 g units:

- **Low activity** (ODBA at or below 0.15): 0.3 medium + 0.7 slow
- **High activity** (ODBA at or above 0.20): 0.4 fast + 0.6 medium
- **Between**: Linear blend of the two weightings

10. Magnetometer & Heading
--------------------------
The processor computes a tilt-compensated magnetic heading with the locked hard-iron calibration:

.. code-block:: python

   mx_n = (mx_raw - offset_x) / sphere_radius
   heading = atan2(-my_world, mx_world)

11. Dead Reckoning Integration
------------------------------
The processor updates the track position in the horizontal plane from heading and speed:

.. code-block:: python

   pseudo_x += speed * dt * cos(heading)
   pseudo_y += speed * dt * sin(heading)

The speed model applies to this streaming processor only. It is either ``odba_scaled`` (the
default when streaming, ``speed = odba_g * odba_speed_factor`` with a factor of 2.0; see
``StreamingProcessor`` in :src:`processors/streaming.py`) or ``constant`` (``constant_speed_m_s``,
1.0 m/s). Post-facto (Lab Mode) dead reckoning always integrates at ``constant_speed_m_s``, as the
R scripts do: a Lab Mode config that leaves ``speed_model`` unset gets ``constant``, and one that
sets ``odba_scaled`` gets a warning. See :doc:`tracks`.

12. Terrain and Altitude Processing
-----------------------------------
To relate the animal's motion to the seafloor, the simulator estimates geographic coordinates and
queries an external elevation service:

*   **GPS Estimation**: If the record has no latitude and longitude, the processor estimates them
    in real time with a flat-earth approximation. The estimate starts from the deployment's start
    location (from the metadata file) and adds the dead-reckoning displacement (``pseudo_x`` and
    ``pseudo_y``).
*   **Centralized Elevation Query**: The processor queries the ``topobathykit`` service at
    ``simulation.topobathykit_url`` (CLI ``--topobathykit-url``) through a caching client. The
    client fetches zoom 11 Web Mercator tiles and interpolates bilinearly. The service sets each
    tile's pixel spacing.
*   **Benthic Telemetry**: The processor computes the animal's height above the seafloor:

.. math::

   \text{Altitude\_Above\_Seafloor} = -\text{Depth} - \text{Seafloor\_Elevation}

Here ``Depth`` is positive down, and ``Seafloor_Elevation`` is the elevation of the sea bottom
relative to Mean Sea Level (MSL), typically negative. The processor adds ``Seafloor_Elevation``
and ``Altitude_Above_Seafloor`` to the ZMQ stream.


Hardware-Specific Parallel Backends
===================================

For large numbers of parallel entities (for example Monte Carlo simulations or swarms),
Simulation Mode can run the inertial steps in a GPU-resident backend. When ``backend`` is unset
(the default) or the requested backend is unavailable, each entity uses ``StreamingProcessor`` on
the CPU.

NVIDIA Warp (CUDA)
------------------
The Warp backend runs the Gsep ring buffers, running sums and orientation calculations on NVIDIA
GPUs, as JIT-compiled CUDA kernels.

* **Requirements:** NVIDIA GPU, CUDA driver, and ``warp-lang`` package.
* **Usage:** Set ``simulation.backend: warp``.

Apple MLX (Metal)
-----------------
The MLX backend targets Apple Silicon Macs. It runs on the Apple Silicon GPU (Metal) through
Apple's MLX machine learning framework, with execution graphs JIT-compiled by
``mlx.core.compile``.

* **Unified Memory:** On Apple Silicon the CPU and GPU share the same physical RAM, so loading data
  needs no copy. A discrete GPU instead receives data over PCIe, which is often a bottleneck.
* **Performance:** In a prototype benchmark on an Apple M4 Max (128 GB unified memory), the MLX
  backend reached 30.7M samples per second for 500,000 entities in blocks of 100,000. That is
  about 3x vectorized NumPy
  (``docs/analysis/20260606-apple-silicon-mlx-metal-optimization-planning.md``).
* **Requirements:** Apple Silicon Mac and ``mlx`` package.
* **Usage:** Set ``simulation.backend: mlx``.


Configuration Reference
=======================

Streaming Mode Configuration
----------------------------

The YAML below lists the configuration keys (global simulation parameters and per-entity options)
with their default values, from :mod:`biologger_sim.core.types`. ``sim_id`` and ``input_file``
are required. The ``locked_*`` values have no default.

.. code-block:: yaml

   mode: SIMULATION                      # SIMULATION (default) | LAB
   publish_zmq: true                     # CLI --no-publish-zmq turns it off
   simulation:
     playback_speed: 1.0                 # Real-time speed multiplier (CLI --speed)
     loop: false                         # Loop simulation playback
     backend: null                       # null (CPU) | warp | mlx
     meta_file: null                     # biologger_meta.csv: species and position fixes
     topobathykit_url: "http://garnet.internal:9595"   # tiled elevation service
     zmq:
       host: 127.0.0.1
       port: 5555
       topic: biologger/telemetry

     entities:
       - sim_id: sword_causal            # Unique identifier for this entity
         tag_id: null                    # Key in biologger_meta.csv (defaults to sim_id)
         input_file: path/to/data.csv    # Path to input CSV file
         sampling_rate_hz: 16            # Sensor sampling rate in Hz
         start_time_offset: 0.0
         clock_source: fixed_frequency   # fixed_frequency | sensor_timestamps
         strict_r_parity: false          # true: PostFactoProcessor with R-compatible settings

         calibration:
           attachment_angle_mode: batch_compute   # batch_compute | fixed
           magnetometer_mode: batch_compute       # batch_compute | fixed
           # Locked values, used by fixed mode and by the streaming processor
           locked_attachment_roll_deg: null
           locked_attachment_pitch_deg: null
           locked_mag_offset_x: null
           locked_mag_offset_y: null
           locked_mag_offset_z: null
           locked_mag_sphere_radius: null
           sensor_signs: r_script        # r_script | negated
           accel_depth_bias: false
           mount_yaw_deg: 0.0            # tag turned about its z on the animal (180: reversed)
           mount_segments: []            # package moves; see below (Lab Mode)

         depth_estimation:
           algorithm: causal_sample_hold # causal_sample_hold | acausal_interpolate | off
                                         # | pitch_fused (Lab Mode)
           split_at_gaps: true           # acausal_interpolate: no blending across recording gaps
           pitch_fused:                  # read only with algorithm: pitch_fused
             depth_readings: auto        # auto | raw | held | slope_changes
             speed_prior_m_s: null       # null: dead_reckoning.constant_speed_m_s
             speed_tau_s: 120.0          # relaxation time of the speed toward the prior (s)
             q_depth_m: 0.05             # process noise, m per sqrt(s)
             q_speed_m_s: 0.05           # process noise, m/s per sqrt(s)
             q_pitch_offset_deg: 0.5     # process noise, deg per sqrt(s)
             sigma_sensor_m: 0.1         # sensor noise beyond its quantum (m)
             surface_censor: true        # a 0 m reading means shallower than one step
             smoother: rts               # rts | none (forward filter only)
             step_s: 0.1                 # filter time step (s)

         dead_reckoning:
           speed_model: odba_scaled      # odba_scaled | constant; Simulation Mode only
           constant_speed_m_s: 1.0       # Speed when model=constant, and always in Lab Mode
           pitch_projection: false       # Lab Mode: integrate speed x cos(pitch)
           odba_speed_factor: 2.0        # Speed per g of ODBA when model=odba_scaled
           track_model: dead_reckoning   # Lab Mode placement; see Tracks and ocean currents

         save_telemetry: false           # Write output CSV

The deployment's start location is not a config key. It comes from the start fix in the metadata
file. The Gsep window length (``filt_len``) is not a config key either. It is a processor
constructor argument, and the pipeline always uses its default of 48 samples (3 s at 16 Hz).
``sampling_rate_hz`` reaches the processors as their ``freq`` argument.

Key Configuration Decisions
---------------------------

.. _interpolated-depth-gaps:

**depth_estimation.split_at_gaps** (Lab Mode, ``acausal_interpolate``):

The R recipe fills depth linearly over the sample index and then takes a 5 s mean over records,
so where the tag stopped recording it joins the depths on either side of the gap. With
``split_at_gaps`` (the default) the recipe runs on each continuous stretch alone:

- A gap is a time step longer than 1 s between records (2.5 record intervals where records are
  slower than 2.5 Hz). The exported deployments have steps of at most 0.09 s within a stretch;
  the only gaps are 19A0564_20250723's ten, of 33 s to 32 min.
- Each stretch is treated as a whole record: its ends are padded with the edge value and its
  vertical velocity starts at 0. A stretch without a depth reading is NaN.
- A record without gaps gives the same output with or without it.
- The provenance ``depth`` step records ``gap_threshold_s`` and ``stretches`` when the record
  was split. An ``acausal_interpolate`` track of a deployment with gaps that lacks both was made
  before the split existed, or with it off.

``strict_r_parity`` turns it off. ``pitch_fused`` handles gaps itself, by integrating no motion
across them, and splits when it falls back to interpolation.

**depth_estimation.algorithm: pitch_fused** (Lab Mode):

The depth sensors on these tags read about once a second in steps of 0.5 m (RED001) to 1 m
(the 2026 swordfish tags), so depth interpolated between readings changes only after the
animal has moved a step. ``pitch_fused`` predicts depth from the animal's motion, swim speed
times the sine of pitch, at the record rate, and corrects it at each reading with an extended
Kalman filter; a Rauch-Tung-Striebel pass then smooths it backward over the whole record
(``core/depth/pitch_fused.py``). The state is depth, swim speed along the body axis and a pitch
offset (the tag's mounting error and the angle of attack); the speed relaxes toward
``speed_prior_m_s`` while the animal swims level and its speed cannot be observed.

- Readings: the depth column comes in three forms, and each has its mode.

  - ``raw``: the records that hold a depth value, for a column NaN between readings (the
    R-era exports, RED001).
  - ``held``: the start of each run of equal values, for a column that holds each reading
    until the next (the 2025 swordfish exports: 25 records per reading at 25 Hz, steps of
    about 0.04 m). A run spanning several readings gets one reading per reading interval.
  - ``slope_changes``: the slope breaks plus one reading per interval along straight runs,
    for a column interpolated between readings (the 2026 swordfish exports).

  ``auto`` (the default) picks ``raw`` when at most half the records hold a value; else
  ``held`` when the value changes, at the median, only every 3 records or more; else
  ``slope_changes``. ``held`` and ``slope_changes`` skip any records left NaN
  (WHOI.001_20260728 has 176 at its start). On a held column ``slope_changes`` finds no
  slope breaks and no sensor step, so the run falls back (below) rather than read 1 s filler
  points as exact readings.
- A reading's variance is ``step^2 / 12 + sigma_sensor_m^2``, with ``step`` measured from the
  readings. With ``surface_censor``, a 0 m reading only says the animal is shallower than one
  step.
- Output: the ``Depth``, ``vertical_velocity`` (meters per record, as the R column) and
  ``depth_rate_m_s`` columns, plus ``speed_from_depth_m_s`` and ``depth_sigma_m``. The
  provenance ``depth`` step records the readings found, the sensor step, the median speed and
  pitch offset, and ``pitch_depth_corr``: the correlation, over 10 s windows, of the readings'
  depth rate with -sin(pitch), positive when the pitch has this package's sign (nose up
  positive).
- Fallback: with no pitch, no speed prior, fewer than two readings, ``slope_changes``
  readings with no sensor step, ``pitch_depth_corr``
  below -0.2 (a pitch of the wrong sign, from ``sensor_signs`` or ``mount_yaw_deg``), or a
  median pitch offset beyond 20 deg (the motion model does not fit the readings), the run
  uses ``acausal_interpolate``, logs a warning and records the reason in the ``depth`` step.

On a synthetic yo-yo diver (0.6 m/s, readings once a second on a 1 m grid) the fused depth
has 0.09 m RMS error against 0.11 m for interpolation, and a largest error of 0.27 m against
0.42 m; it recovers the speed within 1% and the pitch offset within 0.1 deg
(``tests/unit/test_depth_pitch_fused.py``). On RED001's stable period it finds 0.54 m/s and a
-0.9 deg offset. Depth feeds the current correction, so ``pitch_fused`` also changes
current-corrected tracks. ``strict_r_parity`` resets the algorithm to ``acausal_interpolate``.

**strict_r_parity**:

``true`` sets everything that decides whether the output matches the R scripts, with a warning
for each setting it changes: ``clock_source: fixed_frequency``, batch-computed attachment angles
and magnetometer offsets, ``depth_estimation.algorithm: acausal_interp``,
``depth_estimation.split_at_gaps: false`` (without a warning unless the config sets it),
``sensor_signs: r_script``, ``dead_reckoning.constant_speed_m_s: 1.0`` and
``dead_reckoning.pitch_projection: false``. It applies in either mode; in Simulation Mode it
also runs the entity through ``PostFactoProcessor``. Track models and current correction still
apply on top. ``tests/integration/test_lab_baseline.py`` runs RED001's stable period (19,202
records at 16 Hz) under this profile and compares pitch, roll, static acceleration, ODBA,
heading, depth, vertical velocity and the dead-reckoned track with the R output; heading and
track agree to about 1e-10.

**clock_source** (Lab Mode):

- ``fixed_frequency``: Uses the nominal dt = 1/sampling_rate. Matches the legacy R behavior.
- ``sensor_timestamps``: Uses the recorded timestamp deltas. Physically accurate, but differs
  from R.

**calibration.attachment_angle_mode**:

- ``batch_compute``: Computes the angles from the full dataset (Lab Mode).
- ``fixed``: Uses pre-computed angles from ``locked_attachment_*_deg``.

**calibration.mount_yaw_deg** and **calibration.mount_segments**:

``mount_yaw_deg`` is the tag's rotation about its own z axis on the animal: 0 for +x forward,
180 for a tag mounted reversed. The accelerometer and magnetometer x and y are rotated back on
load. When the package moved during the deployment, each move is an entry of
``mount_segments`` with the time it took effect and the new yaw; ``mount_yaw_deg`` holds before
the first. Lab Mode then computes the attachment roll and pitch for each mount from that
mount's own records, and the bundle's pipeline gains an ``orientation`` step (method
``per_mount``) listing each mount's start, yaw, angles and record count. The magnetometer's
hard-iron offset is fitted once for the whole record, since it moves with the tag.

Simulation Mode cannot fit angles from records it has not yet seen, so it takes each mount's
attachment angles from the config: ``locked_attachment_*_deg`` for the first mount, and the
entry's own ``locked_attachment_roll_deg`` and ``locked_attachment_pitch_deg`` for each move
(after its yaw). From an entry's ``start_utc`` on, the accelerometer and offset-corrected
magnetometer turn by the entry's yaw less ``mount_yaw_deg``, then by its angles. An entry
without angles turns by its yaw only, with a warning. Lab Mode ignores these per-entry angles.

.. code-block:: yaml

   calibration:
     mount_yaw_deg: 180.0             # reversed until the move
     mount_segments:
       - start_utc: "2026-07-03T09:59:00Z"
         mount_yaw_deg: 54.0
         locked_attachment_roll_deg: -135.5   # Simulation Mode only
         locked_attachment_pitch_deg: 20.4

**Finding the moves: detect-mounts.** ``python -m biologger_sim detect-mounts --input
<standard export>`` reads the record in chunks to 1 Hz means (WHOI.001_20260728, 37.4 M rows at
50 Hz: 10 s and 1.2 GB on garnet), then:

1. Segments the 10 min median gravity direction (static acceleration as a unit vector) by
   optimal partitioning: least-squares cost in units of the long-run noise variance (inflated
   by the residuals' lag-1 autocorrelation) plus ``--penalty`` x ln(blocks) per changepoint
   (default 4), segments at least 2 h. Each block's model includes a posture offset for its
   depth class (0-25, 25-50, 50-100, 100-200, 200-400, 400-600, below 600 m) shared by all
   segments, since swordfish hold a different posture at depth by day than near the surface
   at night. ``--max-depth-m 50`` segments on shallow records only, a check for animals whose
   posture at depth varies from day to day; a move made at depth is then placed at the next
   shallow stretch.
2. Places each changepoint to the minute and gives a 95% interval from a moving-block
   bootstrap (60 min blocks) of the minute residuals.
3. Fits each segment's ``mount_yaw_deg`` in the sim's own convention: the yaw whose pitch,
   leveled by the segment's attachment angles as Lab Mode levels it, best follows the climb
   rate (records faster than 0.1 m/s below 5 m), with a 95% interval from a bootstrap over
   hours. Matching the tag's pitch to the depth sensor's climb rate is the attachment-angle
   calibration of :cite:t:`kawatsu2010`.
4. Checks each changepoint within 24 h each side: the share of steep records
   (``|pitch| >= 30`` deg) whose pitch has the climb's sign, and the depth-rate speed
   climb / sin(pitch) :cite:p:`miller2004`, each side under its own mount and the after side
   under the before mount. A **turn** (yaw changes by 20 deg or more) moved the tag's forward axis; a **tilt**
   changed only the attachment roll and pitch.

It prints the ``calibration`` block, with one ``mount_segments`` entry per turn (tilts
commented out unless ``--include-tilts``) carrying the mount's attachment angles for
Simulation Mode, and the evidence tables. On WHOI.002_20260626 it
finds the move at 2026-07-03 09:58 UTC (127 deg; yaw 185 before, 55 after; sign agreement 1.00
on both sides under their own mounts, 0.24 after under the old one; speed 0.63 and 0.76 m/s).
The sensor signs must match the run config (``--sensor-signs``).

**dead_reckoning.speed_model** (Simulation Mode only, because Lab Mode always uses
``constant_speed_m_s``):

- ``constant``: Fixed speed (default 1.0 m/s). Simple and reproducible.
- ``odba_scaled``: Speed = ODBA (g) x ``odba_speed_factor``. The default in Simulation Mode and
  used only by the streaming processor; Lab Mode defaults to ``constant``. Responds more to
  activity, but is noisier.

**dead_reckoning.pitch_projection** (Lab Mode):

- ``false`` (default): All of the speed is horizontal, as in the R scripts.
- ``true``: Only speed x cos(pitch) moves the track, so steep climbs and dives cover less
  ground. See :doc:`tracks`. ``strict_r_parity: true`` turns it off.

**dead_reckoning.current_correction** (post-facto mode):

Dead reckoning integrates the animal's motion through the water, but the water moves too. With a
forcingkit service configured, the simulator samples the ocean current ``u`` and ``v`` once per
``sample_interval_s``, at the animal's depth and time, and adds the resulting drift when the track
model places the track. It samples in passes: the first along the through-water track, each later
one along the track the previous pass placed, until the placed track moves less than
``convergence_m`` or ``max_passes`` is reached. The through-water track is kept as
``pseudo_x_water`` / ``pseudo_y_water``. The current for each record is published as
``current_u`` / ``current_v`` (``current_east_m_s`` / ``current_north_m_s`` in a track bundle),
and, when the parent has one (NECOFS), its vertical velocity as ``current_w``
(``current_up_m_s``), shown but not applied to the track.
The correction needs the deployment's start fix in the metadata and the optional client
(``pip install 'biologger-sim[currents]'``, Python 3.11 or newer). A sample with no model value
counts as still water. If the service is unreachable, or every sample is missing, the track is
left uncorrected and the error is logged.

``ocean_store`` reads a local parent-ocean store instead of the service: forcingkit's z-v3
layout, ``u`` and ``v`` on ``time``, ``z`` (meters, positive up), ``lat`` and ``lon``, such as a
regional ocean model's output packaged as a parent ocean. It is sampled the same way as the
service, through the same client code. The run records the store's name (its ``box``
attribute), the last two parts of its path, and the commit and run time of the model that
wrote it. A store may also name its model for display with the root attributes ``model_id`` (a
stable key, recorded as ``donor_used``), ``model_label``, ``model_credit``, ``w_source``
(``model`` or ``continuity``) and ``caveat``; the run records them as ``donor_label``,
``donor_credit``, ``w_source`` and ``donor_caveat``, and the portal shows them in place of the
store's name. ``w``, when the store has it, is sampled with ``u`` and ``v``.
``z_bands`` and ``vertical_spacing_m`` do not apply, since the store keeps its own levels.

.. code-block:: yaml

   dead_reckoning:
     current_correction:
       forcingkit_url: "http://localhost:9598"   # null (default) turns the correction off
       ocean_store: null                         # a local z-v3 store instead of the service
       donor: null                               # ask forcingkit for this model, no fallback
       sample_interval_s: 60.0                   # one forcing sample a minute
       max_passes: 30                            # sampling passes at most
       convergence_m: 50.0                       # stop once the placed track moves less
       window_s: 21600.0                         # request the current in 6 h windows
       z_bands: [[1, 10], [2, 60], [5, 150], [10, 300]]   # store levels near the surface
       vertical_spacing_m: 25.0                  # store level spacing below the last band
       cache_dir: null                           # client chunk cache (null: client default)
       timeout_s: 1800.0                         # wait for a store that is not cached yet

With ``track_model: fix_interpolation``, the placed track depends only on the fixes. The
correction then changes the recorded currents and the intermediate track, but not ``pseudo_x`` /
``pseudo_y``. The correction changes the placed track only for ``dead_reckoning`` and
``fix_pinned``.

:doc:`tracks` describes the method, its limits and what a bundle records.
