# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Checks the options registry: config model coverage, strict_r_parity, the docs table."""

import warnings
from enum import Enum
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from biologger_sim.core import options
from biologger_sim.core.options import NOT_OPTIONS, OPTIONS, value_of
from biologger_sim.core.types import EntityConfig

TABLE = Path(__file__).resolve().parents[2] / "docs" / "source" / "options_table.rst"


def _switch_fields(model: type[BaseModel], prefix: str = "") -> set[str]:
    """Dotted paths of a model's enum and bool fields, nested models included."""
    found = set()
    for name, info in model.model_fields.items():
        kind = info.annotation
        path = f"{prefix}{name}"
        if isinstance(kind, type) and issubclass(kind, BaseModel):
            found |= _switch_fields(kind, f"{path}.")
        elif kind is bool or (isinstance(kind, type) and issubclass(kind, Enum)):
            found.add(path)
    return found


def _entity(**fields: Any) -> EntityConfig:
    return EntityConfig.model_validate({"sim_id": "tag", "input_file": "tag.csv", **fields})


def _non_r_value(opt: options.Option) -> Any:
    """A valid non-R value."""
    kind = options.field_type(opt.path)
    if kind is bool:
        return not opt.r_value
    if isinstance(kind, type) and issubclass(kind, Enum):
        return next(m.value for m in kind if m.value != opt.r_value)
    return opt.r_value + 0.5


def _nested(path: str, value: Any) -> dict[str, Any]:
    *parents, name = path.split(".")
    out: dict[str, Any] = {name: value}
    for p in reversed(parents):
        out = {p: out}
    return out


def test_every_switch_is_in_the_registry() -> None:
    registered = {o.path for o in OPTIONS}
    missing = _switch_fields(EntityConfig) - registered - set(NOT_OPTIONS)
    assert not missing, f"add these to core/options.py OPTIONS or NOT_OPTIONS: {missing}"


def test_paths_are_unique_and_resolve() -> None:
    paths = [o.path for o in OPTIONS]
    assert len(paths) == len(set(paths))
    entity = _entity()
    for path in paths:
        value_of(entity, path)  # raises if the path does not resolve


@pytest.mark.parametrize("opt", [o for o in OPTIONS if o.forced], ids=lambda o: o.path)
def test_r_value_is_allowed(opt: options.Option) -> None:
    values = options.allowed_values(opt.path)
    if values != ("number",):
        assert options._text(opt.r_value) in values
    assert opt.r_name and opt.r_text


@pytest.mark.parametrize("opt", [o for o in OPTIONS if not o.forced], ids=lambda o: o.path)
def test_unforced_options_say_what_r_does(opt: options.Option) -> None:
    assert opt.r_note


@pytest.mark.parametrize("opt", [o for o in OPTIONS if o.forced], ids=lambda o: o.path)
def test_strict_parity_resets_each_option_with_one_warning(opt: options.Option) -> None:
    fields = _nested(opt.path, _non_r_value(opt))
    # Pin the default depth algorithm to R so that only the option under test changes.
    if opt.path != "depth_estimation.algorithm":
        fields.setdefault("depth_estimation", {})["algorithm"] = "acausal_interpolate"
    with pytest.warns(UserWarning) as record:
        entity = _entity(strict_r_parity=True, **fields)
    assert value_of(entity, opt.path) == opt.r_value
    messages = [str(w.message) for w in record]
    assert messages == [f"[tag] strict_r_parity overrides {opt.r_name} to {opt.r_text}."]


def test_strict_parity_quiet_when_already_r() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        entity = _entity(
            strict_r_parity=True, depth_estimation={"algorithm": "acausal_interpolate"}
        )
    for opt in OPTIONS:
        if opt.forced:
            assert value_of(entity, opt.path) == opt.r_value


def test_strict_parity_keeps_enum_types() -> None:
    with pytest.warns(UserWarning):
        entity = _entity(strict_r_parity=True, clock_source="sensor_timestamps")
    assert isinstance(entity.clock_source, Enum)
    assert isinstance(entity.depth_estimation.algorithm, Enum)


def test_without_strict_parity_nothing_is_reset() -> None:
    entity = _entity(clock_source="sensor_timestamps", dead_reckoning={"pitch_projection": True})
    assert value_of(entity, "clock_source") == "sensor_timestamps"
    assert entity.dead_reckoning.pitch_projection is True


def test_docs_table_is_current() -> None:
    assert TABLE.read_text() == options.inventory_rst(), (
        "docs/source/options_table.rst is stale; run python scripts/options_table.py"
    )
