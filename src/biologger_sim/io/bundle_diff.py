# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Compare two track bundles column by column: the reproducibility check for exports.

A re-export of a published track, at a new commit and with the track's own ``config.yaml``,
should give the same columns. :func:`diff_bundles` reports, for each column, the largest
absolute difference, and which columns, pipeline steps and recipe entries differ;
:func:`problems` turns that into the list of differences beyond a tolerance. The
``diff-bundles`` command prints both and exits 1 on any problem.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from biologger_sim.io.track_bundle import read_bundle

# Recipe entries compared (the rest, such as the commit, are expected to change).
RECIPE_KEYS = ("inputs", "config_sha256", "environment_sha256")


@dataclass
class ColumnDiff:
    """One column present in both bundles."""

    max_abs: float
    rows_differ: int
    nan_mismatch: int


@dataclass
class BundleDiff:
    """What differs between an original bundle and a re-export."""

    count: tuple[int, int]
    columns: dict[str, ColumnDiff] = field(default_factory=dict)
    only_original: list[str] = field(default_factory=list)
    only_new: list[str] = field(default_factory=list)
    steps: dict[str, tuple[Any, Any]] = field(default_factory=dict)
    recipe: dict[str, tuple[Any, Any]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "count": list(self.count),
            "columns": {k: vars(v) for k, v in self.columns.items() if v.max_abs or v.nan_mismatch},
            "only_original": self.only_original,
            "only_new": self.only_new,
            "steps": {k: {"original": a, "new": b} for k, (a, b) in self.steps.items()},
            "recipe": {k: {"original": a, "new": b} for k, (a, b) in self.recipe.items()},
        }


def bundle_dir(path: Path) -> Path:
    """The directory holding ``track.json``: ``path`` itself or the first one below it."""
    if (path / "track.json").exists():
        return path
    found = next(path.rglob("track.json"), None)
    if found is None:
        raise FileNotFoundError(f"no track.json in {path}")
    return found.parent


def _steps(meta: dict[str, Any]) -> dict[str, dict[str, Any]]:
    keys = ("method", "version", "status", "params")
    return {s["step"]: {k: s.get(k) for k in keys} for s in meta.get("pipeline") or []}


def diff_bundles(original: Path, new: Path) -> BundleDiff:
    """Column, pipeline-step and recipe differences of ``new`` against ``original``."""
    m0, c0 = read_bundle(bundle_dir(original))
    m1, c1 = read_bundle(bundle_dir(new))
    out = BundleDiff(count=(int(m0["count"]), int(m1["count"])))
    out.only_original = sorted(set(c0) - set(c1))
    out.only_new = sorted(set(c1) - set(c0))
    for name in sorted(set(c0) & set(c1)):
        a = np.asarray(c0[name], np.float64)
        b = np.asarray(c1[name], np.float64)
        if a.shape != b.shape:
            out.columns[name] = ColumnDiff(float("inf"), max(a.size, b.size), 0)
            continue
        nan_a, nan_b = np.isnan(a), np.isnan(b)
        both = ~nan_a & ~nan_b
        delta = np.abs(a[both] - b[both])
        out.columns[name] = ColumnDiff(
            float(delta.max()) if delta.size else 0.0,
            int((delta > 0).sum()),
            int((nan_a != nan_b).sum()),
        )
    s0, s1 = _steps(m0), _steps(m1)
    for k in sorted(set(s0) | set(s1)):
        if s0.get(k) != s1.get(k):
            out.steps[k] = (s0.get(k), s1.get(k))
    r0 = (m0.get("reproducibility") or {}).get("recipe") or {}
    r1 = (m1.get("reproducibility") or {}).get("recipe") or {}
    for k in RECIPE_KEYS:
        if r0.get(k) != r1.get(k):
            out.recipe[k] = (r0.get(k), r1.get(k))
    return out


def problems(
    diff: BundleDiff,
    atol: dict[str, float] | None = None,
    default_atol: float = 0.0,
    allow_new_columns: bool = True,
) -> list[str]:
    """Differences beyond tolerance: a count change, a lost column, NaN placement, or a column
    whose largest difference exceeds its ``atol`` (``default_atol`` for unnamed columns)."""
    atol = atol or {}
    found = []
    if diff.count[0] != diff.count[1]:
        found.append(f"count {diff.count[0]} -> {diff.count[1]}")
    found += [f"column {c} missing from the new bundle" for c in diff.only_original]
    if not allow_new_columns:
        found += [f"column {c} only in the new bundle" for c in diff.only_new]
    for name, d in diff.columns.items():
        if d.nan_mismatch:
            found.append(f"column {name}: NaN at {d.nan_mismatch} different rows")
        limit = atol.get(name, default_atol)
        if d.max_abs > limit:
            found.append(f"column {name}: max |diff| {d.max_abs:.3g} > {limit:.3g}")
    return found


__all__ = ["BundleDiff", "ColumnDiff", "bundle_dir", "diff_bundles", "problems"]
