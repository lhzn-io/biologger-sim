.. The portal links to the variant-* labels on this page. Keep them when a section is renamed.

Track variants
==============

A deployment is exported several times from the same tag data, each time with different methods
switched on. The end of a run ID names the variant: ``20261130-062839_pin`` is the ``pin``
variant. This page lists the methods each variant includes. Only the release and end fixes are
measured positions; every position between them is reconstructed.

.. list-table::
   :header-rows: 1
   :widths: 22 20 20 20 18

   * - Variant
     - Placement
     - Depth between readings
     - Horizontal speed
     - Ocean current
   * - :ref:`dr <variant-dr>`
     - Release fix only
     - Interpolated
     - Constant
     - None
   * - :ref:`dr_cur_\<model\> <variant-dr-cur>`
     - Release fix only
     - Interpolated
     - Constant
     - Added
   * - :ref:`pin <variant-pin>`
     - Pinned to both fixes
     - Interpolated
     - Constant
     - None
   * - :ref:`pin_cur_\<model\> <variant-pin-cur>`
     - Pinned to both fixes
     - Interpolated
     - Constant
     - Added
   * - :ref:`pin_pitch_depth <variant-pin-pitch-depth>`
     - Pinned to both fixes
     - From pitch
     - Constant
     - None
   * - :ref:`pin_pitch_3d <variant-pin-pitch-3d>`
     - Pinned to both fixes
     - From pitch
     - Reduced by pitch
     - None
   * - :ref:`dr_odba, pin_odba <variant-odba>`
     - As ``dr`` or ``pin``
     - Interpolated
     - Scaled by ODBA
     - None
   * - :ref:`*-postfacto <variant-postfacto>`
     - Line between the fixes
     - Interpolated
     - Not used
     - None

A run's own record takes precedence over its name: ``track.json`` lists each step with its
method, version and parameters (:doc:`tracks`, "What a bundle records"), and the portal's track
page prints them under "How this track was made".

.. _variant-shared-methods:

Methods every variant shares
----------------------------

- **Orientation.** Pitch and roll from the accelerometer's gravity component, after rotating the
  tag's axes onto the animal's.
- **Heading.** From the magnetometer, tilt-compensated with pitch and roll. A tag without a
  magnetometer has no heading, so only the line between its fixes can be drawn.
- **Speed.** An assumed constant 1.0 m/s through the water, because the tags carry no speed
  sensor. The ODBA variants are the exception.
- **Interpolated depth.** Linear between the pressure sensor's readings, then a 5 s moving
  average, as in the original R scripts. Each continuous stretch of the record is interpolated and
  averaged alone, so depth is not blended across a gap in the recording
  (:ref:`split_at_gaps <interpolated-depth-gaps>`). Runs made before that option existed blend the
  depths on either side of a gap. The two pitch variants replace this step and step through a gap
  by its recorded duration.

:doc:`tracks` gives the equations and references.

.. _variant-dr:

dr
--

Dead reckoning alone. Each step moves the animal along its heading at the assumed speed,
starting from the release fix. Nothing pulls the track toward the end fix, so its distance from
that fix is the accumulated error.

- Use: measuring how far heading and speed errors carry the track.
- Config: ``track_model: dead_reckoning``.

.. _variant-dr-cur:

dr_cur_<model>
--------------

``dr`` plus an ocean model's current. The current at the animal's position, depth and time is
added to its motion through the water. The name ends in the model: ``dr_cur_necofs``,
``dr_cur_doppio``, ``dr_cur_hycom``.

- Use: testing whether the current explains part of the miss that ``dr`` shows.
- Config: ``track_model: dead_reckoning`` with ``current_correction``.
- Method: :ref:`ocean-current-correction`.

.. _variant-pin:

pin
---

The ``dr`` track, turned and scaled as a whole so that it ends on the end fix. One rotation and
one scale apply to every sample, so the path keeps its dead-reckoned shape. The scale corrects
the assumed speed on average, and the rotation corrects the heading on average.

- Use: the reference track for a deployment with both fixes.
- Limit: an error that starts partway through the record stays in the path.
- Config: ``track_model: fix_pinned``.
- Method: :ref:`track-models`.

.. _variant-pin-cur:

pin_cur_<model>
---------------

``pin`` plus an ocean model's current. The current's drift is added without being turned or
scaled; the pinning acts only on the motion through the water. The name ends in the model, as
for ``dr_cur_<model>``.

- Use: the path's shape when the water moves too.
- Limit: the current is a model's estimate, at the model's resolution.
- Config: ``track_model: fix_pinned`` with ``current_correction``.
- Method: :ref:`ocean-current-correction`.

.. _variant-pin-pitch-depth:

pin_pitch_depth
---------------

``pin`` with depth estimated from the animal's pitch as well as the pressure sensor. The sensor
reads about once a second, in steps of 1 m on the 2026 swordfish tags, so interpolated depth
starts to change seconds after the animal has nosed down. Here a Kalman filter predicts
depth from swim speed times the sine of pitch at the full sensor rate, corrects the
prediction at each reading, then smooths backward over the record.

- Differs from ``pin`` in depth only. The horizontal track is the same.
- Adds columns: ``speed_from_depth_m_s``, the swim speed the filter recovers from the dives, and
  ``depth_sigma_m``, the depth's standard error.
- Use: the timing and shape of dives, and pitch compared with depth change.
- Limit: during level swimming, the readings say little about speed, so
  ``speed_from_depth_m_s`` is reliable only on steep descents and ascents.
- Config: ``track_model: fix_pinned``, ``depth_estimation.algorithm: pitch_fused``.
- Method: :ref:`Pitch-fused depth <pitch-fused-depth>`.

.. _variant-pin-pitch-3d:

pin_pitch_3d
------------

``pin_pitch_depth`` with pitch applied to the horizontal motion too. ``pin`` moves the animal
horizontally at its full speed even in a steep dive. Here the horizontal speed is the assumed
speed times the cosine of pitch, so a steep dive covers less ground than level swimming.

- Differs from ``pin`` in depth and in the shape of the horizontal track. Pinning still sets the
  overall scale, so the change shows where dives are steep.
- Use: the horizontal extent of steep dives.
- Limit: the horizontal step uses the assumed constant speed, not the speed the depth filter
  recovers.
- Config: as ``pin_pitch_depth``, with ``dead_reckoning.pitch_projection: true``.
- Method: :ref:`Pitch-fused depth <pitch-fused-depth>` and :ref:`dead-reckoning`.

.. _variant-odba:

dr_odba and pin_odba
--------------------

``dr`` and ``pin`` with speed set to overall dynamic body acceleration (ODBA) times a factor of
2.0 m/s per g. The factor is a default, not fitted to these animals. These runs are kept for
comparison and post-facto exports no longer use ODBA speed (:ref:`dead-reckoning`).

.. _variant-postfacto:

Earlier exports (-postfacto)
----------------------------

The first exports, from 2026-11-13, are named for the tag and end in ``-postfacto``. They carry no
record of their steps. The three still in use (WHOI.003, WHOI.008 and WHOI.009, tagged
2022-08-10) are a straight line in time between the two fixes (``fix_interpolation``), with the
tag's depth and orientation drawn along it. The line says nothing about the path between the fixes.
