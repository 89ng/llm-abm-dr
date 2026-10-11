"""B03: cumulative-hazard mechanism — grid refinement + statistical rate."""
from __future__ import annotations

import math

import pytest

from helpers import make_obs, make_person_obs, make_traits, set_prop
from urban_energy.behavior.survey_feedback import SurveyFeedbackPolicy
from urban_energy.parameters.behavior.survey_feedback import (
    SurveyFeedbackV0Params,
)

# Fixed-lambda configuration: g() == 1 so lambda is exactly lambda0 when
# discomfort is present, and the propensity/habit factors are neutralized.
LAMBDA_PER_H = 1.0


def _params(dt_hint: int = 300) -> SurveyFeedbackV0Params:
    return SurveyFeedbackV0Params(
        reaction_delay_s=0,
        cooldown_s=0,
        lambda0_default_per_h=LAMBDA_PER_H,
        lambda0_by_activity={"at_home": LAMBDA_PER_H},
        g_k_cold_per_K=0.0,
        g_k_hot_per_K=0.0,
        g_k_discomfort_per_h=0.0,
        propensity_lambda_min_factor=1.0,  # propensity factor = 1 for everyone
    )


def _policy(seed: int) -> SurveyFeedbackPolicy:
    pol = SurveyFeedbackPolicy(_params())
    pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": seed})
    set_prop(pol, "p1", adjust_propensity=1.0)
    return pol


def _run_until_trigger(pol, dt: int, max_s: int) -> tuple[int | None, int | None]:
    """Feed constant cold observations; return (cross_tick_s, scheduled_due_s).

    cross_tick_s: the checkpoint where H >= E was detected.
    scheduled_due_s: pending.due_s = ceil(crossing) + reaction_delay.
    """
    for i in range(max_s // dt + 1):
        obs = make_obs([make_person_obs(temperature=18.0)],
                       elapsed_s=i * dt, delta_s=0 if i == 0 else dt, tick=i)
        pol.advance(obs)
        pend = pol._states["p1"].pending
        if pend is not None:
            return i * dt, pend.due_s
    return None, None


class TestGridRefinement:
    @pytest.mark.parametrize("seed", [1, 2, 3, 7, 11])
    def test_scheduled_time_grid_independent(self, seed: int) -> None:
        """The solved threshold-crossing time + delay must not depend on the
        checkpoint grid (B03). Emission ticks may differ by < coarse dt."""
        coarse = _policy(seed)
        fine = _policy(seed)
        c_tick, c_due = _run_until_trigger(coarse, dt=300, max_s=6 * 3600)
        f_tick, f_due = _run_until_trigger(fine, dt=60, max_s=6 * 3600)
        assert c_due is not None and f_due is not None
        assert c_due == f_due  # same crossing + delay, solved analytically
        assert abs(c_tick - f_tick) < 300

    def test_finer_grid_among_supported_steps(self) -> None:
        """All supported check grids (60/300/600/900) agree on the crossing."""
        dues = []
        for dt in (60, 300, 600, 900):
            pol = _policy(5)
            _, due = _run_until_trigger(pol, dt=dt, max_s=8 * 3600)
            dues.append(due)
        assert all(d == dues[0] for d in dues), dues


class TestHazardStatistics:
    def test_trigger_probability_matches_exponential(self) -> None:
        """Fraction triggered within duration D approximates 1-exp(-lambda*D)."""
        D = 1800  # 0.5 h at lambda=1/h -> expected p = 1 - e^-0.5 ~= 0.393
        n = 400
        hits = 0
        for seed in range(n):
            pol = _policy(10_000 + seed)
            tick_s, _ = _run_until_trigger(pol, dt=300, max_s=D)
            if tick_s is not None:
                hits += 1
        expected = 1.0 - math.exp(-LAMBDA_PER_H * D / 3600.0)
        assert hits / n == pytest.approx(expected, abs=0.06)

    def test_no_discomfort_no_trigger(self) -> None:
        pol = _policy(1)
        for i in range(48):
            obs = make_obs([make_person_obs(temperature=20.5)],
                           elapsed_s=i * 300, delta_s=0 if i == 0 else 300,
                           tick=i)
            pol.advance(obs)
        assert pol._states["p1"].pending is None
        assert pol._states["p1"].hazard_H == 0.0

    def test_hazard_pauses_during_cooldown(self) -> None:
        """Hazard only accumulates over hazard-active time, not wall time."""
        pol = _policy(1)
        # force cooldown far into the future before any discomfort
        pol._states["p1"].cooldown_until_s = 3600
        for i in range(12):  # 1h of observations, all inside cooldown
            obs = make_obs([make_person_obs(temperature=18.0)],
                           elapsed_s=i * 300, delta_s=0 if i == 0 else 300,
                           tick=i)
            pol.advance(obs)
        assert pol._states["p1"].hazard_H == 0.0
        assert pol._states["p1"].pending is None

    def test_single_threshold_draw_per_episode(self) -> None:
        """Once a reaction is scheduled, H resets and a new E is drawn — the
        mechanism never re-rolls a fixed per-substep probability."""
        pol = _policy(1)
        tick_s, _ = _run_until_trigger(pol, dt=300, max_s=4 * 3600)
        assert tick_s is not None
        st = pol._states["p1"]
        assert st.hazard_H == 0.0
        assert st.hazard_threshold_E is not None
        assert any(e.get("event") == "hazard_crossed" for e in st.outcome_log)
