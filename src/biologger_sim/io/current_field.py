# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""The ocean model's own current field around a track, for the viewer's streamlines.

A bundle's ``current_*`` columns hold the current at the animal only, sampled from forcingkit's
z-v3 store (the model regridded to fixed lat/lon and depth levels). Streamlines that cross the
track need the field beside it as well, and on the model's own cells. This module adds an
optional ``current_field/`` directory to a written bundle (schema ``current-field-v1``) from
forcingkit's volume-v1 store: NECOFS FVCOM element velocities on the model's triangles and
sigma layers, exactly as the model wrote them.

For each model hour the track spans, the field keeps:

- the elements whose centroid lies within ``radius_m`` of a track position in the half hour
  either side of it, and the elements sharing a node with those (so a line can cross a cell
  or two where the cells are kilometers across);
- the sigma layers that bracket the animal's depth range in that hour at those elements, so
  the viewer can interpolate to the animal's depth between layer centers.

Files (little-endian; every block starts at a multiple of 4 bytes):

``field.json``
    The model, the layer count, and one record per hour: its time, day file, byte offset,
    element and node counts, and first and last layer kept (zero-based, surface first).
``mesh.bin``
    Node east, north (m from the bundle origin), water depth h (m, positive down) and sigma at
    the layer centers (node-major, N x K), all Float32; then the triangles as Uint32 node indices.
``YYYYMMDD.bin``
    Per hour: the element indices (Uint32), the unique nodes of those elements in ascending
    order (Uint32), u and v (Int16 mm/s, element-major), zeta at those nodes (Int16 mm, positive
    up), and padding to 4 bytes. -32768 marks a missing value.

The layer-center elevation at a node is ``siglay * (h + zeta) + zeta`` (m, positive up); an
animal at depth d sits at elevation -d.

Only NECOFS has a volume store so far; a bundle whose current correction used another model,
or none, gets no field.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray
from scipy.spatial import cKDTree

from ..core.georef import EARTH_RADIUS_M
from ..core.provenance import find_step
from .track_bundle import read_bundle

logger = logging.getLogger(__name__)

SCHEMA = "current-field-v1"
STORE_SCHEMA = "volume-v1"
DIRNAME = "current_field"
MISSING = -32768
HOUR_S = 3600.0
DAY_S = 86400.0
WINDOW_S = 1800.0  # track positions within half an hour of a model hour seed it
DEFAULT_RADIUS_M = 3000.0
MODELS = {
    "necofs": {"source": "necofs", "label": "NECOFS (FVCOM GOM7)", "credit": "NECOFS/UMASSD"},
}

# bbox [west, south, east, north], start (Unix s, on the hour), hours -> a volume-v1 dataset:
# a mapping of names to array-likes (an xarray Dataset qualifies).
VolumeFetch = Callable[[list[float], float, int], Mapping[str, Any]]


def _arr(ds: Mapping[str, Any], name: str) -> NDArray[Any]:
    v = ds[name]
    return np.asarray(getattr(v, "values", v))


def _unix(times: NDArray[Any]) -> NDArray[np.float64]:
    if np.issubdtype(times.dtype, np.datetime64):
        return times.astype("datetime64[ms]").astype(np.int64).astype(np.float64) / 1000.0
    return times.astype(np.float64)


def quantize(a: NDArray[Any], scale: float) -> NDArray[np.int16]:
    """``a * scale`` rounded to Int16, clipped to +-32767, NaN as -32768."""
    q = np.round(np.asarray(a, dtype=np.float64) * scale)
    out = np.clip(np.nan_to_num(q, nan=0.0), -32767, 32767).astype("<i2")
    out[~np.isfinite(q)] = MISSING
    return out


@dataclass
class _Hour:
    t: float
    elements: NDArray[np.int64]  # model element ids
    nodes: NDArray[np.int64]  # model node ids, ascending
    k0: int
    k1: int
    u: NDArray[np.int16]  # (elements, layers)
    v: NDArray[np.int16]
    zeta: NDArray[np.int16]  # (nodes,)


