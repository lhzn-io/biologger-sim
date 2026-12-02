# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Scene look: the real sun, a matching analytic sky, a water surface and underwater haze.

Once the simulator's georeference arrives, the sun is placed where it stood over the
deployment's start fix at a chosen local solar time on the deployment date (default 09:00).
The sky dome is a Preetham (1999) clear-sky image computed for that sun and written as a
Radiance HDR, so the sky's colour and brightness gradient match the light on the seafloor. The
water surface is a thin refractive interface (index 1.333) that reflects the sky at grazing
angles. Below the surface, distance fog in the deep-water colour stands in for the
attenuation of the water column, with a configurable horizontal visibility.

Array building is plain NumPy; Kit and USD are touched only in ``apply_scene_look`` and
``update_underwater``.
"""

from __future__ import annotations

import math
import os
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np

# Linear sRGB of optically deep water seen from above (matches dem_tiles.WATER_RGB).
WATER_RGB = (0.010, 0.040, 0.115)
WATER_IOR = 1.333
DEFAULT_SOLAR_HOUR = 9.0  # local solar time on the deployment date
NEUTRAL_SUN = (45.0, 135.0)  # elevation, azimuth before a georeference arrives
DEFAULT_TURBIDITY = 2.0  # clear maritime air
# Direct sun against sky light: on level ground 7000 * sin(43 deg) is about 3.4 times the sky
# dome's irradiance at 300, close to a clear morning's direct-to-diffuse ratio.
DEFAULT_SUN_INTENSITY = 7000.0
DEFAULT_SKY_INTENSITY = 300.0
DEFAULT_F_NUMBER = 11.0  # fixed exposure (ISO 100, 1/50 s): shelf mid-tone, sky unclipped
# A soft sphere light that rides with the camera, up and to the right of it, so the side of the
# animal facing the camera is not left in the sun's shadow. Light falls off with the square of
# distance: at a 10 to 20 m chase distance it lights the animal, while the seafloor hundreds of
# meters away gets about a thousandth of that. No shadows. Intensity: look/fillIntensity (0: off).
FILL_LIGHT = "/World/PlayerCam/AnimalFill"
FILL_OFFSET_CM = (400.0, 300.0, 0.0)  # camera frame: right, up, back
FILL_RADIUS_CM = 60.0
FILL_COLOR = (0.80, 0.90, 1.00)  # slightly blue, as water-filtered daylight
DEFAULT_FILL_INTENSITY = 4.0e6
# How RTX (Kit 109) shows our lat-long sky on this Y-up stage. Its lat-long domes are Z-up, so
# the dome is tilted -90 degrees about X; a further -90 degree yaw puts the sky's circumsolar
# peak on the sun light. Calibrated by locating that peak in captures with the sun at azimuths
# 108 and 250 degrees (both within 1 degree). Overridable for recalibration
# (``look/domeTiltXDeg``, ``look/domeYawDeg``, ``look/domeFlipV``).
DOME_FLIP_V = False
DOME_YAW_DEG = -90.0
DOME_TILT_X_DEG = -90.0
LOOK_SETTINGS = "/exts/whoimpg.biologger.subscriber/look"
DEFAULT_VISIBILITY_M = 40.0  # horizontal visibility underwater (about 4.8 / beam attenuation)
DEEP_WATER_M = 150.0  # scene depth below which the surface is out of view (see UnderwaterFog)
# Underwater view colour (see water_color_at_depth): linear RGB of sunlit water just below the
# surface, and the diffuse attenuation Kd per metre for clear oceanic water (Jerlov type I-II
# at about 600, 550 and 470 nm). Blue keeps half its light at 23 m, green at 10 m, red at 2 m.
SURFACE_WATER_RGB = (0.03, 0.20, 0.42)
KD_RGB = (0.35, 0.07, 0.03)
DEPTH_STEP_M = 0.5  # the fog colour is re-set when the camera crosses a step this size
# The underwater colour never drops below the deep-water colour times this (look/deepFloorGain).
# Physically the view is near black below about 100 m; at 0.1 a deep dive rendered as a black
# void above the seafloor. At 2 the colour stops darkening at about 20 m of depth.
DEEP_FLOOR_GAIN = 2.0
SKY_WIDTH = 1024
HORIZON_WHITE = (0.86, 0.93, 1.0)  # white-balance target for the mean horizon (R, G, B ratio)
SKY_MODEL_VERSION = 2  # part of the sky cache name: bump whenever sky_equirect's output changes
# Lower sky hemisphere = deep-water colour times this (seen only through the sea, past the
# DEM): about a Lambertian floor of that colour under the sun and sky, on the dome's scale
BELOW_HORIZON_GAIN = 6.0
SCENE_SCALE = 100.0  # metres -> scene centimetres

SUN_PATH = "/World/SunLight"
DOME_PATH = "/World/EnvironmentLight"
# The sea surface is one open, flat, double-sided sheet at sea level (thin-walled glass), not a
# closed volume. The stage's old water box (50 km wide, smaller than a deployment's DEM) and
# abyss bowl showed as bands and tiles where their faces crossed the view, so both are hidden;
# past the DEM the view goes through the sheet to the sky dome's sea-colored lower half.
WATER_PRIM = "/World/SeaSheet"
WATER_MATERIAL = "/World/Looks/SeaSurface"
SEA_HALF_WIDTH_M = 1_000_000.0  # well past the camera's 100 km far clip in every direction
LEGACY_WATER_PRIMS = ("/World/OceanVolume", "/World/SeaFloor")
SEA_GRID_CELLS = 200  # 10 km quads: keeps ray hits and texture coordinates precise
# Surface detail and light through it (quasisea's recipe): a tiling ripple normal map read
# through the sheet's texture coordinates, and partial opacity on the glass, without which
# the sun's shadow rays stop at the surface and anything just below it renders near black.
RIPPLE_TILE_M = 8.0
RIPPLE_TEXTURE_PX = 512
RIPPLE_MAP_VERSION = 1  # part of the cached file name: bump when ripple_normal_map changes
DEFAULT_SEA_NORMAL_STRENGTH = 1.0  # look/seaNormalStrength
DEFAULT_SEA_OPACITY = 0.35  # look/seaOpacity: fraction of camera rays the surface stops
DEFAULT_SEA_MATERIAL = "pbr"  # look/seaMaterial: "pbr" (glossy, cut out) or "glass"
SEA_SURFACE_RGB = (0.010, 0.040, 0.115)  # the opaque fraction's diffuse: deep-water color
SEA_SPECULAR_LEVEL = 0.5  # OmniPBR's default (about 4% reflectance at normal incidence)
# The detail ripple map's scale relative to the main tile, and its rotation: 0.3756 is not
# near a ratio of small whole numbers, so the two patterns never repeat together nearby
RIPPLE_DETAIL_SCALE = 0.3756
RIPPLE_DETAIL_ROTATE_DEG = 37.0
# Ripple motion: the sea sheet itself is moved, so both maps drift together downwind. 0.6 m/s
# is about the phase speed of 0.25 m waves. Moving the material's texture offsets instead
# (uniform inputs of OmniPBR) 30 times a second hung Kit within minutes, so the material is
# never touched per frame. Driven by wall-clock time, so the sea keeps moving while the
# timeline is paused or scrubbed; skipped while the camera is below the surface.
DEFAULT_SEA_RIPPLE_SPEED = 0.6  # look/seaRippleSpeed, m/s (0: still)
RIPPLE_DRIFT_DIR_DEG = 20.0  # direction of drift, degrees from +X toward +Z
RIPPLE_DRIFT_RESET_M = 50_000.0  # start over past this (about once a day at 0.6 m/s)
RIPPLE_UPDATE_S = 1.0 / 30.0


# --- Sun ---------------------------------------------------------------------------------


def sun_position(lat: float, lon: float, when: datetime) -> tuple[float, float]:
    """Solar elevation and azimuth (degrees; azimuth clockwise from north) at a UTC time.

    NOAA general solar position approximation, good to about half a degree.
    """
    when = when.astimezone(timezone.utc)
    doy = when.timetuple().tm_yday
    hour = when.hour + when.minute / 60 + when.second / 3600
    g = 2 * math.pi / 365 * (doy - 1 + (hour - 12) / 24)
    eqt = 229.18 * (
        0.000075
        + 0.001868 * math.cos(g)
        - 0.032077 * math.sin(g)
        - 0.014615 * math.cos(2 * g)
        - 0.040849 * math.sin(2 * g)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(g)
        + 0.070257 * math.sin(g)
        - 0.006758 * math.cos(2 * g)
        + 0.000907 * math.sin(2 * g)
        - 0.002697 * math.cos(3 * g)
        + 0.00148 * math.sin(3 * g)
    )
    ha = math.radians((hour * 60 + eqt + 4 * lon) / 4 - 180)
    phi = math.radians(lat)
    cos_z = math.sin(phi) * math.sin(decl) + math.cos(phi) * math.cos(decl) * math.cos(ha)
    zen = math.acos(max(-1.0, min(1.0, cos_z)))
    az = math.degrees(
        math.atan2(math.sin(ha), math.cos(ha) * math.sin(phi) - math.tan(decl) * math.cos(phi))
    )
    return 90.0 - math.degrees(zen), (az + 180.0) % 360.0


def solar_time_utc(epoch_s: float, lon: float, solar_hour: float) -> datetime:
    """UTC time of ``solar_hour`` local mean solar time on the local date of ``epoch_s``."""
    local = datetime.fromtimestamp(epoch_s, tz=timezone.utc) + timedelta(hours=lon / 15.0)
    midnight = datetime(local.year, local.month, local.day, tzinfo=timezone.utc)
    return midnight + timedelta(hours=solar_hour - lon / 15.0)


def sun_rotate_xyz(elevation_deg: float, azimuth_deg: float) -> tuple[float, float, float]:
    """``rotateXYZ`` for a DistantLight (shines along its -Z) with this sun, Y-up stage.

    Scene axes: x east, y up, z south.
    """
    return (-elevation_deg, 180.0 - azimuth_deg, 0.0)


def sun_vector(elevation_deg: float, azimuth_deg: float) -> np.ndarray:
    """Unit vector toward the sun in scene axes (x east, y up, z south)."""
    el, az = math.radians(elevation_deg), math.radians(azimuth_deg)
    return np.array([math.cos(el) * math.sin(az), math.sin(el), -math.cos(el) * math.cos(az)])


# --- Sky (Preetham clear-sky model) --------------------------------------------------------

_XYZ_TO_RGB = np.array(
    [[3.2406, -1.5372, -0.4986], [-0.9689, 1.8758, 0.0415], [0.0557, -0.2040, 1.0570]]
)


def _perez(theta: np.ndarray, gamma: np.ndarray, c: tuple[float, ...]) -> np.ndarray:
    a, b, cc, d, e = c
    cos_t = np.maximum(np.cos(theta), 0.01)
    return np.asarray(
        (1 + a * np.exp(b / cos_t)) * (1 + cc * np.exp(d * gamma) + e * np.cos(gamma) ** 2)
    )


def sky_radiance(
    dirs: np.ndarray, sun_el_deg: float, turbidity: float = DEFAULT_TURBIDITY
) -> np.ndarray:
    """Linear sRGB sky radiance (..., 3) for unit view directions (x, y up, z).

    Preetham, Shirley and Smits (1999). Relative units (the zenith luminance in kcd/m2).
    Directions are relative to the sun's azimuth, which the caller rotates out: the sun lies
    in the y-z plane on the -z side, so only its elevation matters here. Below the horizon
    the sky is held at its horizon value.
    """
    t = turbidity
    theta_s = math.radians(90.0 - max(sun_el_deg, 0.5))
    cy = (
        0.1787 * t - 1.4630,
        -0.3554 * t + 0.4275,
        -0.0227 * t + 5.3251,
        0.1206 * t - 2.5771,
        -0.0670 * t + 0.3703,
    )
    cx = (
        -0.0193 * t - 0.2592,
        -0.0665 * t + 0.0008,
        -0.0004 * t + 0.2125,
        -0.0641 * t - 0.8989,
        -0.0033 * t + 0.0452,
    )
    cyy = (
        -0.0167 * t - 0.2608,
        -0.0950 * t + 0.0092,
        -0.0079 * t + 0.2102,
        -0.0441 * t - 1.6537,
        -0.0109 * t + 0.0529,
    )
    chi = (4.0 / 9.0 - t / 120.0) * (math.pi - 2 * theta_s)
    yz = (4.0453 * t - 4.9710) * math.tan(chi) - 0.2155 * t + 2.4192
    th = theta_s
    xz = (
        t * t * (0.00166 * th**3 - 0.00375 * th**2 + 0.00209 * th)
        + t * (-0.02903 * th**3 + 0.06377 * th**2 - 0.03202 * th + 0.00394)
        + (0.11693 * th**3 - 0.21196 * th**2 + 0.06052 * th + 0.25886)
    )
    yyz = (
        t * t * (0.00275 * th**3 - 0.00610 * th**2 + 0.00317 * th)
        + t * (-0.04214 * th**3 + 0.08970 * th**2 - 0.04153 * th + 0.00516)
        + (0.15346 * th**3 - 0.26756 * th**2 + 0.06670 * th + 0.26688)
    )
    d = np.asarray(dirs, dtype=float)
    up = np.clip(d[..., 1], 0.0, 1.0)  # below the horizon: horizon value
    theta = np.arccos(up)
    sun = np.array([0.0, math.cos(th), -math.sin(th)])
    gamma = np.arccos(np.clip(d @ sun, -1.0, 1.0))
    big_y = yz * _perez(theta, gamma, cy) / _perez(np.array(0.0), np.array(th), cy)
    x = xz * _perez(theta, gamma, cx) / _perez(np.array(0.0), np.array(th), cx)
    y = yyz * _perez(theta, gamma, cyy) / _perez(np.array(0.0), np.array(th), cyy)
    xyz = np.stack([x / y * big_y, big_y, (1 - x - y) / y * big_y], axis=-1)
    return np.asarray(np.clip(xyz @ _XYZ_TO_RGB.T, 0.0, None))


def sky_equirect(
    sun_el_deg: float,
    sun_az_deg: float,
    width: int = SKY_WIDTH,
    turbidity: float = DEFAULT_TURBIDITY,
    below_gain: float | None = None,
) -> np.ndarray:
    """Latitude-longitude sky image (height, width, 3), row 0 at the zenith.

    Columns run in longitude phi from -180 to 180 degrees, the compass azimuth each column
    shows (0 north, 90 east; the image centre faces north). Normalised so the zenith is 1.

    With ``below_gain``, the lower hemisphere is the deep-water colour times that gain
    instead of the horizon's value. It is only seen through the sea surface, past the edge of
    the DEM, where it then reads as deep open water; the gain matches it to the seafloor's
    faded edge.
    """
    height = width // 2
    phi = (np.arange(width) + 0.5) / width * 2 * math.pi - math.pi
    lat = math.pi / 2 - (np.arange(height) + 0.5) / height * math.pi
    # Azimuth relative to the sun, so the sun's column maps to sky_radiance's sun on -z.
    lat_g, phi_g = np.meshgrid(lat, phi - math.radians(sun_az_deg), indexing="ij")
    dirs = np.stack(
        [np.cos(lat_g) * np.sin(phi_g), np.sin(lat_g), -np.cos(lat_g) * np.cos(phi_g)], axis=-1
    )
    rgb = sky_radiance(dirs, sun_el_deg, turbidity)
    # White balance: Preetham's chromaticities drift violet near the horizon (red above green),
    # which reads as a lavender band. One gain per channel, as a camera's white balance would
    # apply, makes the mean horizon a pale blue; relative radiances within the sky are unchanged.
    horizon = rgb[int(height * 0.47) : int(height * 0.5)].reshape(-1, 3).mean(axis=0)
    gains = np.asarray(HORIZON_WHITE) / np.maximum(horizon / max(float(horizon[2]), 1e-6), 1e-6)
    rgb = rgb * gains
    zenith = sky_radiance(np.array([0.0, 1.0, 0.0]), sun_el_deg, turbidity) * gains
    rgb = rgb / max(float(zenith.mean()), 1e-6)
    if below_gain is not None:
        rgb[height // 2 :] = np.asarray(WATER_RGB) * below_gain
    return np.asarray(rgb, dtype=np.float32)


def write_hdr(path: str, rgb: np.ndarray) -> None:
    """Writes a float RGB image as an uncompressed Radiance RGBE (.hdr) file."""
    img = np.asarray(rgb, dtype=np.float64)
    h, w, _ = img.shape
    m = img.max(axis=-1)
    e = np.where(m > 1e-32, np.floor(np.log2(np.maximum(m, 1e-32))) + 1, -128)
    scale = np.where(m > 1e-32, 256.0 / np.power(2.0, e), 0.0)
    rgbe = np.zeros((h, w, 4), dtype=np.uint8)
    rgbe[..., :3] = np.clip(img * scale[..., None], 0, 255).astype(np.uint8)
    rgbe[..., 3] = np.clip(e + 128, 0, 255).astype(np.uint8)
    header = f"#?RADIANCE\nFORMAT=32-bit_rle_rgbe\n\n-Y {h} +X {w}\n".encode()
    with open(path, "wb") as f:
        f.write(header + rgbe.tobytes())


def read_hdr_size(path: str) -> tuple[int, int]:
    """(height, width) from a Radiance header; used by tests."""
    with open(path, "rb") as f:
        for line in f:
            if line.startswith(b"-Y"):
                parts = line.split()
                return int(parts[1]), int(parts[3])
    raise ValueError("no resolution line")


# --- Kit / USD -----------------------------------------------------------------------------


def sea_sheet_grid(
    half_width_m: float = SEA_HALF_WIDTH_M, cells: int = SEA_GRID_CELLS
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The sea-level sheet as a ``cells`` x ``cells`` grid of quads, wound so normals point up.

    Returns points (scene cm), face vertex indices (4 per quad) and texture coordinates in
    meters (x, z), which the material scales to the ripple tile. A single 2,000 km quad
    showed streaks and a seam where ray hits and texture coordinates lost float precision.
    """
    n = cells + 1
    axis = np.linspace(-half_width_m, half_width_m, n)
    x, z = np.meshgrid(axis, axis, indexing="ij")  # x varies along the first index
    points = np.stack([x.ravel(), np.zeros(n * n), z.ravel()], axis=1) * SCENE_SCALE
    st = np.stack([x.ravel(), z.ravel()], axis=1)
    i, j = np.meshgrid(np.arange(cells), np.arange(cells), indexing="ij")
    v00 = (i * n + j).ravel()
    # (x, z) -> (x, z+1) -> (x+1, z+1) -> (x+1, z): counterclockwise seen from +Y
    faces = np.stack([v00, v00 + 1, v00 + n + 1, v00 + n], axis=1)
    return points, faces, st


