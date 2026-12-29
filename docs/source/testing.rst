Testing and regression protocol
===============================

Biologger Sim publishes tracks that other people read, cite and compare. A change to the code
must not move a published track without anyone noticing, so every pull request passes the
same layered checks, and the layers it adds depend on what the change touches. This page lists
the layers, which pull requests need which, and how to run the ones CI cannot.

Test layers
-----------

.. list-table::
   :header-rows: 1
   :widths: 22 48 15

   * - Layer
     - What it proves
     - Where it runs
   * - Unit tests (``tests/unit``)
     - Each function's contract, on synthetic data with a known answer: a dive integrated
       from a set speed and pitch, a depth column quantized and held or interpolated as the
       tags write it, a bundle written and read back.
     - CI
   * - R parity (``tests/integration/test_lab_baseline.py``,
       ``tests/data/golden_r_depth.npz``)
     - Lab Mode under ``strict_r_parity`` matches the R script's output on the RED001 stable
       period, and the R depth recipe is unchanged bit for bit.
     - CI
   * - Golden exports (``tests/integration/test_export_regression.py``)
     - ``export-track``, run through the command line as a published track is, still gives
       the same columns and pipeline steps for seven variants of the RED001 stable period:
       dead reckoning, fix-pinned, pitch projection, the pitch-fused depth filter, both,
       both under ``strict_r_parity``, and fix-pinned with a recording gap. It also
       checks that an export which writes no bundle exits nonzero.
     - CI
   * - Options registry (``tests/unit/test_options_registry.py``)
     - Every configurable behavior has a registry entry with an R value, and
       ``options_table.rst`` matches the registry.
     - CI
   * - Docs build
     - The documentation builds with warnings as errors.
     - CI
   * - Reproduction of published tracks
     - Each published track, re-exported from its own ``config.yaml`` at the pull request's
       head, gives the published columns (see :ref:`reproduce-published`).
     - Before merge, by hand: needs the deployments' raw data, which is not in the repository
   * - Variant trials
     - A new or changed method, run on every deployment, gives plausible numbers: end-fix
       miss, speed against the species range, held-out depth readings against
       interpolation, seafloor share.
     - Before merge, by hand: same reason

CI runs the first five on every pull request to ``main`` and every push to ``main``
(``.github/workflows/ci.yml``). ``main`` is protected: a pull request is required and the
``Test & Lint`` check must pass.

What each pull request needs
----------------------------

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Change
     - Required before merge
   * - Docs only
     - Docs build.
   * - Refactor (no output change intended)
     - All CI layers, with the goldens untouched. A golden that moves means the refactor
       changed output.
   * - Bug fix
     - All CI layers, plus a test that fails without the fix. If the bug reached exported
       columns, also a golden variant or unit test that covers that input form, and a
       reproduction of the affected published tracks.
   * - New opt-in option or method
     - All CI layers; a registry entry whose R value keeps ``strict_r_parity`` output as it
       was; unit tests on synthetic data with a known answer; a golden variant that turns it
       on; a variant trial on every deployment, recorded in the pull request.
   * - Change to default output
     - All CI layers; the goldens regenerated in the same pull request, with the reason and
       the size of the change in the commit message; a reproduction of every published track,
       with each difference explained; a variant trial.

A change that adds a column to every export (as the depth step added ``depth_rate_m_s``) is
a change to default output only in that column: the golden test allows new columns and fails
on any changed one.

Golden exports
--------------

The goldens are the bundles under ``tests/data/golden_exports/<variant>/``. The test exports
each variant into a temporary directory and compares it with
:func:`biologger_sim.io.bundle_diff.diff_bundles`. It fails on:

- a changed sample count;
- a column missing from the new export;
- NaN in different rows;
- a column whose largest absolute difference exceeds its tolerance (0.02 m for positions,
  2 mm for depth, 0.01 degrees for angles, 1e-3 for the rest);
- a pipeline step whose method, version, status or parameters changed (floats to 0.1%).

The tolerances absorb float32 noise between platforms and library versions, measured at up to
7.8 mm in position on a full deployment; a change of method moves these columns by meters or
degrees. Changing one filter constant (the pitch-fused filter's initial speed uncertainty from
0.5 to 0.4 m/s) moved depth by 5 mm and speed by 0.03 m/s, and the test failed on both.

To regenerate the goldens after an intended change:

.. code-block:: bash

   BIOLOGGER_UPDATE_GOLDEN=1 pytest tests/integration/test_export_regression.py
   pytest tests/integration/test_export_regression.py
   git add -f tests/data/golden_exports

``tests/data`` is matched by the ``data/`` ignore rule, so new golden files need ``git add -f``.
To add a variant, add a line to ``VARIANTS`` in the test module and regenerate. A variant
also listed in ``GAPS`` is exported from a copy of the input without those records, which leaves
a gap in the recording.

.. _reproduce-published:

Reproducing a published track
-----------------------------

A published track's directory holds the bundle (``track.json`` and its ``samples``), the
``config.yaml`` it was exported with, and ``environment.txt``. To check a pull request
against it:

.. code-block:: bash

   # From the directory the track was exported from: config input paths are relative to it.
   python -m biologger_sim export-track --config <track>/config.yaml --out repro/<track>
   python -m biologger_sim diff-bundles <track> repro/<track> \
       --atol east_m=0.02 --atol north_m=0.02 --default-atol 1e-3

``diff-bundles`` prints the columns, pipeline steps and recipe entries that differ, and exits
1 when a column differs beyond its tolerance (default: any difference), a column is missing,
or the sample count changed; 2 when a bundle cannot be read. ``export-track`` exits 2 when an
entity fails to load and no bundle is written for it.

Expected differences, which the pull request names and explains:

- a new column, and a new pipeline step that records it;
- float32 noise of a few millimeters between platforms or after a dependency update;
- a changed ``config_sha256`` when the configuration model gains a field with a default.

Any other difference in a published track's columns is a regression until shown otherwise.

Running the tests
-----------------

.. code-block:: bash

   pip install -e ".[dev]"
   pytest tests/unit tests/integration          # what CI runs
   pre-commit run --all-files                   # ruff, mypy and the other hooks
   pip install -e ".[docs]"
   python -m sphinx -E -W -b html docs/source _build/html
