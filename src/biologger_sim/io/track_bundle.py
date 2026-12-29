# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Track bundles: a compact, georeferenced export of one deployment's placed track.

A bundle is a directory written by :func:`write_bundle`:

``track.json``
    Metadata (schema ``track-bundle-v2``): deployment and sim IDs, provenance (sim git commit,
    config hash), the track model applied, the deployment origin and fixes, ``t0``, the sample
    rate and count, the column list with units, and bounds in the local frame and in lat/lon.
    ``pipeline`` lists the steps that made the track and ``metrics`` the numbers it is judged
    by, each in the fixed shape of :mod:`biologger_sim.core.provenance` with open ``params``;
    ``reproducibility`` holds the recipe and its fingerprint
    (:mod:`biologger_sim.io.reproducibility`), with ``config.yaml``, ``environment.txt`` and,
    for a dirty tree, ``code.patch`` written next to ``track.json``.
    ``roll_continuity`` records how the roll continuity columns were derived (null when the
    rows carry no rotated acceleration).
``samples/<yyyy-mm-dd>.f32``
    The samples in chunks, one file per UTC day (split into ``<yyyy-mm-dd>-<k>.f32`` parts
    when a day would exceed :data:`MAX_CHUNK_BYTES`, so every file fits a static host's
    per-file limit; Cloudflare's is 25 MiB). Each chunk is little-endian Float32 column
    blocks: the chunk's ``count`` values of the first column, then of the second, and so on,
    in the order of :data:`COLUMNS`, then any :data:`OPTIONAL_COLUMNS` the run produced.
    ``track.json`` lists the columns and, under ``data.chunks``, each chunk's file, first
    sample index, count, byte count, SHA-256 and ``t0``. ``t`` is seconds since the chunk's
    own ``t0`` (Float32 seconds since one start lose 1 s resolution after 2**24 s, 194 days;
    within a day they hold 5 ms).
``track.geojson``
    The track as a GeoJSON LineString in WGS84, simplified with Douglas-Peucker at
    :data:`SIMPLIFY_TOLERANCE_M` in the local north/east frame. Written only when the
    deployment has a start fix (without one there is no lat/lon).

North and east are meters from the deployment origin (the start fix), as everywhere in the
simulator; latitude and longitude come from :meth:`GeoReference.to_latlon`.

:func:`read_bundle` also reads ``track-bundle-v1`` bundles, which kept all samples in one
``track.f32`` with ``t`` relative to ``t0``.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from numpy.typing import NDArray

from biologger_sim.core import provenance as core_provenance
from biologger_sim.core.georef import GeoReference
from biologger_sim.functions import roll
from biologger_sim.functions.roll import native_rate, roll_continuity

from . import reproducibility

SCHEMA = "track-bundle-v2"
SCHEMA_V1 = "track-bundle-v1"
CHUNK_DAY_S = 86400.0
# Largest sample file: under Cloudflare Workers static assets' 25 MiB (26,214,400 B) per file.
MAX_CHUNK_BYTES = 24 * 1024 * 1024
SIMPLIFY_TOLERANCE_M = 5.0

# (name, unit, source column in a <sim_id>_output.csv). VeDBA's and ODBA's unit depends on the
# processor and is filled in from Provenance.vedba_unit. The roll continuity columns have no
# source column: they are derived at the native rate from the attachment-rotated acceleration
# (ACCEL_SOURCE_COLUMNS) by biologger_sim.functions.roll before decimation.
COLUMNS: tuple[tuple[str, str, str | None], ...] = (
    ("t", "s", "timestamp"),
    ("north_m", "m", "pseudo_x"),
    ("east_m", "m", "pseudo_y"),
    ("depth_m", "m", "Depth"),
    ("heading_deg", "deg", "heading_degrees"),
    ("pitch_deg", "deg", "pitch_degrees"),
    ("roll_deg", "deg", "roll_degrees"),
    ("vedba", "", "VeDBA"),
    ("odba", "", "ODBA"),
    ("roll_unwrapped_deg", "deg", None),
    ("roll_rate_dps", "deg/s", None),
    ("roll_quality", "flag", None),
)
ACCEL_SOURCE_COLUMNS = ("X_Accel_rotate", "Y_Accel_rotate", "Z_Accel_rotate")
# Written after COLUMNS, and only when the run produced their source column: the current the
# correction applied, the through-water speed dead reckoning used, the rate of depth change, the
# pitch_fused depth filter's swim speed and depth uncertainty, the water temperature, the light
# level, and the acceleration split into its static (gravity) and dynamic parts. The
# acceleration's unit is the run's, as for VeDBA (ACCEL_COLUMNS take Provenance.vedba_unit).
OPTIONAL_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("current_east_m_s", "m/s", "current_u"),
    ("current_north_m_s", "m/s", "current_v"),
    ("current_up_m_s", "m/s", "current_w"),
    ("current_missing", "flag", "current_missing"),
    ("speed_m_s", "m/s", "speed_through_water"),
    ("depth_rate_m_s", "m/s", "depth_rate_m_s"),
    ("speed_from_depth_m_s", "m/s", "speed_from_depth_m_s"),
    ("depth_sigma_m", "m", "depth_sigma_m"),
    ("temperature_c", "degC", "temperature_c"),
    ("light_level", "tag units", "light_level"),
    ("accel_static_x", "", "X_Static"),
    ("accel_static_y", "", "Y_Static"),
    ("accel_static_z", "", "Z_Static"),
    ("accel_dynamic_x", "", "X_Dynamic"),
    ("accel_dynamic_y", "", "Y_Dynamic"),
    ("accel_dynamic_z", "", "Z_Dynamic"),
)
ACCEL_COLUMNS = tuple(name for name, _, _ in OPTIONAL_COLUMNS if name.startswith("accel_"))
# Flags that mark a stretch: 1 if set anywhere since the previous output sample.
STRETCH_FLAGS = ("roll_quality", "current_missing")

