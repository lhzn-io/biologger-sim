# Copyright (c) 2025-2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""The speed model a config gets in each mode (post-facto dead reckoning implements constant)."""

import warnings
from typing import Any

import pytest

from biologger_sim.core.types import PipelineConfig, SpeedModel


def _config(mode: str, **dead_reckoning: Any) -> PipelineConfig:
    entity = {"sim_id": "tag", "input_file": "tag.csv", "dead_reckoning": dead_reckoning}
    config: PipelineConfig = PipelineConfig.model_validate(
        {"mode": mode, "simulation": {"entities": [entity]}}
    )
    return config


def _speed_model(config: PipelineConfig) -> SpeedModel:
    return config.simulation.entities[0].dead_reckoning.speed_model


def test_lab_mode_defaults_to_constant() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        config = _config("LAB")
    assert _speed_model(config) is SpeedModel.CONSTANT
    dumped = config.model_dump(mode="json")
    assert dumped["simulation"]["entities"][0]["dead_reckoning"]["speed_model"] == "constant"


def test_simulation_mode_defaults_to_odba_scaled() -> None:
    assert _speed_model(_config("SIMULATION")) is SpeedModel.ODBA_SCALED


def test_lab_mode_warns_when_odba_scaled_is_asked_for() -> None:
    with pytest.warns(UserWarning, match="streaming processor only"):
        config = _config("LAB", speed_model="odba_scaled")
    assert _speed_model(config) is SpeedModel.ODBA_SCALED  # kept as configured, recorded by the run


def test_explicit_constant_is_quiet_in_both_modes() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for mode in ("LAB", "SIMULATION"):
            assert _speed_model(_config(mode, speed_model="constant")) is SpeedModel.CONSTANT


def test_strict_r_parity_restores_r_dead_reckoning() -> None:
    entity = {
        "sim_id": "tag",
        "input_file": "tag.csv",
        "strict_r_parity": True,
        "dead_reckoning": {"constant_speed_m_s": 0.7, "pitch_projection": True},
    }
    with pytest.warns(UserWarning) as record:
        config = PipelineConfig.model_validate(
            {"mode": "LAB", "simulation": {"entities": [entity]}}
        )
    dr = config.simulation.entities[0].dead_reckoning
    assert dr.constant_speed_m_s == 1.0
    assert dr.pitch_projection is False
    messages = " ".join(str(w.message) for w in record)
    assert "constant_speed_m_s" in messages and "pitch_projection" in messages
