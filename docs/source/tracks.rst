Tracks and ocean currents
=========================

A track bundle (``python -m biologger_sim export-track``) places the animal in space from three
things: the tag's own motion sensors, the deployment's position fixes, and, optionally, the
ocean current from a parent ocean model. This page explains how the three combine, so that you
can compare two reconstructions of the same deployment and know exactly what differs between
them. Code links on this page and in the :doc:`api` point to GitHub at the commit used to build
these docs.

.. _dead-reckoning:

Dead reckoning
--------------

Lab mode integrates the animal's velocity through the water from its heading and a speed, the
method reviewed for marine animals by :cite:t:`wilson2007` and set out step by step by
:cite:t:`bidder2015`:

.. math::

   n_i = n_{i-1} + s\cos\psi_i\,\Delta t_i, \qquad
   e_i = e_{i-1} + s\sin\psi_i\,\Delta t_i

where :math:`n, e` are meters north and east of the start fix, :math:`\psi` is the heading and
:math:`s` the through-water speed. :math:`\Delta t_i` is the time step. With
``clock_source: fixed_frequency`` (the default, as in the R scripts) it is the nominal
``1 / sampling_rate_hz``. With ``clock_source: sensor_timestamps`` it is the recorded timestamp
difference.

With ``dead_reckoning.pitch_projection: true`` (Lab Mode; off by default), the integration uses
the horizontal part of the speed, :math:`s\cos\theta_i` with :math:`\theta` the pitch, so a
steep climb or dive covers less ground than level swimming at the same speed. The default, as in
the R scripts, treats all of :math:`s` as horizontal. A record without a pitch counts as level.
The bundle's ``speed_m_s`` stays the through-water speed :math:`s`.

Post-facto exports use a constant speed (``dead_reckoning.constant_speed_m_s``, default
1.0 m/s), whatever ``speed_model`` says. Only the streaming processor implements the
``odba_scaled`` speed model; a Lab Mode config that leaves ``speed_model`` unset gets
``constant``. When a config sets ``odba_scaled``, the run warns and the bundle's
``dead_reckoning`` step records the configured model as ``configured_speed_model``. The bundle
records the speed used for each sample as ``speed_m_s``. ``PostFactoProcessor.calibrate_from_batch_data`` in
:src:`processors/lab.py` performs the integration. Speed is the least certain input: none of
these tags carries a speed sensor. ODBA tracks speed in most species tested, but its slope
varies between individuals and with calibration and tag placement
:cite:p:`bidder2012,garde2022`.

**Heading is magnetic.** The heading comes from the tilt-compensated magnetometer
(``atan2(-m_y, m_x)`` after the attachment rotation and the per-sample pitch and roll
rotation; :cite:p:`caruso2000`). biologger-sim applies no declination. Near pitch :math:`\pm 90^\circ` the roll is
numerically undefined, so the heading is undefined too and can jump. The heading is NaN only
where pitch or roll is missing.

**No magnetometer, no dead reckoning.** A tag without a magnetometer gives no heading. Its
deployments can only be placed by fix interpolation (below), and their dead-reckoned and
fix-pinned variants cannot be made.

.. _track-models:

Track models
------------

``dead_reckoning.track_model`` (default ``dead_reckoning``) sets how biologger-sim places the
integrated track relative to the fixes (:func:`~biologger_sim.core.track_models.apply_track_model`):

``dead_reckoning``
   The integrated track, anchored at the start fix. The bundle's ``end_fix_miss`` metric is the
   distance between this track and the end fix at the time of the end fix. The metric measures
   the accumulated error directly.