@dataclass
class _Mesh:
    """Nodes and elements seen so far, by model id."""

    node_xy: dict[int, tuple[float, float, float]] = field(default_factory=dict)
    node_sig: dict[int, NDArray[np.float32]] = field(default_factory=dict)
    tri: dict[int, tuple[int, int, int]] = field(default_factory=dict)
    # Each volume response's attributes, for its upstream provenance (``_upstream``).
    upstream: list[dict[str, Any]] = field(default_factory=list)

    def add(self, ds: Mapping[str, Any], east: NDArray[Any], north: NDArray[Any]) -> None:
        node_id = _arr(ds, "node_id").astype(np.int64)
        h = _arr(ds, "h")
        sig = _arr(ds, "siglay")  # (siglay, node)
        for i, nid in enumerate(node_id):
            if int(nid) not in self.node_xy:
                self.node_xy[int(nid)] = (float(east[i]), float(north[i]), float(h[i]))
                self.node_sig[int(nid)] = sig[:, i].astype(np.float32)
        tri = _arr(ds, "triangles").astype(np.int64)
        for e, eid in enumerate(_arr(ds, "element_id").astype(np.int64)):
            if int(eid) not in self.tri:
                a, b, c = (int(node_id[j]) for j in tri[e])
                self.tri[int(eid)] = (a, b, c)