COLUMN_DESCRIPTIONS = {
    "roll_unwrapped_deg": "Cumulative roll, unwrapped at the native rate; value at sample time",
    "roll_rate_dps": "Roll rate, zero-phase low-passed; value at sample time",
    "roll_quality": "0 = fine, 1 = an uncertain unwrap step since the previous output sample",
    "current_east_m_s": "Eastward current applied at the animal's depth; value at sample time",
    "current_north_m_s": "Northward current applied at the animal's depth; value at sample time",
    "current_up_m_s": (
        "Upward current at the animal's depth from the parent ocean model (not applied to the "
        "track); value at sample time; NaN where the model has none"
    ),
    "current_missing": (
        "0 = modeled current, 1 = a missing forcing sample (still water) since the previous "
        "output sample"
    ),
    "speed_m_s": (
        "Through-water speed used by dead reckoning, before placement (a fix-pinned track "
        "scales it by the placement step's scale)"
    ),
    "depth_rate_m_s": (
        "Rate of depth change, positive descending: the output CSV's vertical_velocity (meters "
        "per record, as the R script writes it) times the record rate; value at sample time"
    ),
    "speed_from_depth_m_s": (
        "Swim speed along the body axis that the pitch_fused depth filter estimated from depth "
        "change and pitch, relaxing toward its prior while the animal swims level; value at "
        "sample time"
    ),
    "depth_sigma_m": (
        "Standard deviation of the pitch_fused depth (smoothed, or forward only with "
        "smoother: none); value at sample time"
    ),
    "temperature_c": (
        "Water temperature from the tag's external sensor, linearly interpolated between "
        "logged values (1 Hz or slower); value at sample time"
    ),
    "light_level": (
        "Light level as the number the tag logged, not converted to irradiance (not comparable "
        "between tag models); the reading nearest the sample time, not interpolated; NaN where "
        "none lies within 2 s"
    ),
}

_ACCEL_FRAME = (
    "body (tag) axes after the attachment rotation, forward-right-down: x toward the head, "
    "y to the right, z down; pitch_deg = -atan2(x, hypot(y, z)) (nose up positive) and "
    "roll_deg = atan2(y, z) (right side down positive) of the static part; value at sample time"
)
_ACCEL_PART = {
    "static": "Static acceleration (low-passed; points along gravity: about +1 g on z when level)",
    "dynamic": "Dynamic acceleration (total minus static; a snapshot of the native-rate signal)",
}
COLUMN_DESCRIPTIONS.update(
    {
        f"accel_{part}_{ax}": f"{what}, {ax} axis: {_ACCEL_FRAME}"
        for part, what in _ACCEL_PART.items()
        for ax in "xyz"
    }
)

# Lab mode (PostFactoProcessor) computes VeDBA from accelerations in m/s^2; streaming mode
# (StreamingProcessor) works in g, so its VeDBA is about 1/9.81 of the lab value.
VEDBA_UNIT_LAB = "m/s^2"
VEDBA_UNIT_STREAMING = "g"


