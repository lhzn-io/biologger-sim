# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Every deployment config in config/ loads through the config model."""

from pathlib import Path

import pytest

from biologger_sim.config import load_config

CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
CONFIGS = sorted(CONFIG_DIR.glob("*.yaml"))


def test_config_folder_has_configs() -> None:
    assert CONFIGS, f"no configs found in {CONFIG_DIR}"


@pytest.mark.parametrize("path", CONFIGS, ids=lambda p: p.name)
def test_deployment_config_loads(path: Path) -> None:
    config = load_config(path)
    assert config.simulation.entities, f"{path.name} has no entities"
    for entity in config.simulation.entities:
        assert entity.tag_id, f"{path.name}: an entity has no tag_id"


def test_whoi002_keeps_its_package_move() -> None:
    config = load_config(CONFIG_DIR / "Swordfish-WHOI.002_20260626-postfacto.yaml")
    cal = config.simulation.entities[0].calibration
    assert cal.mount_yaw_deg == 180.0
    assert [(m.start_utc.isoformat(), m.mount_yaw_deg) for m in cal.mount_segments] == [
        ("2026-07-03T09:59:00+00:00", 54.0)
    ]