``fix_pinned``
   The integrated track, rotated and scaled so it starts on the start fix and ends on the end
   fix. In the complex plane (north + i east) one factor
   (:func:`~biologger_sim.core.track_models.fix_pinning_factor`)

   .. math:: k = \frac{z_\text{end fix}}{z_\text{DR}(t_1) - z_\text{DR}(t_0)}

   maps the dead-reckoned fix-to-fix displacement onto the fixes. Every sample becomes
   :math:`k\,(z_\text{DR} - z_\text{DR}(t_0))`. With the current correction,
   :math:`z_\text{DR}` is the through-water track, and the current's drift :math:`z_c` is added
   afterward without rotation. Over the fix window
   :math:`k = (z_\text{end fix} - \Delta z_c) / \Delta z_\text{DR}`, and every sample becomes
   :math:`k\,(z_\text{DR} - z_\text{DR}(t_0)) + (z_c - z_c(t_0))`.

   The angle of :math:`k` is a compass rotation, positive clockwise. It absorbs the tag's
   heading bias and the declination together. The modulus of :math:`k` is a speed scale. The
   heading column is rotated by the same angle, and the unrotated heading is kept internally.
   The bundle's ``placement`` step records ``scale``, ``rotation_deg`` and
   ``heading_correction_deg``. When the dead-reckoned fix-to-fix displacement is under 1 m, the
   rotation is undefined and the track falls back to fix interpolation.

   Pinning is the one-interval case of the verified position correction of
   :cite:t:`gunner2021a`, which applies such a correction between each pair of consecutive
   fixes. Statistical alternatives that fuse dead reckoning with sparse fixes and report
   uncertainty are the Bayesian melding of :cite:t:`liu2015` and the state-space model of
   :cite:t:`wensveen2015`.

``fix_interpolation``
   Linear in time between the fixes (the mean of a Brownian bridge, the movement model
   :cite:t:`liu2015` place between fixes). It ignores heading, so it
   is the only option for a tag without a magnetometer. Depth and orientation still come from
   the tag.

A model that needs an end fix falls back to ``dead_reckoning`` when the deployment has none,
and the bundle reports the model actually used (``track_model_used``).

.. _ocean-current-correction:

Ocean current correction
------------------------

The water moves too, and dead-reckoning error grows fastest for animals that move in a moving
medium :cite:p:`gunner2021b`. When ``dead_reckoning.current_correction.forcingkit_url`` is set, the
velocity over ground includes the current :math:`(u, v)` at the animal's position, time and
depth:

.. math::

   n_i = n_{i-1} + (s\cos\psi_i + v_i)\,\Delta t_i, \qquad
   e_i = e_{i-1} + (s\sin\psi_i + u_i)\,\Delta t_i

How biologger-sim obtains the current
(:func:`~biologger_sim.core.currents.compute_current_drift`, in :src:`core/currents.py`):