@dataclass
class Provenance:
    """Where a track came from; written into ``track.json``."""

    deployment_id: str
    sim_id: str
    run_id: str | None = None
    source: str = "pipeline"  # "pipeline" (export-track) or "from-run" (back-filled)
    sim_git_commit: str | None = None
    sim_git_dirty: bool | None = None
    config_file: str | None = None
    config_sha256: str | None = None
    species: str | None = None
    track_model_configured: str | None = None
    track_model_used: str | None = None
    heading_correction_deg: float | None = None
    heading_correction_source: str | None = None
    v_max_m_s: float | None = None
    vedba_unit: str = VEDBA_UNIT_LAB
    notes: list[str] = field(default_factory=list)
    # How the track was made, step by step, and the numbers it is judged by; see
    # biologger_sim.core.provenance. None when unknown (back-filled runs).
    pipeline: list[dict[str, Any]] | None = None
    metrics: list[dict[str, Any]] | None = None
    # See biologger_sim.io.reproducibility.
    reproducibility: dict[str, Any] | None = None


def git_state(repo_dir: Path) -> tuple[str | None, bool | None]:
    """Returns (HEAD commit, working tree dirty) for ``repo_dir``, or (None, None) outside git."""
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None, None
    return commit, bool(status.strip())


def sha256_file(path: Path) -> str:
    """Hex SHA-256 of a file's bytes."""
    return reproducibility.sha256_file(path)


def decimate(t: NDArray[np.float64], rate_hz: float) -> NDArray[np.intp]:
    """Indices of the first sample in each 1/rate_hz bin, counted from ``t[0]``.

    Keeps recorded samples (no interpolation, so headings never average across north). A
    rate at or above the native rate keeps every sample. ``t`` must be non-decreasing.
    """
    if len(t) == 0:
        return np.zeros(0, dtype=np.intp)
    if rate_hz <= 0:
        raise ValueError("rate_hz must be positive")
    bins = np.floor((t - t[0]) * rate_hz + 1e-9).astype(np.int64)
    keep = np.ones(len(t), dtype=bool)
    keep[1:] = bins[1:] != bins[:-1]
    return np.flatnonzero(keep)


def douglas_peucker(x: NDArray[np.float64], y: NDArray[np.float64], tol: float) -> NDArray[np.intp]:
    """Indices of the points kept by Douglas-Peucker simplification at tolerance ``tol``.

    Distances are to the chord between segment ends (to the end point when the chord has zero
    length). Iterative, so long tracks cannot overflow the recursion limit.
    """
    n = len(x)
    if n <= 2:
        return np.arange(n, dtype=np.intp)
    keep = np.zeros(n, dtype=bool)
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        i, j = stack.pop()
        if j - i < 2:
            continue
        xs, ys = x[i + 1 : j], y[i + 1 : j]
        dx, dy = x[j] - x[i], y[j] - y[i]
        chord = float(np.hypot(dx, dy))
        if chord == 0.0:
            d = np.hypot(xs - x[i], ys - y[i])
        else:
            d = np.abs(dy * (xs - x[i]) - dx * (ys - y[i])) / chord
        k = int(np.argmax(d))
        if d[k] > tol:
            m = i + 1 + k
            keep[m] = True
            stack.append((i, m))
            stack.append((m, j))
    return np.flatnonzero(keep)