def sea_sheet_points(half_width_m: float = SEA_HALF_WIDTH_M) -> np.ndarray:
    """Corners (scene cm) of the sea-level sheet, wound so its normal points up (+Y)."""
    points, faces, _ = sea_sheet_grid(half_width_m, 1)
    return np.asarray(points[faces[0]], dtype=float)


def ripple_normal_map(
    size: int = RIPPLE_TEXTURE_PX, waves: int = 48, slope_rms: float = 0.12, seed: int = 7
) -> np.ndarray:
    """A tiling tangent-space normal map (uint8 RGB, ``size`` square) of short wind waves.

    A sum of ``waves`` sinusoids with whole-number wave counts across the tile (so the tile
    repeats without a seam), random directions and phases, and amplitude falling off with
    wavenumber. Slopes are scaled to an RMS of ``slope_rms`` (a light breeze).
    """
    rng = np.random.default_rng(seed)
    u = np.arange(size) / size
    gx = np.zeros((size, size))
    gy = np.zeros((size, size))
    uu, vv = np.meshgrid(u, u, indexing="xy")
    for _ in range(waves):
        k = rng.uniform(2.0, 24.0)
        theta = rng.normal(0.0, 0.6)  # mostly along one wind direction
        kx = round(k * math.cos(theta))
        ky = round(k * math.sin(theta))
        if kx == 0 and ky == 0:
            continue
        amp = (kx * kx + ky * ky) ** -0.9
        phase = 2.0 * math.pi * (kx * uu + ky * vv) + rng.uniform(0.0, 2.0 * math.pi)
        c = amp * 2.0 * math.pi * np.cos(phase)
        gx += c * kx
        gy += c * ky
    scale = slope_rms / max(float(np.sqrt(np.mean(gx * gx + gy * gy))), 1e-12)
    nx, ny, nz = -gx * scale, -gy * scale, np.ones_like(gx)
    norm = np.sqrt(nx * nx + ny * ny + nz * nz)
    rgb = np.stack([nx / norm, ny / norm, nz / norm], axis=-1) * 0.5 + 0.5
    return np.clip(np.round(rgb * 255.0), 0, 255).astype(np.uint8)


