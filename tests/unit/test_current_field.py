# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Tests for the current-field-v1 bundle asset (the model's own current around the track)."""

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from biologger_sim.core.georef import EARTH_RADIUS_M
from biologger_sim.io import current_field
from biologger_sim.io.current_field import (
    MISSING,
    add_current_field,
    build_field,
    quantize,
    write_field,
)

LAT0, LON0 = 40.0, -70.0
T0 = 1660262400.0  # 2022-08-12 00:00 UTC
K = 4
SIGLAY = np.array([-0.125, -0.375, -0.625, -0.875])
H = 100.0
ZETA = 0.5


def latlon(north: np.ndarray, east: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    lat = LAT0 + np.degrees(north / EARTH_RADIUS_M)
    lon = LON0 + np.degrees(east / (EARTH_RADIUS_M * math.cos(math.radians(LAT0))))
    return lat, lon


def volume(
    bbox: list[float], start: float, hours: int, n: int = 21, step: float = 500.0
) -> dict[str, Any]:
    """A volume-v1 subset: an n x n node grid ``step`` m apart centered on the origin, two
    triangles per cell, K sigma layers; u = 0.1 (k + 1) + 0.001 hour, v = -0.05, in m/s.
    Model ids are offset by 1000 so they differ from the local indices."""
    ax = (np.arange(n) - n // 2) * step
    east, north = np.meshgrid(ax, ax)
    east, north = east.ravel(), north.ravel()
    tris = []
    for r in range(n - 1):
        for c in range(n - 1):
            a, b, d, e = r * n + c, r * n + c + 1, (r + 1) * n + c, (r + 1) * n + c + 1
            tris += [[a, b, e], [a, e, d]]
    tri = np.array(tris)
    lat, lon = latlon(north, east)
    clat, clon = lat[tri].mean(axis=1), lon[tri].mean(axis=1)
    hrs = np.arange(hours)
    u = np.broadcast_to(
        (0.1 * (np.arange(K) + 1))[None, :, None] + 0.001 * hrs[:, None, None],
        (hours, K, len(tri)),
    ).copy()
    v = np.full((hours, K, len(tri)), -0.05)
    return {
        "time": (np.datetime64(int(start), "s") + hrs * np.timedelta64(3600, "s")),
        "node_lat": lat,
        "node_lon": lon,
        "latc": clat,
        "lonc": clon,
        "h": np.full(len(lat), H),
        "siglay": np.repeat(SIGLAY[:, None], len(lat), axis=1),
        "triangles": tri,
        "element_id": np.arange(len(tri)) + 1000,
        "node_id": np.arange(len(lat)) + 1000,
        "u": u,
        "v": v,
        "zeta": np.full((hours, len(lat)), ZETA),
    }


def track(hours: float = 2.0, depth: float = 30.0) -> tuple[np.ndarray, ...]:
    """One sample a minute, 0.2 m/s east from the origin, at a fixed depth."""
    t = T0 + np.arange(0, hours * 3600 + 1, 60.0)
    east = 0.2 * (t - T0)
    return t, np.zeros_like(t), east, np.full_like(t, depth)


def read_hours(out: Path, meta: dict[str, Any]) -> list[dict[str, Any]]:
    """Reads the day files back by the format in the module docstring."""
    hours = []
    for rec in meta["hours"]:
        buf = (out / rec["file"]).read_bytes()
        o = rec["offset"]
        ne, nn, nk = rec["elements"], rec["nodes"], rec["k1"] - rec["k0"] + 1
        assert o % 4 == 0
        el = np.frombuffer(buf, "<u4", ne, o)
        o += 4 * ne
        nodes = np.frombuffer(buf, "<u4", nn, o)
        o += 4 * nn
        u = np.frombuffer(buf, "<i2", ne * nk, o).reshape(ne, nk)
        o += 2 * ne * nk
        v = np.frombuffer(buf, "<i2", ne * nk, o).reshape(ne, nk)
        o += 2 * ne * nk
        zeta = np.frombuffer(buf, "<i2", nn, o)
        hours.append({**rec, "el": el, "nodes": nodes, "u": u, "v": v, "zeta": zeta})
    return hours


def test_quantize_scales_clips_and_marks_missing() -> None:
    q = quantize(np.array([0.1234, -0.0005, np.nan, 99.0, -99.0]), 1000.0)
    assert q.dtype == np.dtype("<i2")
    assert q.tolist() == [123, 0, MISSING, 32767, -32767]


def test_round_trip(tmp_path: Path) -> None:
    t, north, east, depth = track()
    mesh, hours = build_field(t, north, east, depth, {"lat": LAT0, "lon": LON0}, volume, 1000.0)
    meta = write_field(tmp_path, mesh, hours, "necofs", 1000.0)
    out = tmp_path / "current_field"
    assert json.loads((out / "field.json").read_text()) == meta
    assert meta["schema"] == "current-field-v1"
    assert [h["t"] for h in meta["hours"]] == [T0, T0 + 3600, T0 + 7200]

    n_nodes, n_tri = meta["mesh"]["nodes"], meta["mesh"]["triangles"]
    raw = (out / "mesh.bin").read_bytes()
    assert len(raw) == 4 * (3 * n_nodes + n_nodes * K) + 4 * 3 * n_tri
    xe = np.frombuffer(raw, "<f4", n_nodes, 0)
    xn = np.frombuffer(raw, "<f4", n_nodes, 4 * n_nodes)
    h = np.frombuffer(raw, "<f4", n_nodes, 8 * n_nodes)
    sig = np.frombuffer(raw, "<f4", n_nodes * K, 12 * n_nodes).reshape(n_nodes, K)
    tri = np.frombuffer(raw, "<u4", 3 * n_tri, 4 * (3 * n_nodes + n_nodes * K)).reshape(n_tri, 3)
    assert np.allclose(h, H) and np.allclose(sig, SIGLAY)
    assert tri.max() < n_nodes
    # Node positions come back in meters from the origin, to the grid's 500 m step.
    assert np.allclose(np.sort(np.unique(np.round(xe))) % 500, 0)
    assert np.abs(xn).max() <= 10 * 500 + 1

    for rec in read_hours(out, meta):
        # Depth 30 m with h + zeta = 100.5: centers at -12.1, -37.2, ... so layers 0 and 1.
        assert (rec["k0"], rec["k1"]) == (0, 1)
        hour = round((rec["t"] - T0) / 3600)
        assert np.all(rec["u"][:, 0] == round(1000 * (0.1 + 0.001 * hour)))
        assert np.all(rec["u"][:, 1] == round(1000 * (0.2 + 0.001 * hour)))
        assert np.all(rec["v"] == -50) and np.all(rec["zeta"] == 500)
        # The nodes are exactly the vertices of the hour's elements, ascending.
        assert np.array_equal(rec["nodes"], np.unique(tri[rec["el"]]))
        # Every kept element lies within the radius, plus one ring of cells, of the positions.
        cx, cy = xe[tri[rec["el"]]].mean(axis=1), xn[tri[rec["el"]]].mean(axis=1)
        e_hour = 0.2 * np.clip(np.arange(-1800, 1801, 60) + 3600 * hour, 0, 7200)
        d = np.min(np.hypot(cx[:, None] - e_hour[None, :], cy[:, None]), axis=1)
        assert d.max() <= 1000.0 + 2 * 500.0


def test_layers_bracket_a_depth_range(tmp_path: Path) -> None:
    t, north, east, _ = track(hours=1.0)
    depth = np.linspace(5.0, 70.0, t.size)
    _, hours = build_field(t, north, east, depth, {"lat": LAT0, "lon": LON0}, volume, 500.0)
    # Centers at -12.1, -37.2, -62.3, -87.4 m. The first half hour spans 5 to 37.5 m: above the
    # first center down to between the second and third. The second spans 37.5 to 70 m.
    layers = {round((h.t - T0) / 3600): (h.k0, h.k1) for h in hours}
    assert layers == {0: (0, 2), 1: (1, 3)}


def test_one_request_per_day() -> None:
    calls: list[tuple[float, int]] = []

    def fetch(bbox: list[float], start: float, hours: int) -> dict[str, Any]:
        calls.append((start, hours))
        return volume(bbox, start, hours, n=101, step=2000.0)

    t = T0 + 20 * 3600 + np.arange(0, 6 * 3600 + 1, 60.0)
    east = 0.05 * (t - t[0])
    build_field(t, np.zeros_like(t), east, np.full_like(t, 10.0), {"lat": LAT0, "lon": LON0}, fetch)
    assert calls == [(T0 + 20 * 3600, 4), (T0 + 24 * 3600, 3)]


def bundle_meta(donor: str | None, status: str = "applied") -> dict[str, Any]:
    step = {"step": "current_correction", "status": status, "params": {"donor_used": donor}}
    return {"origin": {"lat": LAT0, "lon": LON0}, "t0": T0, "pipeline": [step]}


@pytest.mark.parametrize(
    ("donor", "status"), [("hycom", "applied"), ("doppio", "applied"), ("necofs", "failed")]
)
def test_only_an_applied_necofs_correction_gets_a_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, donor: str, status: str
) -> None:
    (tmp_path / "track.json").write_text(json.dumps(bundle_meta(donor, status)))
    monkeypatch.setattr(current_field, "read_bundle", lambda d: (bundle_meta(donor, status), {}))
    assert add_current_field(tmp_path, volume) is None
    assert not (tmp_path / "current_field").exists()
    assert "current_field" not in json.loads((tmp_path / "track.json").read_text())


def test_add_records_the_field_in_track_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t, north, east, depth = track(hours=1.0)
    cols = {"t": t - T0, "north_m": north, "east_m": east, "depth_m": depth}
    monkeypatch.setattr(current_field, "read_bundle", lambda d: (bundle_meta("necofs"), cols))
    meta = add_current_field(tmp_path, volume, 1000.0)
    assert meta is not None and meta["model"]["source"] == "necofs"
    track_json = json.loads((tmp_path / "track.json").read_text())
    assert track_json["current_field"] == {
        "file": "current_field/field.json",
        "schema": "current-field-v1",
    }
    for f in meta["files"]:
        assert (tmp_path / "current_field" / f["file"]).stat().st_size == f["bytes"]


class _Attrs(dict):  # type: ignore[type-arg]
    """A fake volume response with dataset attributes, as xarray gives them."""

    def __init__(self, data: dict[str, Any], attrs: dict[str, Any]) -> None:
        super().__init__(data)
        self.attrs = attrs


def test_the_field_names_its_upstream_products_and_retrieval_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t, north, east, depth = track(hours=1.0)
    cols = {"t": t - T0, "north_m": north, "east_m": east, "depth_m": depth}
    monkeypatch.setattr(current_field, "read_bundle", lambda d: (bundle_meta("necofs"), cols))

    def fetch(bbox: list[float], start: float, hours: int) -> dict[str, Any]:
        attrs = {
            "upstream_products": ["necofs_history", "necofs_gom7_archive"],
            "upstream_collections": ["necofs_history", "NECOFS_GOM"],
            "upstream_modified_utc": ["2025-08-28T14:09:42+00:00", "2025-12-10T17:43:23+00:00"],
            "upstream_retrieved_utc": ["2026-12-07T14:29:24+00:00", "2026-12-07T14:31:02+00:00"],
        }
        return _Attrs(volume(bbox, start, hours), attrs)

    meta = add_current_field(tmp_path, fetch, 1000.0)
    assert meta is not None
    assert meta["model"]["product"] == ["necofs_history", "necofs_gom7_archive"]
    assert meta["model"]["collection"] == ["necofs_history", "NECOFS_GOM"]
    assert meta["model"]["modified_utc"] == [
        "2025-08-28T14:09:42+00:00",
        "2025-12-10T17:43:23+00:00",
    ]
    assert meta["model"]["retrieved_utc"] == [
        "2026-12-07T14:29:24+00:00",
        "2026-12-07T14:31:02+00:00",
    ]
    # Older stores carry neither: the model keeps only its name and credit.
    plain = add_current_field(tmp_path, volume, 1000.0)
    assert plain is not None and set(plain["model"]) == {"source", "label", "credit"}


def test_upstream_merges_responses_and_reads_json_strings() -> None:
    merged = current_field._upstream(
        [
            {
                "upstream_products": '["necofs_history"]',
                "upstream_retrieved_utc": (
                    '["2026-12-01T00:00:00+00:00", "2026-12-02T00:00:00+00:00"]'
                ),
            },
            {
                "upstream_products": "necofs_gom7_archive",
                "upstream_collections": "NECOFS_GOM",
                "upstream_modified_utc": (
                    '["2025-12-10T17:43:23+00:00", "2025-12-10T17:43:23+00:00"]'
                ),
                "upstream_retrieved_utc": [
                    "2026-11-30T00:00:00+00:00",
                    "2026-12-01T00:00:00+00:00",
                ],
            },
            {},
        ]
    )
    assert merged == {
        "product": ["necofs_history", "necofs_gom7_archive"],
        "collection": ["NECOFS_GOM"],
        "modified_utc": ["2025-12-10T17:43:23+00:00", "2025-12-10T17:43:23+00:00"],
        "retrieved_utc": ["2026-11-30T00:00:00+00:00", "2026-12-02T00:00:00+00:00"],
    }