def to_latlon(
    georef: GeoReference, north: NDArray[np.float64], east: NDArray[np.float64]
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Vectorized :meth:`GeoReference.to_latlon` over arrays of north/east meters."""
    pairs = [georef.to_latlon(float(n), float(e)) for n, e in zip(north, east, strict=True)]
    if not pairs:
        return np.zeros(0), np.zeros(0)
    lat, lon = np.array(pairs, dtype=np.float64).T
    return lat, lon


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _finite_bounds(a: NDArray[Any]) -> list[float] | None:
    a = a[np.isfinite(a)]
    return [float(a.min()), float(a.max())] if a.size else None


def _georef_json(georef: GeoReference | None) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    if georef is None:
        return None, []
    origin = {"lat": georef.start.lat, "lon": georef.start.lon}
    fixes = [
        {
            "kind": "start",
            "t": georef.start.t,
            "time_utc": _iso(georef.start.t),
            "lat": georef.start.lat,
            "lon": georef.start.lon,
            "north_m": 0.0,
            "east_m": 0.0,
        }
    ]
    end_ne = georef.end_ne()
    if georef.end is not None and end_ne is not None:
        fixes.append(
            {
                "kind": "end",
                "t": georef.end.t,
                "time_utc": _iso(georef.end.t),
                "lat": georef.end.lat,
                "lon": georef.end.lon,
                "north_m": end_ne[0],
                "east_m": end_ne[1],
            }
        )
    return origin, fixes


def track_columns(rows: pd.DataFrame) -> dict[str, NDArray[np.float64]]:
    """Pulls the bundle columns (absolute Unix ``t``) out of an output-CSV DataFrame.

    Missing optional columns (heading without a magnetometer, say) become NaN; rows with a
    missing timestamp are dropped, and the rest are sorted by time.
    """
    if "timestamp" not in rows or "pseudo_x" not in rows or "pseudo_y" not in rows:
        raise ValueError("rows need timestamp, pseudo_x and pseudo_y columns")
    df = rows[rows["timestamp"].notna()].sort_values("timestamp", kind="stable")
    out: dict[str, NDArray[np.float64]] = {}
    for name, _, src in COLUMNS:
        if src is not None and src in df:
            out[name] = pd.to_numeric(df[src], errors="coerce").to_numpy(dtype=np.float64)
        else:
            out[name] = np.full(len(df), np.nan)
    for name, _, src in OPTIONAL_COLUMNS:
        if src in df:
            out[name] = pd.to_numeric(df[src], errors="coerce").to_numpy(dtype=np.float64)
    if all(c in df for c in ACCEL_SOURCE_COLUMNS):
        ax, ay, az = (
            pd.to_numeric(df[c], errors="coerce").to_numpy(dtype=np.float64)
            for c in ACCEL_SOURCE_COLUMNS
        )
        rc = roll_continuity(out["t"], ax, ay, az)
        out["roll_unwrapped_deg"] = rc.roll_unwrapped_deg
        out["roll_rate_dps"] = rc.roll_rate_dps
        out["roll_quality"] = rc.uncertain.astype(np.float64)
    return out


def decimate_quality(flags: NDArray[np.float64], idx: NDArray[np.intp]) -> NDArray[np.float64]:
    """Per output sample, 1 if any flag is set since the previous output sample, else 0.

    Output sample ``k`` covers native samples ``idx[k-1] + 1`` to ``idx[k]`` (just ``idx[0]``
    for the first), so the flag marks the stretch a chart draws between ``k - 1`` and ``k``.
    All-NaN flags (no acceleration to derive them from) stay NaN.
    """
    if len(idx) == 0:
        return np.zeros(0)
    if np.isnan(flags).all():
        return np.full(len(idx), np.nan)
    c = np.cumsum(np.nan_to_num(flags) > 0)
    hits = c[idx]
    out = np.empty(len(idx))
    out[0] = float(hits[0] > (c[idx[0] - 1] if idx[0] > 0 else 0))
    out[1:] = (np.diff(hits) > 0).astype(np.float64)
    return out


def day_chunks(t_abs: NDArray[np.float64], max_samples: int) -> list[tuple[int, int]]:
    """Index ranges ``[start, stop)`` of the samples in each UTC day, in order, a day split
    into equal-length parts of at most ``max_samples``."""
    if not np.isfinite(t_abs).all():
        raise ValueError("sample times must be finite to chunk a bundle")
    day = np.floor(t_abs / CHUNK_DAY_S).astype(np.int64)
    cuts = np.r_[0, np.flatnonzero(np.diff(day)) + 1, len(t_abs)]
    out: list[tuple[int, int]] = []
    for a, b in itertools.pairwise(cuts):
        parts = -(-(int(b) - int(a)) // max_samples)
        edges = np.linspace(int(a), int(b), parts + 1).round().astype(int)
        out.extend((int(x), int(y)) for x, y in itertools.pairwise(edges))
    return out


def write_bundle(
    out_dir: Path,
    rows: pd.DataFrame,
    georef: GeoReference | None,
    provenance: Provenance,
    rate_hz: float = 1.0,
    tolerance_m: float = SIMPLIFY_TOLERANCE_M,
) -> dict[str, Any]:
    """Writes ``track.json``, the ``samples/`` chunks and (with a georeference) ``track.geojson``.

    ``rows`` holds pipeline output records (the columns of ``<sim_id>_output.csv``) at the
    native rate; they are decimated to ``rate_hz``. Returns the ``track.json`` content.
    """
    cols = track_columns(rows)
    native_hz = native_rate(cols["t"])
    has_roll = not np.isnan(cols["roll_quality"]).all()
    uncertain_fraction = float(np.nanmean(cols["roll_quality"])) if has_roll else None
    idx = decimate(cols["t"], rate_hz)
    flags = {k: decimate_quality(cols[k], idx) for k in STRETCH_FLAGS if k in cols}
    # Every other column (roll_unwrapped_deg included) takes the value at the sample time,
    # which keeps the cumulative roll cumulative.
    cols = {k: v[idx] for k, v in cols.items()}
    cols.update(flags)
    names = [name for name, _, _ in COLUMNS] + [n for n, _, _ in OPTIONAL_COLUMNS if n in cols]
    count = len(idx)
    if count == 0:
        raise ValueError("no samples to export")
    t_abs = cols["t"].astype(np.float64)
    t0 = float(t_abs[0])
    cols["t"] = t_abs - t0

    core_provenance.validate(provenance.pipeline or [], provenance.metrics or [])
    out_dir.mkdir(parents=True, exist_ok=True)

    # One file per UTC day (parts for a day too large for one file), each column blocks of
    # little-endian Float32 with t relative to the chunk's first sample.
    sample_dir = out_dir / "samples"
    sample_dir.mkdir(exist_ok=True)
    for stale in sample_dir.glob("*.f32"):
        stale.unlink()
    max_samples = max(1, MAX_CHUNK_BYTES // (4 * len(names)))
    ranges = day_chunks(t_abs, max_samples)
    per_day: dict[int, list[tuple[int, int]]] = {}
    for r in ranges:
        per_day.setdefault(_day_of(float(t_abs[r[0]])), []).append(r)
    chunks: list[dict[str, Any]] = []
    for a, b in ranges:
        c0 = float(t_abs[a])
        block = np.stack(
            [t_abs[a:b] - c0 if name == "t" else cols[name][a:b] for name in names]
        ).astype("<f4")
        data = block.tobytes(order="C")
        day = datetime.fromtimestamp(c0, timezone.utc).strftime("%Y-%m-%d")
        parts = per_day[_day_of(c0)]
        part = f"-{parts.index((a, b)) + 1}" if len(parts) > 1 else ""
        rel = f"samples/{day}{part}.f32"
        (out_dir / rel).write_bytes(data)
        chunks.append(
            {
                "file": rel,
                "start": a,
                "count": b - a,
                "t0": c0,
                "t0_utc": _iso(c0),
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )

    north, east = cols["north_m"], cols["east_m"]
    lat_bounds = lon_bounds = None
    geojson_points = 0
    if georef is not None:
        lat, lon = to_latlon(georef, north, east)
        lat_bounds, lon_bounds = _finite_bounds(lat), _finite_bounds(lon)
        ok = np.flatnonzero(np.isfinite(north) & np.isfinite(east))
        kept = ok[douglas_peucker(north[ok], east[ok], tolerance_m)]
        geojson_points = len(kept)
        feature = {
            "type": "Feature",
            "geometry": {
                "type": "LineString",
                "coordinates": [[round(float(lon[i]), 7), round(float(lat[i]), 7)] for i in kept],
            },
            "properties": {
                "schema": SCHEMA,
                "deployment_id": provenance.deployment_id,
                "sim_id": provenance.sim_id,
                "run_id": provenance.run_id,
                "simplify_tolerance_m": tolerance_m,
                "time_start_utc": _iso(t0),
                "time_end_utc": _iso(t0 + float(cols["t"][-1])),
            },
        }
        collection = {"type": "FeatureCollection", "features": [feature]}
        (out_dir / "track.geojson").write_text(json.dumps(collection, separators=(",", ":")))

    origin, fixes = _georef_json(georef)
    units = {name: unit for name, unit, _ in (*COLUMNS, *OPTIONAL_COLUMNS)}
    units["vedba"] = units["odba"] = provenance.vedba_unit
    for name in ACCEL_COLUMNS:
        units[name] = provenance.vedba_unit
    roll_meta = (
        {
            "source": "accelerometer",
            "input_columns": list(ACCEL_SOURCE_COLUMNS),
            "native_rate_hz": native_hz,
            "roll_smoothing_s": roll.SMOOTH_S,
            "rate_cutoff_hz": roll.RATE_CUTOFF_HZ,
            "step_limit_deg": roll.STEP_LIMIT_DEG,
            "pitch_limit_deg": roll.PITCH_LIMIT_DEG,
            "accel_norm_tol_g": roll.ACCEL_NORM_TOL,
            "ayz_min_g": roll.AYZ_MIN,
            "gap_factor": roll.GAP_FACTOR,
            "uncertain_native_fraction": uncertain_fraction,
        }
        if has_roll
        else None
    )
    meta: dict[str, Any] = {
        "schema": SCHEMA,
        "deployment_id": provenance.deployment_id,
        "sim_id": provenance.sim_id,
        "run_id": provenance.run_id,
        "created_utc": datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "provenance": {
            "source": provenance.source,
            "sim_git_commit": provenance.sim_git_commit,
            "sim_git_dirty": provenance.sim_git_dirty,
            "config_file": provenance.config_file,
            "config_sha256": provenance.config_sha256,
            "notes": provenance.notes,
        },
        "species": provenance.species,
        "track_model_configured": provenance.track_model_configured,
        "track_model_used": provenance.track_model_used,
        "heading_correction_deg": provenance.heading_correction_deg,
        "heading_correction_source": provenance.heading_correction_source,
        "v_max_m_s": provenance.v_max_m_s,
        "pipeline": provenance.pipeline,
        "metrics": provenance.metrics,
        "reproducibility": provenance.reproducibility,
        "origin": origin,
        "fixes": fixes,
        "t0": t0,
        "t0_utc": _iso(t0),
        "duration_s": float(cols["t"][-1]),
        "rate_hz": rate_hz,
        "count": count,
        "data": {
            "dtype": "float32",
            "byte_order": "little",
            "layout": "column_blocks",
            "chunking": "utc_day",
            "bytes": sum(c["bytes"] for c in chunks),
            "chunks": chunks,
        },
        "columns": [
            {
                "name": name,
                "unit": units[name],
                **({"relative_to": "chunk_t0"} if name == "t" else {}),
                **(
                    {"description": COLUMN_DESCRIPTIONS[name]}
                    if name in COLUMN_DESCRIPTIONS
                    else {}
                ),
            }
            for name in names
        ],
        "roll_continuity": roll_meta,
        "bounds": {
            "north_m": _finite_bounds(north),
            "east_m": _finite_bounds(east),
            "depth_m": _finite_bounds(cols["depth_m"]),
            "lat": lat_bounds,
            "lon": lon_bounds,
        },
        "geojson": (
            {"file": "track.geojson", "points": geojson_points, "simplify_tolerance_m": tolerance_m}
            if georef is not None
            else None
        ),
    }
    (out_dir / "track.json").write_text(json.dumps(meta, indent=2) + "\n")
    return meta


def _day_of(t: float) -> int:
    return int(np.floor(t / CHUNK_DAY_S))


def read_bundle(bundle_dir: Path) -> tuple[dict[str, Any], dict[str, NDArray[np.floating]]]:
    """Reads a bundle back: (``track.json`` content, column name to array).

    ``t`` comes back as Float64 seconds since ``t0`` (Float32 for a v1 bundle, which stored
    it so); the other columns are Float32. A v2 chunk whose size or SHA-256 differs from the
    manifest raises ``ValueError``.
    """
    meta = json.loads((bundle_dir / "track.json").read_text())
    count = int(meta["count"])
    names = [c["name"] for c in meta["columns"]]
    if meta.get("schema") == SCHEMA_V1:
        raw = np.frombuffer((bundle_dir / "track.f32").read_bytes(), dtype="<f4")
        if raw.size != count * len(names):
            raise ValueError(f"track.f32 has {raw.size} values, expected {count * len(names)}")
        return meta, {name: raw[i * count : (i + 1) * count] for i, name in enumerate(names)}
    t0 = float(meta["t0"])
    parts: dict[str, list[NDArray[np.floating]]] = {name: [] for name in names}
    for chunk in meta["data"]["chunks"]:
        data = (bundle_dir / chunk["file"]).read_bytes()
        n = int(chunk["count"])
        if len(data) != n * len(names) * 4 or hashlib.sha256(data).hexdigest() != chunk["sha256"]:
            raise ValueError(f"{chunk['file']} does not match track.json")
        raw = np.frombuffer(data, dtype="<f4")
        for i, name in enumerate(names):
            col = raw[i * n : (i + 1) * n]
            offset = float(chunk["t0"]) - t0
            parts[name].append(col.astype(np.float64) + offset if name == "t" else col)
    cols = {name: np.concatenate(p) if p else np.zeros(0, dtype="<f4") for name, p in parts.items()}
    if any(len(v) != count for v in cols.values()):
        raise ValueError(f"the chunks hold {len(cols[names[0]])} samples, expected {count}")
    return meta, cols
