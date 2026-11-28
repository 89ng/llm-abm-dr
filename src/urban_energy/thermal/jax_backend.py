"""Batched JAX backend for the shared thermal physics (P12).

Same external semantics as the CPU reference ``ThermalBackend``: identical
``state`` / ``weather`` / ``behavior`` / ``validated_controls`` inputs produce
a ``StepResult`` with the same structure; numerics differ only by float32 vs
float64 precision (acceptance: |dT| <= 0.01 C and relative energy difference
<= 1e-3 on cases away from switching thresholds; threshold-adjacent event
timing is tested separately).

Structure
---------
* control application and gain computation run on the host with the *same*
  functions as the CPU backend (``_apply_controls``, ``household_gains``,
  ``_ideal_demand``, WCC supply curve), so semantics cannot drift;
* the state-dependent substep loop is an xp-agnostic vectorized kernel:
  ``_core_substep`` works on both ``numpy`` (vectorized-CPU comparison) and
  ``jax.numpy`` (``jax.lax.scan`` + ``jax.jit`` path);
* batching is over [replicates, households]; shared-building capacity is
  allocated by a deterministic proportional rule inside the scan body;
* JAX float32 by default; device + versions are recorded in
  ``StepResult.fixture_calculation``.
* Split-gain/loss 2R2C and reversible WCC step through the reference backend
  for extended-precision integration and substep cooling dispatch.

No ``associative_scan`` fast path is used: it is only admissible when the
whole interval's affine coefficients are known in advance (pure replay with
no state-dependent feedback), which is not the general contract here.
"""
from __future__ import annotations

import math
import time
from typing import Any, NamedTuple, Sequence

import numpy as np

from ..contracts.behavior_frame import BehaviorFrame
from ..contracts.decisions import ValidatedControls
from ..contracts.enums import EquipmentMode, ThermalModel
from ..contracts.step_result import StepResult
from ..parameters.thermal.models import C_WATER_J_KG_K, ThermalParameterSet
from . import gains as gains_mod
from .backend import (
    ThermalBackend,
    WeatherSlice,
    _IntervalAccum,
)
from .state import BackendState
from .ventilation import ExtraVentilationSchedule

try:  # pragma: no cover - import guard exercised indirectly
    import jax
    import jax.numpy as jnp

    _HAS_JAX = True
except ImportError:  # pragma: no cover
    jax = None
    jnp = None
    _HAS_JAX = False

JAX_NOTE = (
    "jax_batch_backend;kernel=xp_shared;scan=lax.scan;no_associative_scan"
)


def _require_jax() -> None:
    if not _HAS_JAX:
        raise ImportError(
            "jax is required for JaxThermalBackend (install jax[cpu]); "
            "the CPU reference ThermalBackend needs no jax"
        )


class _HouseholdArrays(NamedTuple):
    """Flat per-household constants (index order = sorted household ids)."""

    ids: list[str]
    mode: np.ndarray  # int32: 0 ideal 1 fixed 2 prop 3 hyst
    is_2r2c: np.ndarray
    c_J_K: np.ndarray
    ua_W_K: np.ndarray
    heating_cap_W: np.ndarray  # np.inf when undeclared
    # terminals / emitter
    fixed_u: np.ndarray
    band_K: np.ndarray
    close_offset_K: np.ndarray
    fb_alpha: np.ndarray
    fb_ref_C: np.ndarray
    half_band_K: np.ndarray
    latch_rule: np.ndarray  # 0 reeval 1 open 2 closed 3 hold
    hyst_open_u: np.ndarray
    manual_override: np.ndarray
    max_flow: np.ndarray
    ua_emit: np.ndarray
    # building coupling
    bidx: np.ndarray  # int32, -1 = no shared capped building
    member: np.ndarray  # [B, N] 0/1
    shared_en: np.ndarray  # [B] bool
    bcap: np.ndarray  # [B] inf allowed
    # 2R2C (zeros for 1R1C households)
    c_air: np.ndarray
    c_mass: np.ndarray
    h_out: np.ndarray
    h_mass: np.ndarray
    conv_f: np.ndarray
    heat_f: np.ndarray
    a11: np.ndarray
    a12: np.ndarray
    a21: np.ndarray
    a22: np.ndarray
    lam1: np.ndarray
    lam2: np.ndarray
    ai11: np.ndarray
    ai12: np.ndarray
    ai21: np.ndarray
    ai22: np.ndarray