def write_png(path: str, rgb: np.ndarray) -> None:
    """Writes an 8-bit RGB image as PNG (no imaging library needed)."""
    import struct
    import zlib

    h, w, _ = rgb.shape
    raw = b"".join(b"\x00" + rgb[r].tobytes() for r in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
        f.write(chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 6)))
        f.write(chunk(b"IEND", b""))


def ensure_sea_surface(stage: Any) -> Any:
    """Defines the open sea-surface sheet and hides the stage's old water box and bowl."""
    from pxr import Gf, Sdf, UsdGeom, Vt

    mesh = UsdGeom.Mesh.Define(stage, WATER_PRIM)
    points, faces, st = sea_sheet_grid()
    mesh.GetPointsAttr().Set(Vt.Vec3fArray.FromNumpy(points.astype(np.float32)))
    mesh.GetFaceVertexCountsAttr().Set(Vt.IntArray.FromNumpy(np.full(len(faces), 4, np.int32)))
    mesh.GetFaceVertexIndicesAttr().Set(Vt.IntArray.FromNumpy(faces.ravel().astype(np.int32)))
    mesh.GetNormalsAttr().Set(
        Vt.Vec3fArray.FromNumpy(
            np.tile(np.array([0.0, 1.0, 0.0], dtype=np.float32), (len(points), 1))
        )
    )
    mesh.SetNormalsInterpolation(UsdGeom.Tokens.vertex)
    UsdGeom.PrimvarsAPI(mesh.GetPrim()).CreatePrimvar(
        "st", Sdf.ValueTypeNames.TexCoord2fArray, UsdGeom.Tokens.vertex
    ).Set(Vt.Vec2fArray.FromNumpy(st.astype(np.float32)))
    mesh.GetSubdivisionSchemeAttr().Set(UsdGeom.Tokens.none)
    mesh.CreateDoubleSidedAttr(True)  # the surface also draws from below
    mesh.GetExtentAttr().Set(
        [Gf.Vec3f(*map(float, points.min(0))), Gf.Vec3f(*map(float, points.max(0)))]
    )
    # The sun lights the water column and the seafloor through the surface. With any glass
    # opacity, doNotCastShadows alone did not stop the sheet blocking shadow rays (an animal
    # just below the surface rendered black from above), so the sheet is also hidden from all
    # secondary rays: camera rays still see the surface and its reflection.
    primvars = UsdGeom.PrimvarsAPI(mesh.GetPrim())
    for name in ("doNotCastShadows", "invisibleToSecondaryRays"):
        primvars.CreatePrimvar(name, Sdf.ValueTypeNames.Bool, UsdGeom.Tokens.constant).Set(True)
    for path in LEGACY_WATER_PRIMS:
        prim = stage.GetPrimAtPath(path)
        if prim and prim.IsValid():
            UsdGeom.Imageable(prim).MakeInvisible()
    return mesh.GetPrim()


