"""Deterministic threshold policy — the step-1 debug reference.

Same ResidentPolicy interface and the same request bounding / cooldown /
feedback bookkeeping as SurveyFeedbackPolicy, but the stochastic cumulative-
hazard trigger is replaced by a plain threshold rule: while discomfort exceeds
``discomfort_deadband_K``, a bounded setpoint step is requested after
``reaction_delay_s``. Useful for isolating plumbing bugs from the stochastic
mechanism, and as the simplest possible "resident nudges the setpoint"
closed-loop driver.
"""
from __future__ import annotations

from typing import Any

from ...parameters.behavior.survey_feedback import SurveyFeedbackV0Params
from .policy import SurveyFeedbackPolicy


class DeterministicThresholdPolicy(SurveyFeedbackPolicy):
    """Debug reference: deterministic cold->up / hot->down threshold policy,
    independent of DR."""

    def __init__(self, params: SurveyFeedbackV0Params | dict | None = None) -> None:
        if params is None:
            p = SurveyFeedbackV0Params(response_model="deterministic")
        elif isinstance(params, SurveyFeedbackV0Params):
            p = params.model_copy(update={"response_model": "deterministic"})
        else:
            raw = dict(params)
            raw["response_model"] = "deterministic"
            p = SurveyFeedbackV0Params.model_validate(raw)
        super().__init__(p)