_MODE_INT = {
    EquipmentMode.IDEAL_ROOM_TRACKING: 0,
    EquipmentMode.WCC_FIXED_TERMINAL: 1,
    EquipmentMode.WCC_PROPORTIONAL_TERMINAL: 2,
    EquipmentMode.WCC_HYSTERESIS_TERMINAL: 3,
}
_LATCH_RULE_INT = {"reevaluate": 0, "reset_to_open": 1, "reset_to_closed": 2, "hold": 3}
# Only the outdoor heat-loss coefficient and its derived RC matrix can vary
# with the ventilation schedule. All equipment, building and mass arrays
# remain shared between replicates.
_VENTILATION_ARRAY_KEYS = (
    "ua_W_K", "h_out", "a11", "lam1", "lam2", "ai11", "ai12", "ai21", "ai22",
)


def _build_household_arrays(params: ThermalParameterSet) -> _HouseholdArrays:
    ids = sorted(params.households)
    n = len(ids)
    f = lambda vals: np.asarray(vals, dtype=np.float64)
    b = lambda vals: np.asarray(vals, dtype=bool)

    # building map: only shared+capped buildings take part in allocation
    shared_bids = sorted(
        bid for bid, bd in params.buildings.items()
        if bd.shared_heating_enabled and bd.heating_capacity_W is not None
    )
    b_index = {bid: i for i, bid in enumerate(shared_bids)}
    member = np.zeros((len(shared_bids), n))
    bcap = np.full(len(shared_bids), np.inf)
    shared_en = np.zeros(len(shared_bids), dtype=bool)
    bidx = np.full(n, -1, dtype=np.int32)
    for bid in shared_bids:
        bd = params.buildings[bid]
        bcap[b_index[bid]] = bd.heating_capacity_W
        shared_en[b_index[bid]] = True
    for j, hid in enumerate(ids):
        hp = params.households[hid]
        if hp.building_id in b_index:
            bidx[j] = b_index[hp.building_id]
            member[b_index[hp.building_id], j] = 1.0

    def arr(key, default=0.0):
        return f([key(hp) for hp in (params.households[i] for i in ids)])

    r2_rows = []
    for hid in ids:
        r2 = params.households[hid].r2c2
        if r2 is None:
            r2_rows.append((0.0,) * 18)
            continue
        ca, cm, ho, hm = r2.c_air_J_K, r2.c_mass_J_K, r2.h_out_W_K, r2.h_mass_W_K
        a11 = -(ho + hm) / ca
        a12 = hm / ca
        a21 = hm / cm
        a22 = -hm / cm
        det = a11 * a22 - a12 * a21
        if det == 0.0:
            raise ValueError(
                f"{hid}: 2R2C singular matrix (h_out and h_mass cannot both be 0)"
            )
        tr = a11 + a22
        disc = math.sqrt(max(0.0, tr * tr - 4.0 * det))
        lam1 = (tr + disc) / 2.0
        lam2 = (tr - disc) / 2.0
        ai11 = a22 / det
        ai12 = -a12 / det
        ai21 = -a21 / det
        ai22 = a11 / det
        r2_rows.append(
            (ca, cm, ho, hm, r2.gains_conv_fraction, r2.heat_conv_fraction,
             a11, a12, a21, a22, lam1, lam2, ai11, ai12, ai21, ai22,
             0.0, 0.0)
        )
    r2m = np.asarray(r2_rows, dtype=np.float64)  # [N,18]

    return _HouseholdArrays(
        ids=ids,
        mode=np.asarray(
            [_MODE_INT[params.households[i].equipment_mode] for i in ids],
            dtype=np.int32,
        ),
        # the run's thermal model order is global, like the CPU backend
        is_2r2c=b([
            params.thermal_model == ThermalModel.RC_2R2C for _ in ids
        ]),
        c_J_K=arr(lambda hp: hp.c_J_K),
        ua_W_K=arr(lambda hp: hp.ua_W_K),
        heating_cap_W=arr(
            lambda hp: np.inf if hp.heating_capacity_W is None else hp.heating_capacity_W
        ),
        fixed_u=arr(lambda hp: hp.emitter.fixed_opening if hp.emitter else 0.0),
        band_K=arr(lambda hp: hp.terminal.proportional_band_K),
        close_offset_K=arr(lambda hp: hp.terminal.close_offset_K),
        fb_alpha=arr(lambda hp: hp.terminal.room_feedback_alpha),
        fb_ref_C=arr(lambda hp: hp.terminal.feedback_reference_C),
        half_band_K=arr(lambda hp: hp.terminal.half_band_K),
        latch_rule=np.asarray(
            [_LATCH_RULE_INT[params.households[i].terminal.on_target_change.value]
             for i in ids],
            dtype=np.int32,
        ),
        hyst_open_u=arr(
            lambda hp: hp.emitter.hysteresis_open_opening if hp.emitter else 1.0
        ),
        manual_override=b(
            [params.households[i].terminal.manual_terminal_override for i in ids]
        ),
        max_flow=arr(lambda hp: hp.emitter.max_flow_kg_s if hp.emitter else 0.0),
        ua_emit=arr(lambda hp: hp.emitter.ua_emitter_W_K if hp.emitter else 0.0),
        bidx=bidx,
        member=member,
        shared_en=shared_en,
        bcap=bcap,
        c_air=f(r2m[:, 0]), c_mass=f(r2m[:, 1]), h_out=f(r2m[:, 2]),
        h_mass=f(r2m[:, 3]), conv_f=f(r2m[:, 4]), heat_f=f(r2m[:, 5]),
        a11=f(r2m[:, 6]), a12=f(r2m[:, 7]), a21=f(r2m[:, 8]), a22=f(r2m[:, 9]),
        lam1=f(r2m[:, 10]), lam2=f(r2m[:, 11]),
        ai11=f(r2m[:, 12]), ai12=f(r2m[:, 13]), ai21=f(r2m[:, 14]), ai22=f(r2m[:, 15]),
    )