def apply_scene_look(
    stage: Any,
    settings: Any,
    origin: tuple[float, float] | None,
    start_epoch_s: float | None,
    cache_dir: str,
    log: Any,
    solar_hour: float = DEFAULT_SOLAR_HOUR,
    turbidity: float = DEFAULT_TURBIDITY,
    sun_intensity: float = DEFAULT_SUN_INTENSITY,
    sky_intensity: float = DEFAULT_SKY_INTENSITY,
    f_number: float = DEFAULT_F_NUMBER,
) -> tuple[float, float]:
    """Places the sun, writes and binds the sky, and sets the water surface and tone mapping.

    Without an ``origin`` (no georeference yet) the sun is NEUTRAL_SUN, so the scene has the
    look from startup; it is re-applied with the real sun once the simulator's metadata
    arrives. Returns the sun's (elevation, azimuth) in degrees.
    """
    from pxr import Gf, Sdf, UsdGeom, UsdLux, UsdShade

    if origin is None:
        sun_el, sun_az = NEUTRAL_SUN
        log(
            f"Scene look: neutral sun (elevation {sun_el:.0f}, azimuth {sun_az:.0f}) until a "
            "georeference arrives"
        )
    else:
        when = (
            solar_time_utc(start_epoch_s, origin[1], solar_hour)
            if start_epoch_s is not None
            else datetime.now(timezone.utc)
        )
        sun_el, sun_az = sun_position(origin[0], origin[1], when)
        log(
            f"Scene look: sun at {when:%Y-%m-%d %H:%M} UTC (solar {solar_hour:.1f} h): "
            f"elevation {sun_el:.1f} deg, azimuth {sun_az:.1f} deg"
        )
    sun_el_lit = max(sun_el, 2.0)  # keep a usable light if the chosen time is at night

    sun = stage.GetPrimAtPath(SUN_PATH)
    if sun and sun.IsValid():
        xf = UsdGeom.Xformable(sun)
        xf.ClearXformOpOrder()
        xf.AddRotateXYZOp().Set(Gf.Vec3f(*sun_rotate_xyz(sun_el_lit, sun_az)))
        light = UsdLux.DistantLight(sun)
        light.CreateAngleAttr().Set(0.53)  # the sun's true angular diameter
        light.CreateColorAttr().Set(Gf.Vec3f(1.0, 0.96, 0.90))
        light.CreateIntensityAttr().Set(sun_intensity)
    for name in ("KeyLight", "SkyFill"):
        prim = stage.GetPrimAtPath(f"/World/{name}")
        if prim and prim.IsValid():
            prim.SetActive(False)

    def look_setting(name: str, default: Any) -> Any:
        value = settings.get(f"{LOOK_SETTINGS}/{name}")
        return default if value is None else value

    yaw = float(look_setting("domeYawDeg", DOME_YAW_DEG))
    tilt = float(look_setting("domeTiltXDeg", DOME_TILT_X_DEG))
    flip_v = bool(look_setting("domeFlipV", DOME_FLIP_V))
    below_gain = float(look_setting("belowHorizonGain", BELOW_HORIZON_GAIN))

    os.makedirs(cache_dir, exist_ok=True)
    sky_path = os.path.join(
        cache_dir,
        f"sky_v{SKY_MODEL_VERSION}_el{sun_el_lit:.1f}_az{sun_az:.1f}_t{turbidity:.1f}"
        f"_f{int(flip_v)}_b{below_gain:.2f}.hdr",
    )
    if not os.path.exists(sky_path):
        img = sky_equirect(sun_el_lit, sun_az, turbidity=turbidity, below_gain=below_gain)
        write_hdr(sky_path, img[::-1] if flip_v else img)
    dome = stage.GetPrimAtPath(DOME_PATH)
    if dome and dome.IsValid():
        dome_light = UsdLux.DomeLight(dome)
        dome_light.CreateTextureFileAttr().Set(Sdf.AssetPath(sky_path.replace("\\", "/")))
        dome_light.CreateTextureFormatAttr().Set(UsdLux.Tokens.latlong)
        dome_light.CreateColorAttr().Set(Gf.Vec3f(1.0, 1.0, 1.0))
        dome_light.CreateIntensityAttr().Set(sky_intensity)
        # Lines the sky's glow up with the sun light (see DOME_YAW_DEG).
        dome_xf = UsdGeom.Xformable(dome)
        dome_xf.ClearXformOpOrder()
        dome_xf.AddRotateYOp().Set(yaw)  # applied after the tilt: yaw about the stage's up
        if tilt:
            dome_xf.AddRotateXOp().Set(tilt)
    log(f"Scene look: sky {sky_path}")

    water = ensure_sea_surface(stage)
    if water and water.IsValid():
        material = UsdShade.Material.Define(stage, WATER_MATERIAL)
        shader_path = f"{WATER_MATERIAL}/Shader"
        stage.RemovePrim(shader_path)  # inputs differ between the two materials
        shader = UsdShade.Shader.Define(stage, shader_path)
        shader.CreateImplementationSourceAttr(UsdShade.Tokens.sourceAsset)
        opacity = float(look_setting("seaOpacity", DEFAULT_SEA_OPACITY))
        glass = str(look_setting("seaMaterial", DEFAULT_SEA_MATERIAL)) == "glass"
        if glass:
            # Refracting thin glass. In Kit 109's real-time path tracer anything seen
            # through it is shaded flat and near black (an animal at the surface, seen
            # from above), whatever its opacity, so it is not the default.
            shader.SetSourceAsset(Sdf.AssetPath("OmniGlass_Opacity.mdl"), "mdl")
            shader.SetSourceAssetSubIdentifier("OmniGlass_Opacity", "mdl")
            shader.CreateInput("glass_ior", Sdf.ValueTypeNames.Float).Set(WATER_IOR)
            shader.CreateInput("thin_walled", Sdf.ValueTypeNames.Bool).Set(True)
            shader.CreateInput("glass_color", Sdf.ValueTypeNames.Color3f).Set(
                Gf.Vec3f(0.80, 0.93, 0.95)
            )
            shader.CreateInput("frosting_roughness", Sdf.ValueTypeNames.Float).Set(0.02)
            shader.CreateInput("reflection_color", Sdf.ValueTypeNames.Color3f).Set(
                Gf.Vec3f(1.0, 1.0, 1.0)
            )
            shader.CreateInput("cutout_opacity", Sdf.ValueTypeNames.Float).Set(opacity)
            normal_input = "normal_map_texture"
            shader.CreateInput("normal_map_strength", Sdf.ValueTypeNames.Float).Set(
                float(look_setting("seaNormalStrength", DEFAULT_SEA_NORMAL_STRENGTH))
            )
        else:
            # A glossy, partly cut-out surface: the opaque fraction reflects the sky with
            # Fresnel falloff, and the rest lets camera rays through unbent, so whatever
            # is below is shaded as if seen directly.
            shader.SetSourceAsset(Sdf.AssetPath("OmniPBR.mdl"), "mdl")
            shader.SetSourceAssetSubIdentifier("OmniPBR", "mdl")
            shader.CreateInput("diffuse_color_constant", Sdf.ValueTypeNames.Color3f).Set(
                Gf.Vec3f(*SEA_SURFACE_RGB)
            )
            shader.CreateInput("reflection_roughness_constant", Sdf.ValueTypeNames.Float).Set(0.04)
            shader.CreateInput("metallic_constant", Sdf.ValueTypeNames.Float).Set(0.0)
            shader.CreateInput("specular_level", Sdf.ValueTypeNames.Float).Set(SEA_SPECULAR_LEVEL)
            shader.CreateInput("opacity_constant", Sdf.ValueTypeNames.Float).Set(opacity)
            normal_input = "normalmap_texture"
            shader.CreateInput("bump_factor", Sdf.ValueTypeNames.Float).Set(
                float(look_setting("seaNormalStrength", DEFAULT_SEA_NORMAL_STRENGTH))
            )
        shader.CreateInput("enable_opacity", Sdf.ValueTypeNames.Bool).Set(opacity < 1.0)
        # 0: fractional opacity as is (plain OmniGlass in Kit 109 has no opacity inputs)
        shader.CreateInput("opacity_threshold", Sdf.ValueTypeNames.Float).Set(0.0)
        # Kit's texture loader (UJITSO) drops the host from a \\wsl$ path and cannot read the
        # file there, so the map goes in a local temporary folder instead of cache_dir
        ripple_dir = os.path.join(tempfile.gettempdir(), "whoimpg-biologger")
        os.makedirs(ripple_dir, exist_ok=True)
        ripple_path = os.path.join(
            ripple_dir, f"ripples_v{RIPPLE_MAP_VERSION}_{RIPPLE_TEXTURE_PX}.png"
        )
        if not os.path.exists(ripple_path):
            write_png(ripple_path, ripple_normal_map())
        tex = shader.CreateInput(normal_input, Sdf.ValueTypeNames.Asset)
        tex.Set(Sdf.AssetPath(ripple_path.replace("\\", "/")))
        tex.GetAttr().SetMetadata("colorSpace", "raw")
        shader.CreateInput("project_uvw", Sdf.ValueTypeNames.Bool).Set(False)
        s = 1.0 / RIPPLE_TILE_M
        shader.CreateInput("texture_scale", Sdf.ValueTypeNames.Float2).Set(Gf.Vec2f(s, s))
        if not glass:
            # A second ripple map (different waves) at a scale and angle that never line up
            # with the first, so the 8 m tile does not read as a repeating pattern
            detail_path = os.path.join(
                ripple_dir, f"ripples_detail_v{RIPPLE_MAP_VERSION}_{RIPPLE_TEXTURE_PX}.png"
            )
            if not os.path.exists(detail_path):
                write_png(detail_path, ripple_normal_map(seed=23, slope_rms=0.08))
            dtex = shader.CreateInput("detail_normalmap_texture", Sdf.ValueTypeNames.Asset)
            dtex.Set(Sdf.AssetPath(detail_path.replace("\\", "/")))
            dtex.GetAttr().SetMetadata("colorSpace", "raw")
            shader.CreateInput("detail_bump_factor", Sdf.ValueTypeNames.Float).Set(
                float(look_setting("seaNormalStrength", DEFAULT_SEA_NORMAL_STRENGTH))
            )
            d = RIPPLE_DETAIL_SCALE
            shader.CreateInput("detail_texture_scale", Sdf.ValueTypeNames.Float2).Set(
                Gf.Vec2f(d, d)
            )
            shader.CreateInput("detail_texture_rotate", Sdf.ValueTypeNames.Float).Set(
                RIPPLE_DETAIL_ROTATE_DEG
            )
        out = shader.CreateOutput("out", Sdf.ValueTypeNames.Token)
        material.CreateSurfaceOutput("mdl").ConnectToSource(out)
        material.CreateVolumeOutput("mdl").ConnectToSource(out)
        UsdShade.MaterialBindingAPI.Apply(water).Bind(material)

    ensure_fill_light(stage, float(look_setting("fillIntensity", DEFAULT_FILL_INTENSITY)))

    # Partial opacity on the sea surface is a fraction of rays, not an on/off cutout
    settings.set("/rtx/raytracing/fractionalCutoutOpacity", True)

    # Filmic tone mapping at a fixed exposure, so the image does not drift as the camera moves.
    settings.set("/rtx/post/tonemap/op", 6)  # ACES
    settings.set("/rtx/post/tonemap/fNumber", f_number)
    hold_fixed_exposure(settings)
    return sun_el, sun_az


