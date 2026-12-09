# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""``score-track``: scores a track bundle and writes ``score.json`` into it.

The bundle gives the samples, its start and end fixes and its speed bound; ``--fixes`` adds
interior fixes and ``--dem`` the seafloor (see :ref:`scoring-a-track`).
"""

from __future__ import annotations

import csv
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from biologger_sim.core.georef import GeoFix, GeoReference, parse_float, parse_utc
from biologger_sim.core.species import max_sustained_speed
from biologger_sim.core.track_score import BY, SCHEMA, Dem, ScoreFix, score
from biologger_sim.io.track_bundle import read_bundle

# Track models whose track passes through the end fix by construction.
PINS_END_FIX = ("fix_pinned", "fix_interpolation")


def read_fixes_csv(path: Path, georef: GeoReference) -> list[ScoreFix]:
    """Fixes from a CSV (``time_utc, lat, lon, source[, error_m]``), in the bundle's frame."""
    fixes = []
    with path.open(newline="") as fh:
        for i, row in enumerate(csv.DictReader(fh), start=2):
            t = parse_utc(row.get("time_utc"))
            lat, lon = parse_float(row.get("lat")), parse_float(row.get("lon"))
            if t is None or lat is None or lon is None:
                raise ValueError(f"{path}:{i}: time_utc, lat and lon are required")
            north, east = georef.to_ne(lat, lon)
            source = (row.get("source") or "fix").strip()
            fixes.append(ScoreFix(source, t, north, east, parse_float(row.get("error_m"))))
    return sorted(fixes, key=lambda f: f.t)


def bundle_fixes(meta: dict[str, Any]) -> list[ScoreFix]:
    """The bundle's start and end fixes; ``used`` where the track model pins the track to them."""
    model = meta.get("track_model_used")
    out = []
    for f in meta.get("fixes") or []:
        kind = f["kind"]
        used = kind == "start" or (kind == "end" and model in PINS_END_FIX)
        out.append(
            ScoreFix(kind, float(f["t"]), float(f["north_m"]), float(f["east_m"]), None, used)
        )
    return out


def score_bundle(
    bundle_dir: Path,
    dem_dir: Path | None = None,
    fixes_csv: Path | None = None,
    v_max: float | None = None,
    write: bool = True,
) -> dict[str, Any]:
    """Scores one bundle; writes ``score.json`` into it unless ``write`` is False.

    The speed bound is ``v_max``, else the bundle's ``v_max_m_s``, else the species default.
    """
    meta, cols = read_bundle(bundle_dir)
    if not meta.get("origin") or not meta.get("fixes"):
        raise ValueError(f"{bundle_dir}: the bundle has no start fix to score against")
    origin = (float(meta["origin"]["lat"]), float(meta["origin"]["lon"]))
    fixes = bundle_fixes(meta)
    if fixes_csv is not None:
        start = next(f for f in fixes if f.kind == "start")
        georef = GeoReference(GeoFix(start.t, *origin))
        fixes += read_fixes_csv(fixes_csv, georef)
    bound_source = "given"
    if v_max is None:
        v_max = meta.get("v_max_m_s")
        bound_source = "bundle"
    if v_max is None:
        v_max = max_sustained_speed(meta.get("species"))
        bound_source = "species default"
    t = np.asarray(cols["t"], dtype=np.float64) + float(meta["t0"])
    north = np.asarray(cols["north_m"], dtype=np.float64)
    east = np.asarray(cols["east_m"], dtype=np.float64)
    depth = np.asarray(cols["depth_m"], dtype=np.float64)
    dem = Dem.read(dem_dir) if dem_dir is not None else None
    result = score(t, north, east, depth, origin, fixes, float(v_max), dem)
    before = next(
        (
            m["value"]
            for m in meta.get("metrics") or []
            if m["name"] == "end_fix_miss_before_placement"
        ),
        None,
    )
    out = {
        "schema": SCHEMA,
        "by": BY,
        "scored_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "deployment_id": meta.get("deployment_id"),
        "run_id": meta.get("run_id"),
        "track_model_used": meta.get("track_model_used"),
        "end_fix_miss_before_placement_m": before,
        "inputs": {
            "v_max_m_s": float(v_max),
            "v_max_source": bound_source,
            "fixes_csv": str(fixes_csv) if fixes_csv else None,
            "dem": None
            if dem is None
            else {"bounds": list(dem.bounds), "size": [dem.width, dem.height]},
        },
        **result,
    }
    if write:
        (bundle_dir / "score.json").write_text(json.dumps(out, indent=1) + "\n")
    return out


def metric_value(scored: dict[str, Any], name: str) -> float | None:
    return next((m["value"] for m in scored["metrics"] if m["name"] == name), None)


def table(rows: list[tuple[str, dict[str, Any]]]) -> str:
    """A plain-text table of scores, one row per track."""

    def f(v: float | None, scale: float = 1.0, digits: int = 1) -> str:
        return "--" if v is None or not math.isfinite(v) else f"{v * scale:.{digits}f}"

    head = (
        f"{'track':44s} {'model':16s} {'path km':>8s} {'open km':>8s} {'end km':>7s} "
        f"{'end %':>6s} {'prism %':>8s} {'need m/s':>8s} {'p50':>5s} {'p95':>5s} {'>bound %':>8s} "
        f"{'floor %':>8s} {'deep m':>7s}"
    )
    lines = [head]
    for label, s in rows:
        lines.append(
            f"{label[:44]:44s} {str(s['track_model_used'])[:16]:16s} "
            f"{f(metric_value(s, 'path_length'), 1e-3):>8s} "
            f"{f(s.get('end_fix_miss_before_placement_m'), 1e-3, 2):>8s} "
            f"{f(metric_value(s, 'end_fix_miss'), 1e-3, 2):>7s} "
            f"{f(metric_value(s, 'end_fix_miss_pct_path')):>6s} "
            f"{f(metric_value(s, 'prism_outside_share'), 100):>8s} "
            f"{f(metric_value(s, 'required_speed'), 1, 2):>8s} "
            f"{f(metric_value(s, 'speed_p50'), 1, 2):>5s} "
            f"{f(metric_value(s, 'speed_p95'), 1, 2):>5s} "
            f"{f(metric_value(s, 'speed_over_bound_share'), 100):>8s} "
            f"{f(metric_value(s, 'below_seafloor_share'), 100):>8s} "
            f"{f(metric_value(s, 'below_seafloor_max'), 1, 0):>7s}"
        )
    return "\n".join(lines)
