Options inventory
=================

``src/biologger_sim/core/options.py`` registers every config field that changes what a run
does. ``scripts/options_table.py`` renders that registry as the table below, and a unit test
fails when the two differ.

**strict_r_parity** shows the R value that ``strict_r_parity: true`` forces; each change emits
one warning. "not forced" options keep their configured value, and the note says what the R
script does instead.

**Read by** names the processors whose output the option changes: ``lab`` is
``PostFactoProcessor`` (Lab Mode, and Simulation Mode with ``strict_r_parity``), ``streaming``
is ``StreamingProcessor``. A "not read" option is declared in the config models, and no code
reads it.

.. include:: options_table.rst

Adding an option
----------------

1. Add the field (an enum value or a switch); ``core/types.py`` holds the config models.
2. Register it in ``OPTIONS``, with the R value ``strict_r_parity`` forces, or with an
   ``r_note`` that says why parity leaves it alone.
3. Run ``python scripts/options_table.py`` and commit the regenerated table.