1. biologger-sim thins the track to one point per ``sample_interval_s`` (60 s by default),
   always keeping the first and last record. The first pass uses the through-water
   dead-reckoned track. Each later pass uses the track placed by the previous pass (see "Where
   the current is sampled" below).
2. biologger-sim converts each point to latitude and longitude relative to the start fix. It
   converts the point's depth to forcingkit's z (meters, positive up, with surface excursions
   clamped to 0).
3. forcingkit's trajectory interpolation samples ``u`` and ``v`` from the parent ocean model at
   those points. forcingkit, not the simulator, chooses the donor model by coverage (NECOFS on
   the Northeast shelf, HYCOM :cite:p:`chassignet2007hycom` where NECOFS has none). forcingkit reports the donor it used, and
   the bundle's ``current_correction`` step records it as ``donor_used``. forcingkit serves
   NECOFS regridded onto 200 m cells and fixed depth levels: every 1 m to 10 m, 2 m to 60 m,
   5 m to 150 m, 10 m to 300 m and 25 m below (``z_bands``, then ``vertical_spacing_m``). The
   200 m grid suggests more detail than the model has, because its values are interpolated
   from NECOFS's own triangles. The levels are fine near the surface because NECOFS's top
   layers are 1 to 2 m thick and its summer shear is strong there: uniform 10 m levels, used
   until 2026-12-04, differed from NECOFS's own profiles by a median 6.0 cm/s (p95 20 cm/s) in
   the top 25 m, which over WHOI.001's 1.8 days added 1.24 km of drift. With the bands it is
   a median 0.3 cm/s (p95 1.3 cm/s), most of it the regrid's horizontal part.
4. biologger-sim interpolates the samples linearly in time back to every record. It integrates
   them over the same time steps as dead reckoning, so the drift and the animal's swimming
   share one clock.

biologger-sim computes the correction before placement and places it together with the track
(``PostFactoProcessor._add_current_drift``, then ``_place_track``, in :src:`processors/lab.py`):

- For ``dead_reckoning``, the drift is added to the through-water track.
- For ``fix_pinned``, only the through-water track is rotated and scaled, and the drift is added
  as the model gives it. The pinning rotation and scale represent the tag's heading bias and
  speed error, and the water does not share those errors. With or without the current, the
  pinned track ends on the fixes. The current changes the track's shape and the pinning factor.
- For ``fix_interpolation``, the placed track depends only on the fixes, so the correction
  changes only the recorded currents.

**Missing forcing counts as still water.** A sample with no value (on land, below the model's
sea floor, or outside every donor's grid) counts as zero current. The number of missing samples
is logged and recorded in the ``current_correction`` step. The bundle's ``current_missing`` flag
marks each stretch that uses a missing sample. If every sample is missing, the track is left
uncorrected and the step is recorded as failed.

If the service is unreachable or the client is missing, the track is left uncorrected and the
step is recorded as failed with the error. The export still completes.

**Vertical current.** When the parent has a vertical velocity (NECOFS's ``ww``, the upward
velocity in z), it is sampled with :math:`(u, v)` and exported as ``current_up_m_s``. It does
not move the track: the depth comes from the pressure sensor (with ``pitch_fused``, from the
sensor and the animal's pitch), not from the currents. It is there to read beside the
animal's own climb and descent. Along RED001 it is about 0.1 cm/s at the median and 0.5 cm/s at
most, against a horizontal current of about 7 cm/s; over the shelf break the model reaches a
few cm/s. The ``current_correction`` step records ``vertical`` (whether the parent had one).

Configuration (post-facto mode):

.. code-block:: yaml

   dead_reckoning:
     track_model: fix_pinned          # dead_reckoning (default) | fix_pinned | fix_interpolation
     constant_speed_m_s: 1.0
     pitch_projection: false          # true integrates speed x cos(pitch)
     current_correction:
       forcingkit_url: "http://localhost:9598"   # null (default) turns it off
       ocean_store: null                         # a local z-v3 store instead (pipelines page)
       donor: null                               # a forcingkit model by name (necofs, doppio, hycom)
       sample_interval_s: 60.0
       z_bands: [[1, 10], [2, 60], [5, 150], [10, 300]]   # [spacing, down to] m; null: uniform
       vertical_spacing_m: 25.0                  # below the last band
       cache_dir: null                           # client chunk cache (null: client default)
       timeout_s: 1800.0
       max_passes: 30                            # sampling passes at most (1: water track only)
       convergence_m: 50.0                       # stop when the placed track moves less than this

The parent ocean models
-----------------------

Two regional models cover the Northeast shelf break, each on its own grid:

.. list-table::
   :header-rows: 1
   :widths: 22 39 39

   * -
     - NECOFS (GOM7 hindcast)
     - DOPPIO
   * - Model
     - FVCOM, UMass Dartmouth (SMAST) :cite:p:`chen2003fvcom,chen2006fvcom`
     - ROMS :cite:p:`shchepetkin2005roms`, Rutgers University Ocean Modeling Group
       :cite:p:`lopez2020doppio`
   * - Horizontal grid
     - Unstructured triangles; finer along the slope and canyons, coarser offshore
     - Curvilinear cells of about 7 km
   * - Vertical
     - 45 terrain-following (sigma) layers
     - 40 terrain-following (s) layers
   * - Data assimilation
     - No (hindcast)
     - Yes (reanalysis), ending in 2024
   * - Used by the correction
     - Yes, forcingkit's first choice on the Northeast shelf
     - No, because forcingkit does not offer it for trajectories

The forcing stores cut for the RED001 swordfish deployment cover an area about 50 km on a side at
the shelf break, read on the models' native grids for 11 to 14 August 2022. Over that area NECOFS
has about 1200 triangles with a median edge of about 1.5 km. DOPPIO covers the same area with
about 10 by 10 cells. Neither model resolves a canyon a few kilometers wide well. NECOFS has a
few triangles across such a canyon, and DOPPIO has none. Canyon-scale features in NECOFS, such
as a closed eddy at a canyon mouth, may come from steep sigma layers over steep topography. Do
not treat them as established without observations. Neither model is a measurement. Credit
NECOFS/UMASSD (SMAST, UMass Dartmouth) and the Rutgers University Ocean Modeling Group (DOPPIO)
wherever their currents are shown.

.. The label keeps links to this section's former title working (the portal's compare page used it).

.. _known-limit-where-the-current-is-sampled:

Where the current is sampled
----------------------------

At the shelf break the NECOFS current changes over distances of about 1.5 km (its median
triangle edge), so the correction must sample the current where the animal actually was. The
animal's positions are known only after the track is placed, and placing the track needs the
current. The correction therefore samples in passes:

1. Pass 1 samples along the through-water dead-reckoned track and places the track with that
   drift.
2. Each later pass samples along the track placed by the previous pass, then places the track
   again.
3. The passes stop when the placed track moves less than ``convergence_m`` (50 m by default) at
   every record from one pass to the next, or after ``max_passes`` (30) passes. If the track has
   not settled by then, biologger-sim keeps it and logs a warning.

.. figure:: figures/current-passes.png
   :alt: Four panels of the RED001 track and a bar chart. In each panel a gray dashed line is
         where that pass read the current, blue arrows are the current, and a red line is the
         track the pass placed. The bars fall from 17.0 km to 15 m over five passes.

   RED001, pinned, NECOFS current: where each pass reads the current (gray, dashed) and the
   track it places (red), in kilometers from the start fix, with the same moment (3, 6 and 9 h
   after the start fix) joined on both, and the largest move of the placed track per pass
   (``pass_shift_max_m``).

Multi-day tracks need many passes: the move shrinks by a roughly constant factor per pass, so
the 19A0564 whale shark pinned track (about 2.5 days) settled in 22 passes and the WHOI.001
pinned track in 13. A pass whose track has moved samples new forcing stores, and the client
keeps every one it fetches, so the 22 passes cached about 40 GB. Point ``cache_dir`` at a disk
with room for that, and clear it after the export.

The ``current_correction`` step records ``passes``, ``pass_shift_max_m``, ``convergence_m`` and
``converged``. ``pass_shift_max_m`` is the largest move of the placed track in each pass, and the
first move is measured from the through-water track. Setting ``max_passes: 1`` reproduces the
correction used before 2026-11-18, which made a single pass along the through-water track.

For the RED001 swordfish deployment, the single pass sampled NECOFS up to 17.0 km (median
11.6 km) away from the final pinned track. That pass applied 6.7 km of drift toward 262 degrees,
and pinning then turned the track by 57.0 degrees and scaled it by 1.14.

With multiple passes, the pinned track settles after five passes (the placed track moved
17.0 km, 3.7 km, 408 m, 110 m and 15 m). The drift over the deployment is then 0.57 km toward
191 degrees. Pinning turns the track by 93.6 degrees and scales it by 1.31, close to the
91.3 degrees and 1.33 obtained without the current. The current correction therefore changes
RED001's pinned track only a little. Most of the heading correction is the tag's own bias. The
dead-reckoned variant (``dr_cur``) settles after four passes with 6.6 km of drift, because its
positions stay on the through-water path plus the drift.

``scripts/current_sampling_offset.py`` measures the distance between a placed track and the
through-water track. With ``--forcingkit-url``, the script also re-samples the current along the
placed track to check the applied drift:

.. code-block:: bash

   python scripts/current_sampling_offset.py <tracks>/<run>_dr <tracks>/<run>_pin_cur \
       --forcingkit-url http://localhost:9598   # optional: re-sample along the placed track

For a bundle exported with multiple passes, the re-sampled drift should match the applied drift
to within the shift of the last pass.

What a bundle records
---------------------

A bundle holds one row per output sample (``--rate``, 1 Hz by default) in ``samples/``, one
file per UTC day (``track-bundle-v2``; a day too large for 24 MiB is split into numbered parts),
with ``t`` in seconds since each file's own start, listed with its size and SHA-256 under
``data.chunks`` in ``track.json``. Bundles exported before December 2026 hold every sample in one
``track.f32`` (``track-bundle-v1``); :func:`~biologger_sim.io.track_bundle.read_bundle` reads both.
:func:`~biologger_sim.io.track_bundle.write_bundle` writes it. Every bundle has ``t``,
``north_m``, ``east_m``, ``depth_m``, ``heading_deg``, ``pitch_deg``, ``roll_deg``, ``vedba``,
``odba`` and the roll continuity columns. The following columns are added when the run produced
them:

.. list-table::
   :header-rows: 1
   :widths: 25 12 63

   * - Column
     - Unit
     - Meaning
   * - ``current_east_m_s``
     - m/s
     - Eastward current applied at the animal's depth, at sample time (current correction only)
   * - ``current_north_m_s``
     - m/s
     - Northward current applied at the animal's depth, at sample time (current correction only)
   * - ``current_up_m_s``
     - m/s
     - Upward current at the animal's depth, at sample time, from the parent model's vertical
       velocity. Shown, not applied to the track or the depth. Present only when the parent has
       one (NECOFS; not HYCOM); NaN where a sample has none
   * - ``current_missing``
     - flag
     - 1 if a missing forcing sample (still water) was used since the previous output sample
   * - ``speed_m_s``
     - m/s
     - Through-water speed used by dead reckoning, before placement. A fix-pinned track scales
       it by the placement step's ``scale``. Present whenever the run has a heading
   * - ``depth_rate_m_s``
     - m/s
     - Rate of depth change, positive descending, at sample time: the output CSV's
       ``vertical_velocity`` (meters per record, as the R script writes it) times the record
       rate. Present when the run estimated depth (``acausal_interpolate`` or ``pitch_fused``).
       Interpolated depth and its rate use readings from one continuous stretch of the record
       only (see :ref:`split_at_gaps <interpolated-depth-gaps>`)
   * - ``speed_from_depth_m_s``
     - m/s
     - Swim speed along the body axis that the ``pitch_fused`` depth filter estimated from depth
       change and pitch, at sample time; it relaxes toward its prior while the animal swims
       level. ``pitch_fused`` only; dead reckoning does not use it
   * - ``depth_sigma_m``
     - m
     - Standard deviation of the ``pitch_fused`` depth, at sample time. ``pitch_fused`` only
   * - ``temperature_c``
     - degC
     - Water temperature from the tag's external sensor (``temperature_c`` in a standard export,
       ``External Temperature`` in a Wildlife Computers one), at sample time. Tags log it at 1 Hz
       or slower, so values between logged ones are linearly interpolated, as depth is; no
       smoothing. Present when the export has the column and at least one logged value
   * - ``light_level``
     - tag units
     - Light level at the animal, as the number the tag logged: the reading nearest the sample time,
       NaN where none lies within 2 s. Present when the export has a light column and at least one
       logged value. See :ref:`light-level` for the units and the resampling
   * - ``accel_static_x``, ``_y``, ``_z``
     - run's ``vedba`` unit
     - Static (low-passed) acceleration, which points along gravity
   * - ``accel_dynamic_x``, ``_y``, ``_z``
     - run's ``vedba`` unit
     - Dynamic acceleration (total minus static), at sample time

The acceleration columns, like ``vedba`` and ``odba``, are in the run's unit: m/s\ :sup:`2` for
lab mode, g for streaming mode (``track.json`` lists each column's unit). The columns use the
body (tag) axes after the attachment rotation, in a forward-right-down frame: x toward the head,
y to the right, z down. Pitch and roll come from the static part as
``pitch_deg = -atan2(x, hypot(y, z))`` (nose up positive) and ``roll_deg = atan2(y, z)``
(right side down positive).

``track.json`` describes how the track was made, so that two bundles can be compared step by
step:

``pipeline``
   The ordered steps, each ``{step, method, version, status, params}``: ``dead_reckoning``
   (method ``constant``, with ``constant_speed_m_s``, ``pitch_projection`` and
   ``true_integration``),
   ``current_correction`` (``forcingkit``, with ``donor_used``, ``samples``, ``missing``,
   ``vertical`` (whether the parent gave a vertical current), ``w_source`` (``model`` or
   ``continuity``, when known), for a local store its ``donor_label``, ``donor_credit`` and
   ``donor_caveat``, ``drift_end_m`` as north and east meters, ``passes``, ``pass_shift_max_m``, ``convergence_m`` and ``converged``, and the forcing store's attributes, or status
   ``failed`` with an ``error`` when the correction could not be applied) and ``placement``
   (the model used, with ``scale``, ``rotation_deg`` and ``heading_correction_deg`` for
   ``fix_pinned``).

``metrics``
   ``end_fix_miss_before_placement`` and ``end_fix_miss``, in meters. "Before placement" refers
   to the dead-reckoned track, including the current when the correction was applied. For a
   fix-pinned track, ``end_fix_miss`` is zero by construction.

``reproducibility``
   A SHA-256 fingerprint over the recipe: the sim commit, any uncommitted diff, the
   environment, the resolved config, the tag data file, the deployment's metadata row and the
   forcing store. ``config.yaml`` and ``environment.txt`` sit beside ``track.json``. When the
   simulator's working tree had uncommitted changes, ``code.patch`` sits there too.

``score.json``
   Written beside ``track.json`` by ``score-track`` (see :ref:`scoring-a-track`); not part of
   the export.

``current_field``
   Present when the bundle carries the ocean model's own current around the track (below), as
   ``{file, schema}``.

.. _light-level:

Light level
~~~~~~~~~~~

The source column is ``light`` or ``lightlevel`` in a standard export and
``Light Level`` in a Wildlife Computers one.

*Units.* ``light_level`` is the number the tag logged, with no conversion. It is not lux or
W/cm\ :sup:`2`. Wildlife Computers tags log light on a logarithmic scale: published conversions for
the Mk9 (`trawllight <https://github.com/sean-rohan-NOAA/trawllight>`_) and SPLASH
(`PANGAEA parameter 78002 <https://epic.awi.de/28693/1/Bor2008z.pdf>`_) tags both make 20 units a
tenfold change in light, but their offsets differ by 10 units. The scale of Lotek tags has not
been confirmed. Levels from different tag models therefore cannot be compared.

*Resampling.* The tags in use log light every 0.5 to 1.04 s, while a bundle holds one sample per
second by default. The export:

1. Reads light from every record, including records without acceleration. Some standard exports
   repeat each reading on every accelerometer record, so an unchanged value is kept once per 0.5 s.
2. Gives each output sample the reading nearest in time, before or after it; the earlier one wins a
   tie.
3. Writes NaN where the nearest reading is more than 2 s away.

Light is not interpolated, unlike depth and temperature. A flash or a camera light changes the
reading at once, and interpolation would add levels that the tag never logged. A flash that falls
between two readings, or in a reading that is not nearest to any output sample, is missing from the
bundle.

The current field around the track
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The current columns hold the model current at the animal only, sampled from forcingkit's z-v3
store, which regrids the model to a 0.002 deg lat/lon grid and fixed depths. To draw streamlines
that cross the track, a viewer needs the field beside the track too, on the model's own cells.
:mod:`biologger_sim.io.current_field` adds it to a written bundle as ``current_field/`` (schema
``current-field-v1``), from forcingkit's volume store: NECOFS FVCOM element velocities on the
model's triangles and sigma layers, as the model wrote them.

.. code-block:: bash

   python -m biologger_sim.io.current_field <bundle_dir> ... --forcingkit-url <url> [--radius-m 3000]

It needs ``forcingkit-client`` 0.3 or later (the ``currents`` extra). For each model hour the
track spans, it keeps two things:

- The elements whose centroid lies within the radius (3 km by default) of a track position in
  the half hour either side of that hour, together with the elements that share a node with
  them. Offshore cells can be several kilometers across, so this ring lets a line cross a cell
  or two beyond the nearest ones.
- The sigma layers that bracket the animal's depth range in that half hour, so that a viewer can
  interpolate linearly in depth to the animal.

It makes one volume request per UTC day. Only NECOFS has a volume store, so a bundle whose
correction used DOPPIO or HYCOM, or failed, is left unchanged.

``current_field/`` holds three kinds of file. All are little-endian, and every block starts on a
multiple of 4 bytes:

``field.json``
   The model and its credit, the layer count K, and one record per hour: ``t`` (Unix seconds),
   the day ``file``, the byte ``offset``, the counts of ``elements`` and ``nodes``, and the first
   and last layer kept (``k0``, ``k1``; zero-based, surface first). It also lists each file's
   size and SHA-256.
``mesh.bin``
   Node east, node north (m from the bundle origin) and water depth ``h`` (m, positive down),
   then sigma at the layer centers (node-major, N x K). All of these are Float32. Then the
   triangles, as Uint32 node indices.
``YYYYMMDD.bin``
   One block per hour, holding:

   - the hour's element indices (Uint32);
   - the unique nodes of those elements in ascending order (Uint32);
   - ``u`` and ``v`` (Int16 mm/s, element-major, layers ``k0`` to ``k1``);
   - ``zeta`` at those nodes (Int16 mm, positive up);
   - padding to 4 bytes.

   -32768 marks a missing value.

The elevation of a layer center at a node is ``siglay * (h + zeta) + zeta``, in m, positive
up. An animal at depth d sits at elevation -d.

The field and the current columns come from the same model hours. They differ only in how each
reaches the animal's position and depth. To measure the difference, the field was sampled at the
animal and compared with the applied current. The sampling averages element values to nodes,
interpolates barycentrically in the triangle, linearly in depth between layer centers, and
linearly between hours. Vector differences (cm/s):

.. list-table::
   :header-rows: 1
   :widths: 30 14 14 14 14

   * - Track (``fix_pinned``, NECOFS)
     - 0 to 25 m, median
     - 0 to 25 m, 95th pct.
     - Below 300 m, median
     - Below 300 m, 95th pct.
   * - RED001 (1,058 samples)
     - 3.4
     - 11.9
     - 0.4
     - 2.6
   * - WHOI.001_20250827 (5,160 samples)
     - 2.4
     - 11.8
     - 0.3
     - 0.9

Below 100 m the two agree to within about 1 cm/s at the median. In the top 100 m they differ by
2 to 5 cm/s at the median, and at the 95th percentile by up to 18 cm/s (RED001, 25 to 100 m),
against median applied currents of 7 and 28 cm/s. Two causes were ruled out:

- Shifting the field by 30 or 60 minutes makes the agreement worse.
- Limiting the comparison to stretches where the depth changed less than 5 m in two minutes
  leaves it unchanged.

The near-surface difference is not yet explained.

Comparing reconstructions
-------------------------

Each deployment is exported in several variants, and each run ID ends in the variant name.
:doc:`variants` lists the methods in each. The four base variants differ only in ``track_model``
and in whether ``current_correction`` is set:

.. list-table::
   :header-rows: 1

   * - Variant
     - ``track_model``
     - Current
     - What it shows
   * - ``dr``
     - ``dead_reckoning``
     - off
     - The tag alone. The miss at the end fix is the accumulated error
   * - ``dr_cur_<model>``
     - ``dead_reckoning``
     - on
     - Whether the current explains part of that miss
   * - ``pin``
     - ``fix_pinned``
     - off
     - The tag's path shape, forced onto both fixes
   * - ``pin_cur_<model>``
     - ``fix_pinned``
     - on
     - The same, with the current's drift added (not rotated or scaled by the pinning)

Two more change how pitch is used on the ``pin`` track: ``pin_pitch_depth`` sets
``depth_estimation.algorithm: pitch_fused``, and ``pin_pitch_3d`` also sets
``dead_reckoning.pitch_projection: true``.

A current-corrected variant is named by its ocean model: ``pin_cur_necofs``, ``pin_cur_hycom``,
``pin_cur_doppio``, and the same for ``dr_cur``; a track from a local ``ocean_store`` is named
for that store's model. The run name is the export config's file name, so
the suffix goes there, and ``current_correction.donor`` names the forcingkit model, so a variant
never silently falls back to another (the run fails instead). Distinct names keep each variant's
track links apart, since a link names the run. Runs exported before 2026-11-24 are named
``dr_cur`` and ``pin_cur``, with the model forcingkit picked for the box (NECOFS on the
Northeast Shelf, HYCOM off it); the portal opens their successors for links to the old names.

The biologger portal's compare page (``/deployments/<id>/compare``) draws a deployment's
variants together. The page also shows each variant's depth against the seafloor and the
separation between the variants over time.

.. _scoring-a-track:

Scoring a track
---------------

``python -m biologger_sim score-track <bundle> [<bundle> ...]`` scores track bundles against what
is known independently of them, writes ``score.json`` (schema ``track-score-v1``) into each
bundle and prints a table. Every change to the track estimate is scored on the same deployments
before it is kept. The metrics are provenance metrics (``by: score-track``):

.. list-table::
   :header-rows: 1

   * - Metric
     - Meaning
   * - ``end_fix_miss``, ``end_fix_miss_pct_path``
     - Distance (m) from the track at the end fix's time to the end fix, and as a percent of
       the track's horizontal path length (``path_length``). Zero by construction for a track
       pinned to the end fix; the bundle's ``end_fix_miss_before_placement`` is then the
       open-loop miss, dead reckoning from the start fix alone
   * - ``interior_fix_miss_median``, ``interior_fix_count``
     - The misses at fixes no track model uses yet (``--fixes``, for example Argos positions),
       which test a track the way held-out fixes do :cite:p:`wensveen2015,liu2015`.
       ``score.json`` lists each fix's miss, in units of its 1-sigma error where the CSV gives
       one
   * - ``prism_outside_share``, ``required_speed``
     - The share of samples outside the space-time prism at the speed bound (farther from the
       start fix than the bound allows since it, or from the end fix than the bound allows
       before it), and the smallest bound the whole track keeps to, over samples at least 60 s
       from a fix. For a track that misses the end fix, ``required_speed`` is the miss over the
       last minute
   * - ``speed_p50``, ``speed_p95``, ``speed_max``, ``speed_over_bound_share``
     - Net horizontal displacement over 60 s windows divided by the window: median, 95th
       percentile, maximum, and the share of windows faster than the bound. A window that
       spans a gap is left out. Turns within a window make it slower than the through-water
       speed
   * - ``below_seafloor_share``, ``below_seafloor_max``, ``dem_covered_share``
     - With ``--dem`` (a directory with ``meta.json`` and ``elevation.bin`` as topobathykit
       serves them): the share of DEM-covered samples more than 10 m below the seafloor, the
       deepest (m), and the share of samples the DEM covers. Elevation is bilinear between
       cell centers, as in the portal's compare page

The speed bound is the bundle's ``v_max_m_s`` (else the species default; ``--v-max`` overrides
it). A fix up to 10 minutes outside the track's time span (a record that starts after the
release fix) is compared with the first or last sample; ``score.json`` records the gap, and a
fix farther outside has no miss. The ``--fixes`` CSV has columns ``time_utc, lat, lon, source``
and optionally ``error_m``.