def _exp2x2_entries(xp, p: _HouseholdArrays, ds: float):
    """e^{A ds} entries for the 2R2C households (degenerate-safe)."""
    l1, l2 = p.lam1, p.lam2
    e1, e2 = xp.exp(l1 * ds), xp.exp(l2 * ds)
    dl = l1 - l2
    same = xp.abs(dl) < 1e-12
    dl_safe = xp.where(same, 1.0, dl)
    alpha = xp.where(same, ds * e1, (e1 - e2) / dl_safe)
    beta = xp.where(same, e1 * (1.0 - l1 * ds), (l1 * e2 - l2 * e1) / dl_safe)
    e11 = alpha * p.a11 + beta
    e12 = alpha * p.a12
    e21 = alpha * p.a21
    e22 = alpha * p.a22 + beta
    return e11, e12, e21, e22


def _core_substep(
    xp,
    carry: dict,
    p: _HouseholdArrays,
    const: dict,
):
    """One physics substep over the [R, N] batch (xp = np or jnp)."""
    T = carry["T"]
    M = carry["M"]
    latch = carry["latch"]
    i = carry["i"]
    ds = const["ds"]
    t_out = const["t_out"]
    mode = p.mode

    # --- hysteresis latch update (at substep-start temperature) ---
    # With no room target the CPU keeps the previous latch and opening 0.
    has_target = const["has_target"] > 0
    low = const["target"] - p.half_band_K
    high = const["target"] + p.half_band_K
    latch_band = xp.where(T <= low, 1.0, xp.where(T >= high, 0.0, latch))
    is_hyst = mode == 3
    changed_first = (i == 0) & (const["target_changed"] > 0) & is_hyst
    rule = p.latch_rule
    latch_new = xp.where(
        changed_first & (rule == 1), 1.0,
        xp.where(
            changed_first & (rule == 2), 0.0,
            xp.where(changed_first & (rule == 3), latch, latch_band),
        ),
    )
    latch = xp.where(is_hyst & has_target, latch_new, latch)

    # --- terminal openings (manual override wins, like the CPU path) ---
    # T_eff = T_ref + alpha*(T - T_ref); alpha == 1 selects the original
    # room-air operand directly so the extra rounding cannot alter the
    # legacy trajectory. T_eff only drives u; the emitter below keeps T.
    t_eff = xp.where(
        p.fb_alpha >= 1.0, T, p.fb_ref_C + p.fb_alpha * (T - p.fb_ref_C)
    )
    u_prop = xp.clip(
        (const["target"] + p.close_offset_K - t_eff) / p.band_K, 0.0, 1.0
    )
    u = xp.where(
        mode == 1, p.fixed_u,
        xp.where(
            has_target,
            xp.where(mode == 2, u_prop, latch * p.hyst_open_u),
            0.0,
        ),
    )
    u = xp.where(const["has_manual"] > 0, const["manual_u"], u)
    u = xp.where(is_hyst | (mode == 2) | (mode == 1), u, 0.0)  # ideal: no u

    # --- emitter demand (WCC modes) ---
    m_dot = u * p.max_flow
    mc = m_dot * C_WATER_J_KG_K
    mc_safe = xp.where(mc > 1e-9, mc, 1.0)
    h_eff = xp.where(mc > 1e-9, mc * (1.0 - xp.exp(-p.ua_emit / mc_safe)), 0.0)
    q_emit = const["wcc_active"] * xp.maximum(0.0, h_eff * (const["t_supply"] - T))
    q_req = xp.where(mode == 0, const["q_heat_const"], q_emit)

    # --- shared building capacity allocation (deterministic proportional) ---
    if p.member.shape[0] > 0:
        totals = xp.einsum("bn,rn->rb", p.member, q_req)  # [R, B]
        need = (totals > p.bcap) & p.shared_en
        f_b = xp.where(
            need & (p.bcap > 0.0), p.bcap / xp.maximum(totals, 1e-12),
            xp.where(need & (p.bcap <= 0.0), 0.0, 1.0),
        )
        bidx_clip = xp.clip(p.bidx, 0, p.member.shape[0] - 1)
        scale = xp.where(p.bidx >= 0, f_b[:, bidx_clip], 1.0)
    else:
        scale = xp.ones_like(q_req)
    capped_b = (p.bidx >= 0) & (scale < 1.0)
    q = q_req * scale
    over_cap = q > p.heating_cap_W
    q = xp.minimum(q, p.heating_cap_W)
    capped = carry["capped"] | capped_b | over_cap

    q_cool = xp.where(mode == 0, const["q_cool_const"], 0.0)

    # --- RC advance: 1R1C and 2R2C branches, selected per household ---
    q_const = const["gains"] + q - q_cool
    decay = const["decay"]
    ua_safe = xp.where(p.ua_W_K > 0.0, p.ua_W_K, 1.0)
    t_inf = t_out + q_const / ua_safe
    t_end_1 = xp.where(
        p.ua_W_K > 0.0, t_inf + (T - t_inf) * decay, T + q_const * ds / p.c_J_K
    )
    a_safe = xp.where(p.ua_W_K > 0.0, p.ua_W_K / p.c_J_K, 1.0)
    int_t = t_inf * ds + (T - t_inf) * (1.0 - decay) / a_safe
    env1 = xp.where(p.ua_W_K > 0.0, p.ua_W_K * (t_out * ds - int_t), 0.0)

    qnet = q - q_cool
    q_conv = const["gains"] * p.conv_f + qnet * p.heat_f
    q_rad = const["gains"] * (1.0 - p.conv_f) + qnet * (1.0 - p.heat_f)
    # denominators are zero on 1R1C lanes; the results are masked out by
    # `is_2r2c` below, so guard only to keep the arithmetic finite
    c_air_safe = xp.where(p.c_air > 0.0, p.c_air, 1.0)
    c_mass_safe = xp.where(p.c_mass > 0.0, p.c_mass, 1.0)
    b1 = (p.h_out * t_out + q_conv) / c_air_safe
    b2 = q_rad / c_mass_safe
    te1 = -(p.ai11 * b1 + p.ai12 * b2)
    te2 = -(p.ai21 * b1 + p.ai22 * b2)
    d1, d2 = T - te1, M - te2
    e11, e12, e21, e22 = const["e2"]
    xd1 = e11 * d1 + e12 * d2
    xd2 = e21 * d1 + e22 * d2
    t_air2 = te1 + xd1
    t_mass2 = te2 + xd2
    int_t_air = te1 * ds + p.ai11 * (xd1 - d1) + p.ai12 * (xd2 - d2)
    env2 = p.h_out * (t_out * ds - int_t_air)

    is2 = p.is_2r2c
    T_new = xp.where(is2, t_air2, t_end_1)
    M_new = xp.where(is2, t_mass2, M)
    env_int = xp.where(is2, env2, env1)

    # --- diagnostics at the last substep (carry overwritten each step) ---
    # CPU semantics: supply_req/ret are 0.0 when heating is inactive;
    # last_supply_C is recorded only while active; opening every substep.
    active = const["wcc_active"] > 0
    t_return = xp.where(
        m_dot > 0.0, const["t_supply"] - q / mc_safe, const["t_supply"]
    )
    is_wcc = mode > 0
    new_carry = {
        "T": T_new,
        "M": M_new,
        "latch": latch,
        "heat_J": carry["heat_J"] + q * ds,
        "cool_J": carry["cool_J"] + q_cool * ds,
        "env_J": carry["env_J"] + env_int,
        "ereq_J": carry["ereq_J"] + xp.where(is_wcc, q_emit, 0.0) * ds,
        "capped": capped,
        "last_u": xp.where(is_wcc, u, carry["last_u"]),
        "last_sup": xp.where(
            is_wcc & active, const["t_supply"], carry["last_sup"]
        ),
        "last_ret": xp.where(
            is_wcc, xp.where(active, t_return, 0.0), carry["last_ret"]
        ),
        "last_sup_req": xp.where(
            is_wcc, xp.where(active, const["t_supply"], 0.0),
            carry["last_sup_req"],
        ),
        "i": i + 1,
    }
    return new_carry