def ripple_drift_offset(
    t_s: float, speed_m_s: float = DEFAULT_SEA_RIPPLE_SPEED
) -> tuple[float, float]:
    """Horizontal offset (x, z) in scene cm of the sea sheet at ``t_s`` seconds of drift,
    restarting every RIPPLE_DRIFT_RESET_M so the sheet never strays far from the scene."""
    d = (speed_m_s * t_s) % RIPPLE_DRIFT_RESET_M if speed_m_s > 0.0 else 0.0
    a = math.radians(RIPPLE_DRIFT_DIR_DEG)
    return d * math.cos(a) * SCENE_SCALE, d * math.sin(a) * SCENE_SCALE


class RippleDrift:
    """Slides the sea sheet (and so its ripples) every RIPPLE_UPDATE_S while the camera is
    above the surface (see ripple_drift_offset). Only the sheet's transform changes."""

    def __init__(self) -> None:
        self.speed_m_s = DEFAULT_SEA_RIPPLE_SPEED
        self._last = -1.0e9
        self._op: Any = None

    def update(self, stage: Any, now_s: float, camera_y_cm: float) -> None:
        if self.speed_m_s <= 0.0 or camera_y_cm < 0.0 or now_s - self._last < RIPPLE_UPDATE_S:
            return
        self._last = now_s
        from pxr import Gf, UsdGeom

        if self._op is None or not self._op.GetAttr().IsValid():
            prim = stage.GetPrimAtPath(WATER_PRIM)
            if not prim or not prim.IsValid():
                return
            xf = UsdGeom.Xformable(prim)
            ops = [op for op in xf.GetOrderedXformOps() if op.GetOpName() == "xformOp:translate"]
            self._op = ops[0] if ops else xf.AddTranslateOp()
        x, z = ripple_drift_offset(now_s, self.speed_m_s)
        self._op.Set(Gf.Vec3d(x, 0.0, z))


