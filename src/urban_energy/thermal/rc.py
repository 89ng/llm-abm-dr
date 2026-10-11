"""Analytic 1R1C update.

C dT/dt = UA (T_out - T) + Q_const       (Q_const constant over the step)
E_kWh   = integral(P_W dt_s) / 3_600_000

For constant inputs the solution is exact; we additionally return the exact
time integral of the envelope heat flow so the energy-balance residual is a
real consistency check rather than an algebraic identity.
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class RcStep:
    t_end_C: float
    envelope_int_J: float  # integral of UA*(T_out - T) over the step


def step_1r1c(
    t_C: float,
    t_out_C: float,
    q_const_W: float,
    ua_W_K: float,
    c_J_K: float,
    dt_s: float,
) -> RcStep:
    """Exact update of the 1R1C state under constant inputs.

    ua_W_K == 0 is the free-storage limit: pure linear integration.
    """
    if dt_s <= 0:
        raise ValueError("dt_s must be positive")
    if c_J_K <= 0:
        raise ValueError("c_J_K must be positive")
    if ua_W_K == 0.0:
        return RcStep(t_end_C=t_C + q_const_W * dt_s / c_J_K, envelope_int_J=0.0)

    a = ua_W_K / c_J_K
    decay = math.exp(-a * dt_s)
    t_inf = t_out_C + q_const_W / ua_W_K
    t_end = t_inf + (t_C - t_inf) * decay
    # exact integral of T over the step
    int_t = t_inf * dt_s + (t_C - t_inf) * (1.0 - decay) / a
    env_int = ua_W_K * t_out_C * dt_s - ua_W_K * int_t
    return RcStep(t_end_C=t_end, envelope_int_J=env_int)


def required_heat_for_target_W(
    t_C: float,
    t_out_C: float,
    q_gains_W: float,
    ua_W_K: float,
    c_J_K: float,
    dt_s: float,
    target_C: float,
) -> float:
    """Constant Q_heat over [0, dt) such that T(dt) == target_C (ideal mode).

    Positive return = heating required; negative = cooling required.
    """
    if ua_W_K == 0.0:
        return (target_C - t_C) * c_J_K / dt_s - q_gains_W
    a = ua_W_K / c_J_K
    decay = math.exp(-a * dt_s)
    t_inf_req = (target_C - t_C * decay) / (1.0 - decay)
    return ua_W_K * (t_inf_req - t_out_C) - q_gains_W


# --- optional 2R2C -----------------------------------------------------------

@dataclass(frozen=True)
class Rc2Step:
    t_air_end_C: float
    t_mass_end_C: float
    envelope_int_J: float  # integral of H_out*(T_out - T_air)


def _mat2_exp_times(
    a11: float, a12: float, a21: float, a22: float,
    v1: float, v2: float, dt: float,
) -> tuple[float, float]:
    """Return exp(A*dt) @ v for the 2x2 matrix [[a11,a12],[a21,a22]].

    Sylvester formula for distinct eigenvalues; degenerate fallback for the
    (practically unreachable) repeated-eigenvalue case.
    """
    tr = a11 + a22
    det = a11 * a22 - a12 * a21
    disc = tr * tr - 4.0 * det
    if disc < 0.0:
        # cannot happen for the physical 2R2C form (symmetrizable, real eigs)
        raise ValueError("2R2C matrix has complex eigenvalues; check params")
    root = math.sqrt(disc)
    l1 = (tr + root) / 2.0
    l2 = (tr - root) / 2.0
    if abs(l1 - l2) < 1e-12:
        e = math.exp(l1 * dt)
        # e^{A t} = e^{l t} (I + t (A - l I))
        w1 = v1 + dt * ((a11 - l1) * v1 + a12 * v2)
        w2 = v2 + dt * (a21 * v1 + (a22 - l1) * v2)
        return e * w1, e * w2
    e1, e2 = math.exp(l1 * dt), math.exp(l2 * dt)
    # e^{A t} = alpha*A + beta*I, alpha=(e1-e2)/(l1-l2),
    # beta=(l1 e2 - l2 e1)/(l1-l2)
    alpha = (e1 - e2) / (l1 - l2)
    beta = (l1 * e2 - l2 * e1) / (l1 - l2)
    r1 = alpha * (a11 * v1 + a12 * v2) + beta * v1
    r2 = alpha * (a21 * v1 + a22 * v2) + beta * v2
    return r1, r2


def step_2r2c(
    t_air_C: float,
    t_mass_C: float,
    t_out_C: float,
    q_conv_W: float,
    q_rad_W: float,
    h_out_W_K: float,
    h_mass_W_K: float,
    c_air_J_K: float,
    c_mass_J_K: float,
    dt_s: float,
) -> Rc2Step:
    """Exact update of the 2R2C state under constant inputs.

        C_air  dT_air/dt  = H_out (T_out - T_air) + H_mass (T_mass - T_air) + Q_conv
        C_mass dT_mass/dt = H_mass (T_air - T_mass) + Q_rad

    dT/dt = A T + b with T = (T_air, T_mass). Solution via the closed-form 2x2
    matrix exponential; envelope integral via the exact antiderivative.
    """
    if dt_s <= 0:
        raise ValueError("dt_s must be positive")
    if c_air_J_K <= 0 or c_mass_J_K <= 0:
        raise ValueError("capacities must be positive")

    a11 = -(h_out_W_K + h_mass_W_K) / c_air_J_K
    a12 = h_mass_W_K / c_air_J_K
    a21 = h_mass_W_K / c_mass_J_K
    a22 = -h_mass_W_K / c_mass_J_K
    b1 = (h_out_W_K * t_out_C + q_conv_W) / c_air_J_K
    b2 = q_rad_W / c_mass_J_K

    # equilibrium: A x + b = 0  ->  det*A_inv solves directly
    det = a11 * a22 - a12 * a21
    if det == 0.0:
        raise ValueError("2R2C singular matrix (h_out and h_mass cannot both be 0)")
    te1 = (-a22 * b1 + a12 * b2) / det
    te2 = (-a11 * b2 + a21 * b1) / det
    d1 = t_air_C - te1
    d2 = t_mass_C - te2
    e1, e2 = _mat2_exp_times(a11, a12, a21, a22, d1, d2, dt_s)
    t_air_end = te1 + e1
    t_mass_end = te2 + e2

    # integral of T_air over the step: te1*dt + ∫ e^{A t} d · dt
    # ∫_0^dt e^{A t} d dt = A^{-1} (e^{A dt} - I) d = A^{-1} (e^{Adt} d - d)
    f1 = e1 - d1
    f2 = e2 - d2
    int_d1 = (a22 * f1 - a12 * f2) / det
    int_t_air = te1 * dt_s + int_d1
    env_int = h_out_W_K * (t_out_C * dt_s - int_t_air)
    return Rc2Step(t_air_end_C=t_air_end, t_mass_end_C=t_mass_end,
                   envelope_int_J=env_int)


def required_heat_2r2c_W(
    t_air_C: float,
    t_mass_C: float,
    t_out_C: float,
    q_gains_conv_W: float,
    q_rad_W: float,
    h_out_W_K: float,
    h_mass_W_K: float,
    c_air_J_K: float,
    c_mass_J_K: float,
    dt_s: float,
    target_air_C: float,
) -> float:
    """Constant convective Q making T_air(dt) == target (ideal mode, 2R2C).

    T_air_end is affine in Q_conv, so evaluate at Q=0 and Q=1 and solve.
    """
    r0 = step_2r2c(t_air_C, t_mass_C, t_out_C, q_gains_conv_W, q_rad_W,
                   h_out_W_K, h_mass_W_K, c_air_J_K, c_mass_J_K, dt_s)
    r1 = step_2r2c(t_air_C, t_mass_C, t_out_C, q_gains_conv_W + 1.0, q_rad_W,
                   h_out_W_K, h_mass_W_K, c_air_J_K, c_mass_J_K, dt_s)
    slope = r1.t_air_end_C - r0.t_air_end_C
    if slope <= 0.0:
        return 0.0
    return (target_air_C - r0.t_air_end_C) / slope
