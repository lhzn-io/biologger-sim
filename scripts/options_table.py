# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Regenerates docs/source/options_table.rst, the options inventory.

Run it after any registry change (core/options.py). tests/unit/test_options_registry.py
fails while the checked-in table and the registry differ.
"""

from pathlib import Path

from biologger_sim.core.options import inventory_rst

TABLE = Path(__file__).resolve().parents[1] / "docs" / "source" / "options_table.rst"

if __name__ == "__main__":
    TABLE.write_text(inventory_rst())
    print(f"wrote {TABLE}")