def ensure_fill_light(stage: Any, intensity: float) -> Any:
    """Creates or updates the camera-mounted fill light (see FILL_LIGHT); None without a camera."""
    from pxr import Gf, UsdGeom, UsdLux

    camera = stage.GetPrimAtPath(FILL_LIGHT.rsplit("/", 1)[0])
    if not camera or not camera.IsValid():
        return None
    light = UsdLux.SphereLight.Define(stage, FILL_LIGHT)
    xf = UsdGeom.Xformable(light)
    xf.ClearXformOpOrder()
    xf.AddTranslateOp().Set(Gf.Vec3d(*FILL_OFFSET_CM))
    light.CreateRadiusAttr().Set(FILL_RADIUS_CM)
    light.CreateColorAttr().Set(Gf.Vec3f(*FILL_COLOR))
    light.CreateIntensityAttr().Set(max(intensity, 0.0))
    UsdLux.ShadowAPI.Apply(light.GetPrim()).CreateShadowEnableAttr().Set(False)
    imageable = UsdGeom.Imageable(light)
    if intensity > 0.0:
        imageable.MakeVisible()
    else:
        imageable.MakeInvisible()
    return light.GetPrim()


AUTO_EXPOSURE = "/rtx/post/tonemap/autoExposure/enabled"


