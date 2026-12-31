# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""The inventory of an entity's optional behaviors, and what ``strict_r_parity`` forces.

Each :class:`Option` names one config field that changes what a run does, and the registry is
the only such list. ``EntityConfig.enforce_r_parity`` resets every option that has an
``r_value``; ``scripts/options_table.py`` renders the registry as the docs page
``options.rst``. A unit test compares the registry and the config models: a new enum or
switch fails the tests until it has an entry here, with its R value or the reason it has
none.
"""

import warnings
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

LAB = "lab"
STREAMING = "streaming"

IN_USE = "in use"
NOT_READ = "not read"  # declared in the config models; no code reads it


@dataclass(frozen=True)
class Option:
    """One optional run behavior."""

    path: str  # dotted path from EntityConfig, e.g. "depth_estimation.algorithm"
    summary: str  # one line for the inventory page
    applies_to: tuple[str, ...]  # processors that read it (LAB, STREAMING); () when none does
    status: str = IN_USE
    # The value strict_r_parity forces; None leaves the option as configured.
    r_value: Any = None
    # How the parity warning names the option and its R value.
    r_name: str = ""
    r_text: str = ""
    # False: the parity reset warns only when the config set the option, not for its default.
    warn_on_default: bool = True
    # For an option strict_r_parity leaves alone: what the R script does.
    r_note: str = ""
    # Shown after the default when the mode changes it.
    default_note: str = ""

    @property
    def forced(self) -> bool:
        return self.r_value is not None


# The R overrides come first, in the order enforce_r_parity has always applied them.
OPTIONS: tuple[Option, ...] = (
    Option(
        "clock_source",
        "Integration time step: 1/sampling_rate_hz, or the record timestamp differences.",
        (LAB,),
        r_value="fixed_frequency",
        r_name="clock_source",
        r_text="FIXED_FREQ",
    ),
    Option(
        "calibration.attachment_angle_mode",
        "Declared only. Lab Mode computes the attachment angles from the records; Simulation "
        "Mode uses locked_attachment_*_deg when they are set.",
        (),
        status=NOT_READ,
        r_value="batch_compute",
        r_name="attachment_angle_mode",
        r_text="BATCH_COMPUTE",
    ),
    Option(
        "calibration.magnetometer_mode",
        "Declared only. Lab Mode fits the magnetometer offsets from the records; Simulation "
        "Mode uses locked_mag_offset_* when they are set.",
        (),
        status=NOT_READ,
        r_value="batch_compute",
        r_name="magnetometer_mode",
        r_text="BATCH_COMPUTE",
    ),
    Option(
        "depth_estimation.algorithm",
        "Lab Mode depth. acausal_interpolate interpolates the readings and takes a 5 s mean (R); "
        "pitch_fused predicts depth from swim speed and pitch and corrects it at each reading; "
        "causal_sample_hold and off both keep the raw readings. Simulation Mode ignores it.",
        (LAB,),
        r_value="acausal_interpolate",
        r_name="depth algorithm",
        r_text="ACAUSAL_INTERP",
    ),
    Option(
        "depth_estimation.split_at_gaps",
        "acausal_interpolate only: interpolate and average each continuous stretch of the "
        "record alone, so depth is not blended across a gap in the recording (a time step "
        "longer than 1 s). The R script works over the sample index and ignores gaps.",
        (LAB,),
        r_value=False,
        r_name="split_at_gaps",
        r_text="false",
        warn_on_default=False,
    ),
    Option(
        "calibration.sensor_signs",
        "Sign convention of the recorded accelerometer and magnetometer; negated flips both "
        "channel signs.",
        (LAB, STREAMING),
        r_value="r_script",
        r_name="sensor_signs",
        r_text="R_SCRIPT",
    ),
    Option(
        "dead_reckoning.constant_speed_m_s",
        "Dead-reckoning through-water speed (m/s).",
        (LAB, STREAMING),
        r_value=1.0,
        r_name="constant_speed_m_s",
        r_text="1.0",
    ),
    Option(
        "dead_reckoning.pitch_projection",
        "Integrate speed x cos(pitch), the horizontal speed, rather than the full speed.",
        (LAB,),
        r_value=False,
        r_name="pitch_projection",
        r_text="false",
    ),
    Option(
        "dead_reckoning.speed_model",
        "Streaming speed: constant, or ODBA x odba_speed_factor. Lab Mode runs at "
        "constant_speed_m_s whatever is set.",
        (STREAMING,),
        r_note="Lab Mode runs constant",
        default_note="LAB mode: constant",
    ),
    Option(
        "dead_reckoning.track_model",
        "Track placement: as integrated, pinned to the start and end fixes, or linearly "
        "interpolated.",
        (LAB,),
        r_note="R: dead_reckoning",
    ),
    Option(
        "dead_reckoning.current_correction.enabled",
        "Ocean-current drift added to the track; on when forcingkit_url or ocean_store is set.",
        (LAB,),
        r_note="R: off",
    ),
    Option(
        "calibration.accel_depth_bias",
        "Fit and remove a depth-dependent accelerometer offset.",
        (LAB, STREAMING),
        r_note="R: false",
    ),
    Option(
        "depth_estimation.pitch_fused.depth_readings",
        "pitch_fused only: where the readings are. raw takes the records with a depth value; "
        "held takes the start of each run of equal values (sample-and-hold columns); "
        "slope_changes recovers them from a column interpolated between readings; auto picks "
        "raw when at most half the records hold a value, else held when the value changes "
        "only every 3 records or more (median), else slope_changes.",
        (LAB,),
        r_note="R: not used",
    ),
    Option(
        "depth_estimation.pitch_fused.surface_censor",
        "pitch_fused only: read a 0 m reading as shallower than one sensor step, not as 0 m.",
        (LAB,),
        r_note="R: not used",
    ),
    Option(
        "depth_estimation.pitch_fused.smoother",
        "pitch_fused only: rts smooths the forward filter backward over the whole record; none "
        "keeps the forward (causal) filter.",
        (LAB,),
        r_note="R: not used",
    ),
)

# Entity-config enum and bool fields that are not behaviors; each value gives the reason.
NOT_OPTIONS: dict[str, str] = {
    "strict_r_parity": "the parity switch itself",
    "save_telemetry": "output only",
}

_BY_PATH = {o.path: o for o in OPTIONS}


def option(path: str) -> Option:
    return _BY_PATH[path]


def _parent_and_name(root: Any, path: str) -> tuple[Any, str]:
    *parents, name = path.split(".")
    obj = root
    for p in parents:
        obj = getattr(obj, p)
    return obj, name


def value_of(entity: Any, path: str) -> Any:
    """An entity config's option value; an enum gives its plain value."""
    obj, name = _parent_and_name(entity, path)
    value = getattr(obj, name)
    return value.value if isinstance(value, Enum) else value