def _interval_step_xp(xp, p: _HouseholdArrays, const: dict, n_sub: int) -> dict:
    """Run n_sub substeps of `_core_substep` (numpy: python loop)."""
    e2 = _exp2x2_entries(xp, p, const["ds"])
    const = dict(const, e2=e2)
    carry = {
        "T": const["T0"], "M": const["M0"], "latch": const["latch0"],
        "heat_J": xp.zeros_like(const["T0"]),
        "cool_J": xp.zeros_like(const["T0"]),
        "env_J": xp.zeros_like(const["T0"]),
        "ereq_J": xp.zeros_like(const["T0"]),
        "capped": xp.zeros_like(const["T0"], dtype=bool),
        "last_u": xp.full_like(const["T0"], np.nan),
        "last_sup": xp.full_like(const["T0"], np.nan),
        "last_ret": xp.full_like(const["T0"], np.nan),
        "last_sup_req": xp.full_like(const["T0"], np.nan),
        "i": 0,
    }
    for _ in range(n_sub):
        carry = _core_substep(xp, carry, p, const)
    return carry


if _HAS_JAX:

    def _interval_step_jax(p_jax: dict, const_jax: dict, n_sub: int) -> dict:
        """jax.lax.scan version of `_interval_step_xp`.

        The state-dependent feedback (terminal opening / hysteresis latch as
        functions of room temperature) is inside the scan body — no
        pre-fixing of future controls.
        """
        p = _HouseholdArrays(
            [], *(p_jax[k] for k in _HouseholdArrays._fields[1:])
        )
        e2 = _exp2x2_entries(jnp, p, const_jax["ds"])
        const = dict(const_jax, e2=e2)
        carry0 = {
            "T": const["T0"], "M": const["M0"], "latch": const["latch0"],
            "heat_J": jnp.zeros_like(const["T0"]),
            "cool_J": jnp.zeros_like(const["T0"]),
            "env_J": jnp.zeros_like(const["T0"]),
            "ereq_J": jnp.zeros_like(const["T0"]),
            "capped": jnp.zeros_like(const["T0"], dtype=jnp.bool_),
            "last_u": jnp.full_like(const["T0"], np.nan),
            "last_sup": jnp.full_like(const["T0"], np.nan),
            "last_ret": jnp.full_like(const["T0"], np.nan),
            "last_sup_req": jnp.full_like(const["T0"], np.nan),
            "i": 0,
        }

        def body(carry, i):
            carry = dict(carry, i=i)
            out = _core_substep(jnp, carry, p, const)
            return out, None

        final, _ = jax.lax.scan(body, carry0, jnp.arange(n_sub))
        return final