def hold_fixed_exposure(settings: Any) -> None:
    """Keeps auto-exposure off; the app's startup code turns it back on after a stage opens."""
    if settings.get(AUTO_EXPOSURE):
        settings.set(AUTO_EXPOSURE, False)
    if settings.get("/rtx/post/histogram/enabled"):
        settings.set("/rtx/post/histogram/enabled", False)


def set_water_reflection(stage: Any, on: bool) -> None:
    """Turns the water surface's reflection on (above water) or off (below it).

    From below, the surface mirrors the scene outside Snell's window (total internal
    reflection). In real water that reflected light has crossed hundreds of metres of water
    and is absorbed to the deep-water colour, but the renderer's fog only acts on direct
    view distance, so the mirrored seafloor would show at full brightness. Without the
    reflection the surface shows the sky overhead, fading into the fog toward the horizon.
    """
    from pxr import Gf, UsdShade

    prim = stage.GetPrimAtPath(f"{WATER_MATERIAL}/Shader")
    if not prim or not prim.IsValid():
        return
    shader = UsdShade.Shader(prim)
    if prim.GetAttribute("inputs:reflection_color").IsValid():  # glass
        value = Gf.Vec3f(1.0, 1.0, 1.0) if on else Gf.Vec3f(0.0, 0.0, 0.0)
        shader.GetInput("reflection_color").Set(value)
    elif prim.GetAttribute("inputs:specular_level").IsValid():  # OmniPBR
        shader.GetInput("specular_level").Set(SEA_SPECULAR_LEVEL if on else 0.0)