def field_type(path: str) -> Any:
    """An option field's annotation; a derived on/off property counts as bool."""
    from biologger_sim.core.types import EntityConfig

    model: Any = EntityConfig
    *parents, name = path.split(".")
    for p in parents:
        model = model.model_fields[p].annotation
    if name not in model.model_fields:
        return bool  # a property, such as current_correction.enabled
    return model.model_fields[name].annotation


def allowed_values(path: str) -> tuple[str, ...]:
    kind = field_type(path)
    if isinstance(kind, type) and issubclass(kind, Enum):
        return tuple(str(m.value) for m in kind)
    if kind is bool:
        return ("true", "false")
    return ("number",)


def default_of(path: str) -> Any:
    from biologger_sim.core.types import EntityConfig

    return value_of(EntityConfig.model_construct(sim_id="", input_file=Path()), path)


def enforce_r_parity(entity: Any) -> None:
    """Resets every forced option to its R value; each change emits one warning, except a
    default the option marks ``warn_on_default=False``."""
    for opt in OPTIONS:
        if not opt.forced or value_of(entity, opt.path) == opt.r_value:
            continue
        obj, name = _parent_and_name(entity, opt.path)
        if opt.warn_on_default or name in obj.model_fields_set:
            warnings.warn(
                f"[{entity.sim_id}] strict_r_parity overrides {opt.r_name} to {opt.r_text}.",
                stacklevel=4,
            )
        kind = field_type(opt.path)
        is_enum = isinstance(kind, type) and issubclass(kind, Enum)
        setattr(obj, name, kind(opt.r_value) if is_enum else opt.r_value)


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


HEADER = ("Option", "Values", "Default", "strict_r_parity", "Read by", "Status", "What it does")


def inventory_rows() -> list[tuple[str, ...]]:
    """One row per option; HEADER names the columns."""
    rows: list[tuple[str, ...]] = []
    for opt in OPTIONS:
        default = _text(default_of(opt.path))
        if opt.default_note:
            default += f" ({opt.default_note})"
        r = _text(opt.r_value) if opt.forced else f"not forced ({opt.r_note})"
        rows.append(
            (
                opt.path,
                ", ".join(allowed_values(opt.path)),
                default,
                r,
                ", ".join(opt.applies_to) or "none",
                opt.status,
                opt.summary,
            )
        )
    return rows


def inventory_rst() -> str:
    """The inventory as an RST list-table; docs/source/options_table.rst holds exactly this text."""
    lines = [
        ".. Generated file. Edit src/biologger_sim/core/options.py, then run "
        "scripts/options_table.py.",
        "",
        ".. list-table::",
        "   :header-rows: 1",
        "   :widths: 18 14 12 14 8 7 27",
        "",
    ]
    for i, row in enumerate((HEADER, *inventory_rows())):
        first, *rest = row
        lines.append(f"   * - {first if i == 0 else f'``{first}``'}")
        lines.extend(f"     - {cell}" for cell in rest)
    return "\n".join(lines) + "\n"