class JaxThermalBackend(ThermalBackend):
    """Batched JAX backend with identical external semantics.

    ``step`` handles one replicate; ``step_batch`` evaluates several
    replicates of the *same* parameter set in one compiled call (batch =
    [replicates, households]).
    """

    def reset(
        self,
        parameters: Any,
        initial_state: Any,
        *,
        extra_ventilation: ExtraVentilationSchedule | None = None,
    ) -> None:
        _require_jax()
        super().reset(parameters, initial_state, extra_ventilation=extra_ventilation)
        assert self.params is not None
        self._reference_physics = any(
            (self.params.thermal_model == ThermalModel.RC_2R2C
             and hp.r2c2 is not None
             and (hp.r2c2.h_out_mass_W_K != 0.0 or hp.r2c2.solar_conv_fraction is not None))
            or (hp.cooling_enabled and hp.equipment_mode != EquipmentMode.IDEAL_ROOM_TRACKING)
            for hp in self.params.households.values()
        )
        if self._reference_physics:
            return
        self._hp = _build_household_arrays(self.params)
        # traced pytree: array fields only (ids stay on host)
        self._p_jax = {
            k: jnp.asarray(getattr(self._hp, k))
            for k in _HouseholdArrays._fields[1:]
        }
        self._arrays_by_params = {id(self.params): self._hp}
        self._jit_cache: dict[int, Any] = {}

    # -- host-side preparation --------------------------------------------

    def _host_prepare(
        self,
        st: BackendState,
        w: WeatherSlice,
        gains: dict[str, Any],
        target_changed: dict[str, bool],
        params: ThermalParameterSet,
        dt_s: float,
        flags: dict[str, list[str]] | None = None,
    ) -> dict[str, np.ndarray]:
        """Per-replicate input arrays, host-computed with shared CPU code."""
        n = len(self._hp.ids)
        out = {k: np.zeros(n) for k in (
            "T0", "M0", "latch0", "t_supply", "wcc_active", "gains",
            "q_heat_const", "q_cool_const", "manual_u", "has_manual",
            "has_target", "target", "target_changed",
        )}
        for j, hid in enumerate(self._hp.ids):
            hp = params.households[hid]
            hs = st.households[hid]
            out["T0"][j] = hs.t_air_C
            out["M0"][j] = hs.t_mass_C if hs.t_mass_C is not None else hs.t_air_C
            out["latch0"][j] = 1.0 if hs.latch_open else 0.0
            out["gains"][j] = gains[hid].total_gain_W
            out["has_manual"][j] = 1.0 if hs.manual_opening is not None else 0.0
            out["manual_u"][j] = hs.manual_opening or 0.0
            out["has_target"][j] = 1.0 if hs.room_target_C is not None else 0.0
            out["target"][j] = hs.room_target_C or 0.0
            out["target_changed"][j] = 1.0 if target_changed.get(hid) else 0.0
            if hp.equipment_mode == EquipmentMode.IDEAL_ROOM_TRACKING:
                d = self._ideal_demand(
                    params, hp, hs, gains[hid],
                    w.outdoor_temperature_C, dt_s,
                    flags=(flags or {}).get(hid),
                )
                out["q_heat_const"][j] = d.heat_W
                out["q_cool_const"][j] = d.cool_W
            else:
                wcc = params.wcc_for(hid)
                assert wcc is not None
                out["wcc_active"][j] = 1.0 if wcc.heating_active(
                    w.outdoor_temperature_C
                ) else 0.0
                offset = (
                    st.buildings.get(hp.building_id or "", None)
                )
                off = offset.wcc_offset_K if offset is not None else 0.0
                out["t_supply"][j] = wcc.supply_temperature_C(
                    w.outdoor_temperature_C, off
                )
        return out

    def _stack_const(
        self,
        per_rep: list[dict[str, np.ndarray]],
        ds: float,
        ua_W_K: np.ndarray | None = None,
    ) -> dict[str, Any]:
        if ua_W_K is None:
            ua_W_K = self._hp.ua_W_K[None, :]
        const: dict[str, Any] = {
            "ds": ds,
            "decay": np.exp(-(ua_W_K / self._hp.c_J_K) * ds),
        }
        for k in per_rep[0]:
            const[k] = np.stack([r[k] for r in per_rep])  # [R, N]
        return const

    # -- step ---------------------------------------------------------------

    def step(
        self,
        state: Any,
        dt_s: int,
        weather: Any,
        behavior: BehaviorFrame | None,
        validated_controls: ValidatedControls | None,
    ) -> StepResult:
        return self.step_batch(
            [state], dt_s, weather, [behavior], [validated_controls]
        )[0]

    def step_batch(
        self,
        states: Sequence[Any],
        dt_s: int,
        weather: Any,
        behaviors: Sequence[BehaviorFrame | None],
        controls: Sequence[ValidatedControls | None],
    ) -> list[StepResult]:
        """Evaluate R replicates of the same parameter set in one jit call."""
        _require_jax()
        if self.params is None:
            raise RuntimeError("JaxThermalBackend.step before reset")
        params = self.params
        R = len(states)
        if not (len(behaviors) == R and len(controls) == R):
            raise ValueError("states/behaviors/controls length mismatch")
        weathers = (
            list(weather)
            if isinstance(weather, (list, tuple))
            else [weather] * R
        )
        weathers = [WeatherSlice.coerce(x) for x in weathers]
        dt_s = int(dt_s)
        if dt_s <= 0:
            raise ValueError("dt_s must be positive")
        if len(weathers) != R:
            raise ValueError("states/weather length mismatch")
        if self._reference_physics:
            original = self._state
            try:
                return [
                    ThermalBackend.step(self, state, dt_s, w, behavior, control)
                    for state, w, behavior, control in zip(states, weathers, behaviors, controls)
                ]
            except Exception:
                self._state = original
                raise
        n_sub = max(1, math.ceil(dt_s / params.physics_substep_s))
        ds = dt_s / n_sub

        # replicate the CPU backend's commit semantics: stepping with the
        # backend's own state object adopts the produced state
        commit_idx = [
            r for r in range(R)
            if self._state is not None and states[r] is self._state
        ]

        sts: list[BackendState] = []
        per_rep: list[dict[str, np.ndarray]] = []
        flags: list[dict[str, list[str]]] = []
        start_temps: list[dict[str, tuple[float, float | None]]] = []
        all_gains: list[dict[str, gains_mod.HouseholdGains]] = []
        interval_arrays: list[_HouseholdArrays] = []

        for r in range(R):
            st = BackendState.coerce(states[r]).model_copy(deep=True)
            interval_params = self._parameters_for_interval(st.elapsed_s, dt_s)
            params_id = id(interval_params)
            if params_id not in self._arrays_by_params:
                self._arrays_by_params[params_id] = _build_household_arrays(interval_params)
            interval_arrays.append(self._arrays_by_params[params_id])
            sts.append(st)
            fl: dict[str, list[str]] = {hid: [] for hid in params.households}
            flags.append(fl)
            tch = self._apply_controls(st, controls=controls[r], flags=fl)
            frame_rows = (
                {hb.household_id: hb for hb in behaviors[r].households}
                if behaviors[r] is not None else {}
            )
            gains = {}
            for hid, hp in params.households.items():
                g = self._household_gains(
                    frame_rows.get(hid), hp, st.households[hid], params, weathers[r],
                )
                gains[hid] = g
                fl[hid].extend(g.quality_flags)
            all_gains.append(gains)
            start_temps.append({
                hid: (st.households[hid].t_air_C, st.households[hid].t_mass_C)
                for hid in params.households
            })
            per_rep.append(
                self._host_prepare(
                    st, weathers[r], gains, tch, interval_params, float(dt_s), flags=fl
                )
            )

        p_jax = self._p_jax
        ua_W_K = None
        if any(arr is not self._hp for arr in interval_arrays):
            varying = {
                k: np.stack([getattr(arr, k) for arr in interval_arrays])
                for k in _VENTILATION_ARRAY_KEYS
            }
            p_jax = p_jax | {k: jnp.asarray(v) for k, v in varying.items()}
            ua_W_K = varying["ua_W_K"]
        const = self._stack_const(per_rep, ds, ua_W_K)
        const["t_out"] = np.asarray(
            [[weathers[r].outdoor_temperature_C] for r in range(R)]
        )

        const_jax = {
            k: (jnp.asarray(v, dtype=jnp.float32)
                if isinstance(v, np.ndarray) else v)
            for k, v in const.items()
        }
        fn = self._jit_cache.get(n_sub)
        if fn is None:
            fn = jax.jit(_interval_step_jax, static_argnums=(2,))
            self._jit_cache[n_sub] = fn
        out = fn(p_jax, const_jax, n_sub)
        out_np = jax.device_get(out)

        results: list[StepResult] = []
        for r in range(R):
            st = sts[r]
            accums: dict[str, _IntervalAccum] = {}
            for j, hid in enumerate(self._hp.ids):
                hs = st.households[hid]
                hs.t_air_C = float(out_np["T"][r, j])
                if params.thermal_model == ThermalModel.RC_2R2C:
                    hs.t_mass_C = float(out_np["M"][r, j])
                # else: 1R1C keeps t_mass_C None (M lane is passthrough)
                if params.households[hid].equipment_mode == (
                    EquipmentMode.WCC_HYSTERESIS_TERMINAL
                ):
                    hs.latch_open = bool(out_np["latch"][r, j] > 0.5)
                hp = params.households[hid]
                if hp.heating_capacity_W is None and float(
                    out_np["heat_J"][r, j]
                ) > 0:
                    flags[r][hid].append("no_household_capacity_declared")

                def _opt(key):
                    v = float(out_np[key][r, j])
                    return None if math.isnan(v) else v

                accums[hid] = _IntervalAccum(
                    heat_J=float(out_np["heat_J"][r, j]),
                    cool_J=float(out_np["cool_J"][r, j]),
                    env_int_J=float(out_np["env_J"][r, j]),
                    emitter_req_J=float(out_np["ereq_J"][r, j]),
                    capacity_limited=bool(out_np["capped"][r, j]),
                    last_opening=_opt("last_u"),
                    last_supply_C=_opt("last_sup"),
                    last_return_C=_opt("last_ret"),
                    last_supply_req_C=_opt("last_sup_req"),
                )
            res = self._assemble(
                st, params, weathers[r], all_gains[r], accums, start_temps[r],
                float(dt_s), flags[r], controls[r],
            )
            dev = jax.devices()[0]
            res = res.model_copy(update={
                "fixture_calculation": (
                    f"{res.fixture_calculation}|{JAX_NOTE}"
                    f";jax={jax.__version__};device={dev.platform}:{dev.device_kind}"
                )
            })
            results.append(res)
        if commit_idx:
            self._state = sts[commit_idx[0]]
        return results