def water_color_at_depth(
    depth_m: float, floor_gain: float = DEEP_FLOOR_GAIN
) -> tuple[float, float, float]:
    """Linear RGB of the water seen horizontally at ``depth_m``: daylight falling off with depth.

    The near-surface colour times exp(-Kd * depth) per channel, so red goes first and the view
    turns blue, then dark. Floored at the deep-water colour times ``floor_gain``, so a deep
    dive stays readable instead of black.
    """
    d = max(0.0, depth_m)
    return tuple(  # type: ignore[return-value]
        max(s * math.exp(-k * d), floor_gain * w)
        for s, k, w in zip(SURFACE_WATER_RGB, KD_RGB, WATER_RGB, strict=True)
    )


class UnderwaterFog:
    """Turns distance fog on while the camera is below the surface, coloured for its depth.

    ``on_change(under)`` runs on each crossing, for effects tied to it (the surface reflection).

    Deeper than ``DEEP_WATER_M`` the camera is past any view of the surface, and
    ``on_deep(deep)`` runs (the extension hides the sea-surface sheet, through which the sun
    would otherwise show as a disk kilometers down);
    the background is then the deep-water colour instead of the sky.
    """

    def __init__(
        self,
        settings: Any,
        visibility_m: float = DEFAULT_VISIBILITY_M,
        on_change: Any = None,
        on_deep: Any = None,
    ) -> None:
        self._settings = settings
        self.visibility_m = visibility_m
        self.floor_gain = DEEP_FLOOR_GAIN
        self._on_change = on_change
        self._on_deep = on_deep
        self._under: bool | None = None
        self._deep: bool | None = None
        self._color_step: int | None = None

    def reset(self) -> None:
        """Forgets the last state, so the next update re-applies (after the look is re-applied)."""
        self._under = None
        self._deep = None
        self._color_step = None

    def update(self, camera_y_cm: float, vexag: float = 1.0) -> None:
        """``vexag`` is the scene's vertical exaggeration; true depth is scene depth over it."""
        deep = camera_y_cm < -DEEP_WATER_M * SCENE_SCALE
        if deep != self._deep:
            self._deep = deep
            if self._on_deep is not None:
                self._on_deep(deep)
            self._settings.set("/rtx/background/source/type", 1 if deep else 0)  # 1: colour
        under = camera_y_cm < 0.0
        if under != self._under:
            self._under = under
            self._color_step = None
            if self._on_change is not None:
                self._on_change(under)
            self._settings.set("/rtx/fog/enabled", under)
            if under:
                self._settings.set("/rtx/fog/fogStartDist", 0.0)
                self._settings.set("/rtx/fog/fogEndDist", self.visibility_m * SCENE_SCALE)
        if not under:
            return
        # The water's colour follows the camera depth, in DEPTH_STEP_M steps
        depth_m = -camera_y_cm / (SCENE_SCALE * max(vexag, 1e-6))
        step = int(depth_m // DEPTH_STEP_M)
        if step == self._color_step:
            return
        self._color_step = step
        rgb = list(water_color_at_depth(step * DEPTH_STEP_M, self.floor_gain))
        self._settings.set("/rtx/fog/fogColor", rgb)
        self._settings.set("/rtx/background/source/color", rgb)
