# Copyright (c) 2026 Long Horizon Observatory
# Licensed under the Apache License, Version 2.0. See LICENSE file for details.

"""Tests for the depth Kalman filter's covariance and the INS depth sign convention."""

import numpy as np

from biologger_sim.core.ins import INSSolution
from biologger_sim.functions.kalman_filter import KalmanFilter

FS = 16  # Hz
DT = 1.0 / FS
Q00, Q11, R = 1e-4, 1e-3, 0.01


def _p(kf: KalmanFilter) -> np.ndarray:
    return np.array([[kf.p00, kf.p01], [kf.p01, kf.p11]])


def _reference_step(p: np.ndarray, dt: float, update: bool, q: np.ndarray, r: float) -> np.ndarray:
    """Textbook matrix form of one predict (and optional update) for the covariance."""
    f = np.array([[1.0, dt], [0.0, 1.0]])
    h = np.array([[1.0, 0.0]])
    p = f @ p @ f.T + q
    if update:
        k = p @ h.T / (h @ p @ h.T + r)
        a = np.eye(2) - k @ h
        p = a @ p @ a.T + r * (k @ k.T)
    return np.asarray(p)


def test_covariance_matches_matrix_form_and_stays_psd() -> None:
    """Over 2 h at 16 Hz with 1 Hz depth, P tracks the matrix form and stays PSD."""
    kf = KalmanFilter(process_noise_depth=Q00, process_noise_velocity=Q11, measurement_noise=R)
    q = np.diag([Q00, Q11])
    p_ref = _p(kf)
    rng = np.random.default_rng(0)
    for i in range(2 * 3600 * FS):
        update = i % FS == 0
        kf.predict(DT, float(rng.normal(0.0, 0.1)))
        if update:
            kf.update(float(rng.normal(30.0, 0.1)))
        p_ref = _reference_step(p_ref, DT, update, q, R)
        if i % 97 == 0 or i < 64:
            p = _p(kf)
            np.testing.assert_allclose(p, p_ref, rtol=1e-9, atol=1e-12)
            assert np.linalg.eigvalsh(p).min() >= -1e-12
    p = _p(kf)
    np.testing.assert_allclose(p, p_ref, rtol=1e-9, atol=1e-12)
    assert np.linalg.eigvalsh(p).min() > 0.0


def test_covariance_agrees_with_error_variance_on_synthetic_dive() -> None:
    """Monte Carlo dive whose noise matches the filter's model: P is the error variance.

    The truth descends at a constant 0.05 m/s^2 with process noise Q; the depth sensor adds
    0.1 m white noise at 1 Hz. Across 400 runs the empirical depth and depth-rate error
    variances just after an update must agree with the filter's mean P within 25 %.
    """
    runs, seconds, accel = 400, 60, 0.05
    rng = np.random.default_rng(1)
    err = np.zeros((runs, 2))
    p_end = np.zeros((runs, 2))
    for j in range(runs):
        kf = KalmanFilter(
            process_noise_depth=Q00,
            process_noise_velocity=Q11,
            measurement_noise=R,
            initial_depth=10.0,
        )
        # Truth starts from a draw of the filter's prior, so P is exact from the start.
        x = np.array([10.0, 0.0]) + rng.normal(0.0, np.sqrt([kf.p00, kf.p11]))
        for i in range(seconds * FS):
            x = np.array([x[0] + x[1] * DT + 0.5 * DT**2 * accel, x[1] + DT * accel]) + rng.normal(
                0.0, np.sqrt([Q00, Q11])
            )
            kf.predict(DT, accel)
            if (i + 1) % FS == 0:
                kf.update(float(x[0] + rng.normal(0.0, np.sqrt(R))))
        err[j] = [kf.get_depth() - x[0], kf.get_velocity() - x[1]]
        p_end[j] = [kf.p00, kf.p11]
    ratio = (err**2).mean(axis=0) / p_end.mean(axis=0)
    assert np.all((ratio > 0.75) & (ratio < 1.25)), ratio


def test_downward_acceleration_increases_depth() -> None:
    """accel_world is z-up; a downward push between depth readings must deepen the estimate."""
    ins = INSSolution(sample_rate=FS, biological_constraints=None)
    ins.update(np.zeros(3), 20.0, DT, 0.0)
    for i in range(1, FS + 1):
        out = ins.update(np.array([0.0, 0.0, -0.5]), None, DT, i * DT)
    assert out["depth_kalman_filtered"] > 20.0
    assert out["velocity_estimate"] > 0.0


def test_velocity_estimate_is_positive_down_before_filter_starts() -> None:
    """Without a depth reading the filter is idle; the fallback velocity is still a depth rate."""
    ins = INSSolution(sample_rate=FS, biological_constraints=None)
    for i in range(FS):
        out = ins.update(np.array([0.0, 0.0, 0.5]), None, DT, i * DT)
    assert not out["kalman_initialized"]
    assert out["vertical_velocity"] > 0.0  # z-up integration: rising
    assert out["velocity_estimate"] < 0.0  # depth rate: getting shallower
    assert ins.get_velocity_estimate()[2] < 0.0