# --- benchmarking ------------------------------------------------------------


def benchmark_replicates(
    params: ThermalParameterSet,
    base_state: BackendState,
    weather: Any,
    behaviors: Sequence[BehaviorFrame | None],
    dt_s: int,
    replicate_counts: Sequence[int] = (1, 32, 128, 500),
) -> list[dict[str, Any]]:
    """Timing breakdown: compile / first-call / transfer / steady, per
    replicate count, plus a vectorized-CPU (numpy, same kernel) baseline.

    `behaviors` must provide one BehaviorFrame (or None) per replicate of the
    largest count; entries are sliced per count.
    """
    _require_jax()
    w = WeatherSlice.coerce(weather)
    be = JaxThermalBackend()
    be.reset(params, base_state)
    if be._reference_physics:
        raise ValueError("JAX benchmark requires parameters supported by the vectorized kernel")
    rows = []
    for R in replicate_counts:
        states = [base_state.model_copy(deep=True) for _ in range(R)]
        beh = list(behaviors[:R])

        p_jax, const_jax, n_sub = _prepare_for_jit(
            be, states, dt_s, w, beh, [None] * R
        )

        jit_fn = jax.jit(_interval_step_jax, static_argnums=(2,))
        t0 = time.perf_counter()
        compiled = jit_fn.lower(p_jax, const_jax, n_sub).compile()
        t_compile = time.perf_counter() - t0

        # host->device transfer of the whole argument pytree
        t0 = time.perf_counter()
        moved = jax.device_put((p_jax, const_jax))
        jax.block_until_ready(moved)
        t_transfer = time.perf_counter() - t0

        t0 = time.perf_counter()
        jax.block_until_ready(compiled(p_jax, const_jax))
        first_call = time.perf_counter() - t0

        times = []
        for _ in range(5):
            t0 = time.perf_counter()
            jax.block_until_ready(compiled(p_jax, const_jax))
            times.append(time.perf_counter() - t0)
        t_steady = float(np.median(times))

        # vectorized-CPU baseline with the identical kernel
        p_np = be._hp
        const_np = {
            k: (np.asarray(v, dtype=np.float64) if k not in ("ds",) else v)
            for k, v in {
                kk: np.asarray(vv) for kk, vv in const_jax.items()
            }.items()
        }
        const_np["ds"] = const_jax["ds"]
        const_np["t_out"] = np.asarray(const_jax["t_out"], dtype=np.float64)
        const_np["decay"] = np.exp(
            -(p_np.ua_W_K / p_np.c_J_K)[None, :] * const_np["ds"]
        )
        _interval_step_xp(np, p_np, const_np, n_sub)  # warm
        t0 = time.perf_counter()
        for _ in range(3):
            _interval_step_xp(np, p_np, const_np, n_sub)
        t_numpy = (time.perf_counter() - t0) / 3

        rows.append({
            "replicates": R,
            "n_sub": n_sub,
            "compile_s": t_compile,
            "transfer_s": t_transfer,
            "first_call_s": first_call,
            "steady_s": t_steady,
            "numpy_vectorized_s": t_numpy,
            "device": str(jax.devices()[0]),
            "jax_version": jax.__version__,
        })
    return rows