def _ne(
    lat: NDArray[Any], lon: NDArray[Any], lat0: float, lon0: float
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """North and east meters from the origin, as :meth:`GeoReference.to_ne`."""
    north = np.radians(np.asarray(lat, dtype=np.float64) - lat0) * EARTH_RADIUS_M
    east = (
        np.radians(np.asarray(lon, dtype=np.float64) - lon0)
        * EARTH_RADIUS_M
        * math.cos(math.radians(lat0))
    )
    return north, east


def _strings(v: Any) -> list[str]:
    """An attribute as a list of strings: a JSON list, a plain string, or a sequence."""
    if v is None:
        return []
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return [v]
        if isinstance(v, str):
            return [v]
    return [str(x) for x in np.atleast_1d(np.asarray(v, dtype=object)).ravel()]


def _upstream(attrs: list[dict[str, Any]]) -> dict[str, Any]:
    """The upstream products and the upstream server's collections, each in order of use, and the
    first and last time (ISO 8601 UTC) the server wrote the files read and the records were
    retrieved, across the volume responses, from forcingkit's ``upstream_products``,
    ``upstream_collections``, ``upstream_modified_utc`` and ``upstream_retrieved_utc``. Each key is
    left out when no response carries its attribute (stores built before forcingkit recorded it).
    ``product`` is forcingkit's id (``necofs_seaplan_hindcast``); ``collection`` is the name SMAST's
    THREDDS catalog gives (``Seaplan_33_Hindcast_v1``)."""
    lists: dict[str, list[str]] = {"product": [], "collection": []}
    spans: dict[str, list[str]] = {"modified_utc": [], "retrieved_utc": []}
    for a in attrs:
        for key, name in (("product", "upstream_products"), ("collection", "upstream_collections")):
            for value in _strings(a.get(name)):
                if value not in lists[key]:
                    lists[key].append(value)
        spans["modified_utc"] += _strings(a.get("upstream_modified_utc"))
        spans["retrieved_utc"] += _strings(a.get("upstream_retrieved_utc"))
    out: dict[str, Any] = {k: v for k, v in lists.items() if v}
    out.update({k: [min(v), max(v)] for k, v in spans.items() if v})
    return out


def _bbox(
    north: NDArray[Any], east: NDArray[Any], lat0: float, lon0: float, margin_m: float
) -> list[float]:
    cos0 = math.cos(math.radians(lat0))
    s = lat0 + math.degrees((float(np.min(north)) - margin_m) / EARTH_RADIUS_M)
    n = lat0 + math.degrees((float(np.max(north)) + margin_m) / EARTH_RADIUS_M)
    w = lon0 + math.degrees((float(np.min(east)) - margin_m) / (EARTH_RADIUS_M * cos0))
    e = lon0 + math.degrees((float(np.max(east)) + margin_m) / (EARTH_RADIUS_M * cos0))
    return [round(w, 5), round(s, 5), round(e, 5), round(n, 5)]


def _day(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y%m%d")


def select_hour(
    t: float,
    north: NDArray[np.floating[Any]],
    east: NDArray[np.floating[Any]],
    depth: NDArray[np.floating[Any]],
    ds: Mapping[str, Any],
    ti: int,
    elem_north: NDArray[np.floating[Any]],
    elem_east: NDArray[np.floating[Any]],
    radius_m: float,
) -> _Hour | None:
    """The elements and layers of one model hour (index ``ti`` in ``ds``) near the given track
    positions, or None when no element is within ``radius_m``."""
    tree = cKDTree(np.column_stack([east, north]))
    dist, _ = tree.query(np.column_stack([elem_east, elem_north]), k=1)
    sel = np.flatnonzero(dist <= radius_m)
    if sel.size == 0:
        return None
    all_tri = _arr(ds, "triangles").astype(np.int64)
    # One ring of neighbors (elements sharing a node), so that where the model's cells are
    # kilometers across, a line can still cross a cell or two beyond the nearest ones.
    sel = np.flatnonzero(np.isin(all_tri, np.unique(all_tri[sel])).any(axis=1))
    tri = all_tri[sel]
    local_nodes = np.unique(tri)
    h = _arr(ds, "h").astype(np.float64)
    sig = _arr(ds, "siglay").astype(np.float64)  # (K, node)
    zeta = _arr(ds, "zeta")[ti].astype(np.float64)  # (node,)
    k_count = sig.shape[0]
    # Layer-center elevations at the elements: the mean of their nodes'.
    elev_nodes = sig * (h + np.nan_to_num(zeta)) + np.nan_to_num(zeta)  # (K, node)
    elev = elev_nodes[:, tri].mean(axis=2)  # (K, elements)
    d = depth[np.isfinite(depth)]
    top = -float(d.min()) if d.size else 0.0
    bottom = -float(d.max()) if d.size else 0.0
    # The last center above the shallowest depth through the first center below the deepest.
    above = (elev > top).sum(axis=0)
    reach = (elev >= bottom).sum(axis=0)
    k0 = int(max(int(above.min()) - 1, 0))
    k1 = int(min(int(reach.max()), k_count - 1))
    k1 = max(k1, k0)
    u = _arr(ds, "u")[ti][k0 : k1 + 1][:, sel].T  # (elements, layers)
    v = _arr(ds, "v")[ti][k0 : k1 + 1][:, sel].T
    return _Hour(
        t=t,
        elements=_arr(ds, "element_id").astype(np.int64)[sel],
        nodes=_arr(ds, "node_id").astype(np.int64)[local_nodes],
        k0=k0,
        k1=k1,
        u=quantize(u, 1000.0),
        v=quantize(v, 1000.0),
        zeta=quantize(zeta[local_nodes], 1000.0),
    )


def build_field(
    t_abs: NDArray[np.floating[Any]],
    north: NDArray[np.floating[Any]],
    east: NDArray[np.floating[Any]],
    depth: NDArray[np.floating[Any]],
    origin: Mapping[str, float],
    fetch: VolumeFetch,
    radius_m: float = DEFAULT_RADIUS_M,
) -> tuple[_Mesh, list[_Hour]]:
    """The mesh and per-hour selections for a track, one volume request per UTC day."""
    lat0, lon0 = float(origin["lat"]), float(origin["lon"])
    ok = np.isfinite(t_abs) & np.isfinite(north) & np.isfinite(east)
    t_abs, north, east, depth = t_abs[ok], north[ok], east[ok], depth[ok]
    mesh = _Mesh()
    hours: list[_Hour] = []
    if t_abs.size == 0:
        return mesh, hours
    first = math.floor((float(t_abs.min()) - WINDOW_S) / HOUR_S) + 1
    last = math.ceil((float(t_abs.max()) + WINDOW_S) / HOUR_S) - 1
    seeds: dict[int, list[tuple[float, NDArray[np.intp]]]] = {}
    for k in range(first, last + 1):
        t = k * HOUR_S
        idx = np.flatnonzero(np.abs(t_abs - t) <= WINDOW_S)
        if idx.size:
            seeds.setdefault(int(t // DAY_S), []).append((t, idx))
    for day in sorted(seeds):
        day_seeds = seeds[day]
        idx_all = np.unique(np.concatenate([i for _, i in day_seeds]))
        bbox = _bbox(north[idx_all], east[idx_all], lat0, lon0, radius_m + 5000.0)
        start = day_seeds[0][0]
        count = round((day_seeds[-1][0] - start) / HOUR_S) + 1
        logger.info(f"current field: {_day(start)}, {count} h over {bbox}")
        ds = fetch(bbox, start, count)
        mesh.upstream.append(dict(getattr(ds, "attrs", None) or {}))
        times = _unix(_arr(ds, "time"))
        node_n, node_e = _ne(_arr(ds, "node_lat"), _arr(ds, "node_lon"), lat0, lon0)
        elem_n, elem_e = _ne(_arr(ds, "latc"), _arr(ds, "lonc"), lat0, lon0)
        mesh.add(ds, node_e, node_n)
        for t, idx in day_seeds:
            match = np.flatnonzero(np.abs(times - t) < 1.0)
            if match.size == 0:
                raise ValueError(
                    f"the volume store has no hour {_day(t)} {t % DAY_S / HOUR_S:.0f}h"
                )
            hour = select_hour(
                t, north[idx], east[idx], depth[idx], ds, int(match[0]), elem_n, elem_e, radius_m
            )
            if hour is not None:
                hours.append(hour)
    return mesh, hours


def _pad4(buf: bytearray) -> None:
    buf.extend(b"\0" * (-len(buf) % 4))


def write_field(
    bundle_dir: Path, mesh: _Mesh, hours: list[_Hour], model: str, radius_m: float
) -> dict[str, Any]:
    """Writes ``current_field/`` and returns the ``field.json`` content."""
    out = bundle_dir / DIRNAME
    out.mkdir(exist_ok=True)
    for stale in out.glob("*"):
        stale.unlink()
    node_ids = np.array(sorted(mesh.node_xy), dtype=np.int64)
    elem_ids = np.array(sorted(mesh.tri), dtype=np.int64)
    node_index = {int(n): i for i, n in enumerate(node_ids)}
    elem_index = {int(e): i for i, e in enumerate(elem_ids)}
    k_count = len(next(iter(mesh.node_sig.values()))) if mesh.node_sig else 0
    xyh = np.array([mesh.node_xy[int(n)] for n in node_ids], dtype="<f4").reshape(-1, 3)
    sig = np.array([mesh.node_sig[int(n)] for n in node_ids], dtype="<f4").reshape(-1, k_count)
    tri = np.array(
        [[node_index[n] for n in mesh.tri[int(e)]] for e in elem_ids], dtype="<u4"
    ).reshape(-1, 3)
    mesh_bytes = b"".join(
        [
            xyh[:, 0].tobytes(),
            xyh[:, 1].tobytes(),
            xyh[:, 2].tobytes(),
            sig.tobytes(),
            tri.tobytes(),
        ]
    )
    (out / "mesh.bin").write_bytes(mesh_bytes)
    files = {"mesh.bin": mesh_bytes}

    records: list[dict[str, Any]] = []
    days: dict[str, bytearray] = {}
    for hour in sorted(hours, key=lambda h: h.t):
        name = f"{_day(hour.t)}.bin"
        buf = days.setdefault(name, bytearray())
        offset = len(buf)
        buf += np.array([elem_index[int(e)] for e in hour.elements], dtype="<u4").tobytes()
        buf += np.array([node_index[int(n)] for n in hour.nodes], dtype="<u4").tobytes()
        buf += np.ascontiguousarray(hour.u, dtype="<i2").tobytes()
        buf += np.ascontiguousarray(hour.v, dtype="<i2").tobytes()
        buf += np.ascontiguousarray(hour.zeta, dtype="<i2").tobytes()
        _pad4(buf)
        records.append(
            {
                "t": hour.t,
                "file": name,
                "offset": offset,
                "elements": int(hour.elements.size),
                "nodes": int(hour.nodes.size),
                "k0": hour.k0,
                "k1": hour.k1,
            }
        )
    for name, buf in days.items():
        (out / name).write_bytes(bytes(buf))
        files[name] = bytes(buf)

    meta: dict[str, Any] = {
        "schema": SCHEMA,
        "model": {**MODELS[model], **_upstream(mesh.upstream)},
        "store_schema": STORE_SCHEMA,
        "radius_m": radius_m,
        "window_s": WINDOW_S,
        "layers": k_count,
        "missing_int16": MISSING,
        "units": {"u": "mm/s", "v": "mm/s", "zeta": "mm", "h": "m", "east": "m", "north": "m"},
        "mesh": {"file": "mesh.bin", "nodes": int(node_ids.size), "triangles": int(elem_ids.size)},
        "hours": records,
        "files": [
            {"file": n, "bytes": len(b), "sha256": hashlib.sha256(b).hexdigest()}
            for n, b in files.items()
        ],
    }
    (out / "field.json").write_text(json.dumps(meta, separators=(",", ":")) + "\n")
    return meta


def field_model(meta: Mapping[str, Any]) -> str | None:
    """The model whose volume store serves this bundle's current, or None."""
    cc = find_step(meta.get("pipeline") or [], "current_correction")
    if cc is None or cc.get("status") != "applied":
        return None
    donor = (cc.get("params") or {}).get("donor_used")
    return donor if donor in MODELS else None


def add_current_field(
    bundle_dir: Path, fetch: VolumeFetch, radius_m: float = DEFAULT_RADIUS_M
) -> dict[str, Any] | None:
    """Adds ``current_field/`` to a written bundle and records it in ``track.json``.

    Returns the ``field.json`` content, or None (and leaves the bundle as it was) when the
    bundle has no origin or its current correction did not use a model with a volume store.
    """
    meta, cols = read_bundle(bundle_dir)
    model = field_model(meta)
    if model is None or meta.get("origin") is None:
        logger.info(f"{bundle_dir}: no NECOFS current correction; no current field")
        return None
    t_abs = cols["t"].astype(np.float64) + float(meta["t0"])
    mesh, hours = build_field(
        t_abs,
        cols["north_m"].astype(np.float64),
        cols["east_m"].astype(np.float64),
        cols["depth_m"].astype(np.float64),
        meta["origin"],
        fetch,
        radius_m,
    )
    if not hours:
        logger.info(f"{bundle_dir}: no model elements near the track; no current field")
        return None
    field_meta = write_field(bundle_dir, mesh, hours, model, radius_m)
    meta["current_field"] = {"file": f"{DIRNAME}/field.json", "schema": SCHEMA}
    (bundle_dir / "track.json").write_text(json.dumps(meta, indent=2) + "\n")
    size = sum(f["bytes"] for f in field_meta["files"])
    logger.info(
        f"{bundle_dir}: current field of {len(hours)} hours, "
        f"{field_meta['mesh']['triangles']} elements, {size / 1e6:.2f} MB"
    )
    return field_meta


def forcingkit_fetch(url: str, timeout_s: float = 3 * 3600.0) -> VolumeFetch:
    """A :data:`VolumeFetch` through a forcingkit service (needs forcingkit-client 0.3+)."""
    try:
        from forcingkit_client import Client  # type: ignore[import-not-found]
    except ImportError as e:
        raise ImportError(
            "the current field needs forcingkit-client 0.3+ (Python 3.11+): "
            "pip install 'biologger-sim[currents]'"
        ) from e
    client = Client(url, timeout_s=timeout_s)
    if not hasattr(client, "volume"):
        raise ImportError("the current field needs forcingkit-client 0.3+ (Client.volume)")

    def fetch(bbox: list[float], start: float, hours: int) -> Mapping[str, Any]:
        t = datetime.fromtimestamp(start, tz=timezone.utc).replace(tzinfo=None)
        ds: Mapping[str, Any] = client.volume(bbox, t, hours, variables=["u", "v", "zeta"])
        return ds

    return fetch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m biologger_sim.io.current_field",
        description="Add the ocean model's own current field around the track to track bundles.",
    )
    parser.add_argument("bundles", nargs="+", type=Path, help="bundle directories (track.json)")
    parser.add_argument("--forcingkit-url", required=True)
    parser.add_argument("--radius-m", type=float, default=DEFAULT_RADIUS_M)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    fetch = forcingkit_fetch(args.forcingkit_url)
    for bundle in args.bundles:
        add_current_field(bundle, fetch, args.radius_m)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
