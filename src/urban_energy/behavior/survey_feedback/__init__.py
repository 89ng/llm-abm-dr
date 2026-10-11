"""survey_feedback_v0 package (M4).

Survey-parameterized comfort feedback policy: archived/generated activity is
consumed through the shared observation channel while this policy produces
online setpoint and DR control decisions. It does NOT modify replayed
activities and does NOT replace a colleague's full activity generator.
"""
from .policy import ALLOWED_ACTIONS, SurveyFeedbackPolicy
from .threshold import DeterministicThresholdPolicy
from .profiles import (
    PolicyTraits,
    PredictedHouseholdProfile,
    RawSurveyProfile,
    ResidentTraits,
    canon_category,
    derive_propensities,
    derive_traits,
    validate_distribution,
)
from .rng import (
    KNOWN_PURPOSES,
    RngRegistry,
    derive_seed,
)
from .state import PersonState, PolicyState

__all__ = [
    "ALLOWED_ACTIONS",
    "SurveyFeedbackPolicy",
    "DeterministicThresholdPolicy",
    "RawSurveyProfile",
    "PredictedHouseholdProfile",
    "ResidentTraits",
    "PolicyTraits",
    "canon_category",
    "derive_traits",
    "derive_propensities",
    "validate_distribution",
    "KNOWN_PURPOSES",
    "RngRegistry",
    "derive_seed",
    "PersonState",
    "PolicyState",
]
