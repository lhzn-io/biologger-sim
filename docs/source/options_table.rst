.. Generated file. Edit src/biologger_sim/core/options.py, then run scripts/options_table.py.

.. list-table::
   :header-rows: 1
   :widths: 18 14 12 14 8 7 27

   * - Option
     - Values
     - Default
     - strict_r_parity
     - Read by
     - Status
     - What it does
   * - ``clock_source``
     - fixed_frequency, sensor_timestamps
     - fixed_frequency
     - fixed_frequency
     - lab
     - in use
     - Integration time step: 1/sampling_rate_hz, or the record timestamp differences.
   * - ``calibration.attachment_angle_mode``
     - batch_compute, fixed
     - batch_compute
     - batch_compute
     - none
     - not read
     - Declared only. Lab Mode computes the attachment angles from the records; Simulation Mode uses locked_attachment_*_deg when they are set.
   * - ``calibration.magnetometer_mode``
     - batch_compute, fixed
     - batch_compute
     - batch_compute
     - none
     - not read
     - Declared only. Lab Mode fits the magnetometer offsets from the records; Simulation Mode uses locked_mag_offset_* when they are set.
   * - ``depth_estimation.algorithm``
     - acausal_interpolate, causal_sample_hold, off
     - causal_sample_hold
     - acausal_interpolate
     - lab
     - in use
     - Lab Mode depth. acausal_interpolate interpolates the readings and takes a 5 s mean (R); causal_sample_hold and off both keep the raw readings. Simulation Mode ignores it.
   * - ``calibration.sensor_signs``
     - r_script, negated
     - r_script
     - r_script
     - lab, streaming
     - in use
     - Sign convention of the recorded accelerometer and magnetometer; negated flips both channel signs.
   * - ``dead_reckoning.constant_speed_m_s``
     - number
     - 1.0
     - 1.0
     - lab, streaming
     - in use
     - Dead-reckoning through-water speed (m/s).
   * - ``dead_reckoning.pitch_projection``
     - true, false
     - false
     - false
     - lab
     - in use
     - Integrate speed x cos(pitch), the horizontal speed, rather than the full speed.
   * - ``dead_reckoning.speed_model``
     - constant, odba_scaled
     - odba_scaled (LAB mode: constant)
     - not forced (Lab Mode runs constant)
     - streaming
     - in use
     - Streaming speed: constant, or ODBA x odba_speed_factor. Lab Mode runs at constant_speed_m_s whatever is set.
   * - ``dead_reckoning.track_model``
     - dead_reckoning, fix_pinned, fix_interpolation
     - dead_reckoning
     - not forced (R: dead_reckoning)
     - lab
     - in use
     - Track placement: as integrated, pinned to the start and end fixes, or linearly interpolated.
   * - ``dead_reckoning.current_correction.enabled``
     - true, false
     - false
     - not forced (R: off)
     - lab
     - in use
     - Ocean-current drift added to the track; on when forcingkit_url or ocean_store is set.
   * - ``calibration.accel_depth_bias``
     - true, false
     - false
     - not forced (R: false)
     - lab, streaming
     - in use
     - Fit and remove a depth-dependent accelerometer offset.