def _prepare_for_jit(
    be: JaxThermalBackend,
    states: Sequence[Any],
    dt_s: int,
    w: WeatherSlice,
    behaviors: Sequence[BehaviorFrame | None],
    controls: Sequence[ValidatedControls | None],
):
    """Host-side input construction mirroring step_batch (for benchmarking
    transfer time separately)."""
    params = be.params
    assert params is not None
    n_sub = max(1, math.ceil(dt_s / params.physics_substep_s))
    ds = dt_s / n_sub
    per_rep = []
    for r, state in enumerate(states):
        st = BackendState.coerce(state).model_copy(deep=True)
        fl: dict[str, list[str]] = {hid: [] for hid in params.households}
        tch = be._apply_controls(st, controls=controls[r], flags=fl)
        frame_rows = (
            {hb.household_id: hb for hb in behaviors[r].households}
            if behaviors[r] is not None else {}
        )
        gains = {
            hid: be._household_gains(frame_rows.get(hid), hp, st.households[hid], params, w)
            for hid, hp in params.households.items()
        }
        per_rep.append(
            be._host_prepare(st, w, gains, tch, params, float(dt_s), flags=fl)
        )
    const = be._stack_const(per_rep, ds)
    const["t_out"] = np.asarray([[w.outdoor_temperature_C]] * len(states))
    const_jax = {
        k: (jnp.asarray(v, dtype=jnp.float32)
            if isinstance(v, np.ndarray) else v)
        for k, v in const.items()
    }
    return be._p_jax, const_jax, n_sub
