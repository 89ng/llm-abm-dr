"""Parameter set for the survey-parameterized comfort feedback policy v0.

Every default below is a *declared scenario assumption or engineering prior*,
not a calibrated Lausanne value (see docs/handoff/09_SURVEY_FEEDBACK_POLICY.md).
Provenance is carried in ``parameter_sources`` using the tags
survey | prediction | prior | engineering | assumption.

Category -> propensity mappings are named, replaceable scenario objects. The
legacy Always=1 / Sometimes=0.5 / Rarely|Never=0 mapping is kept ONLY as the
``legacy_mapping`` comparison table, never as a hidden default.

Comfort labels (Very uncomfortable .. Very comfortable) carry no cold/hot
direction and no temperature value. They are never mechanically converted to a
temperature offset; the optional ``comfort_label_scenario`` is an explicit,
off-by-default assumption layer.
"""
from __future__ import annotations

from pydantic import Field, model_validator

from ...contracts.base import ContractModel

DEFAULTS_DOC = (
    "All numeric defaults in SurveyFeedbackV0Params are declared scenario "
    "assumptions/engineering priors for fictional fixtures; they are NOT "
    "calibrated response rates of real residents."
)

# Experiment-local-time windows from docs/handoff/09 (Europe/Zurich).
# (name, start_hour_inclusive, end_hour_exclusive) with end>24 wrapping.
TIME_WINDOWS: tuple[tuple[str, int, int], ...] = (
    ("morning", 6, 11),
    ("afternoon", 11, 16),
    ("evening", 16, 20),
    ("night", 20, 30),  # 20:00 - next day 06:00
)

TIME_WINDOW_NAMES = tuple(w[0] for w in TIME_WINDOWS)


def time_window_for_local_hour(hour: int) -> str:
    """Map a local hour (0..23) to a survey time window name."""
    h = hour % 24
    for name, start, end in TIME_WINDOWS:
        end_eff = end % 24 if end > 24 else end
        if start <= h < end_eff or (end > 24 and (h >= start or h < end_eff)):
            return name
    raise ValueError(f"no time window for hour {hour}")


# Legacy mapping kept only as an explicit comparison table (09 spec).
LEGACY_PARTICIPATION_MAP = {"always": 1.0, "sometimes": 0.5}


def legacy_participation_prob(category: str | None) -> float:
    """The old scripts' Always=1, Sometimes=0.5, else 0 rule. Comparison only."""
    if category is None:
        return 0.0
    return LEGACY_PARTICIPATION_MAP.get(category.strip().lower(), 0.0)


class ProfilePriors(ContractModel):
    """Declared priors used when building the SHARED household profile for
    unknown / unanswered categories.

    These belong to the profile-construction layer: the same ProfilePriors
    must be passed to every policy family (survey_feedback_v0 and the LLM
    fixture) so both consume the identical drawn categories. Unknown answers
    fall back to these priors with a quality flag — never to an implicit
    refusal (docs/handoff/09).
    """

    prior_dr_willingness: dict[str, float] = Field(
        default_factory=lambda: {"always": 0.10, "sometimes": 0.40, "rarely_never": 0.50}
    )
    prior_period_willingness: dict[str, float] = Field(
        default_factory=lambda: {"mostly": 0.30, "sometime": 0.40, "rarely": 0.20, "never": 0.10}
    )
    prior_dr_delta_class: dict[str, float] = Field(
        default_factory=lambda: {"0": 0.25, "1_2": 0.45, "3_4": 0.20, "gt_4": 0.10}
    )
    prior_adjust_frequency: dict[str, float] = Field(
        default_factory=lambda: {"always": 0.15, "sometimes": 0.45, "rarely": 0.25, "never": 0.15}
    )
    unknown_period_propensity: float = 0.3


# Param groups that may be keyed per season inside ``seasonal_overrides``.
# Only the response-hazard subset is season-aware in v0; comfort reference
# stays per-person in the shared profile.
SEASONAL_PARAM_KEYS = (
    "lambda0_by_activity",
    "lambda0_default_per_h",
    "absent_lambda_multiplier",
    "sleeping_lambda_multiplier",
    "g_k_cold_per_K",
    "g_k_hot_per_K",
    "g_k_discomfort_per_h",
    "propensity_lambda_min_factor",
)

KNOWN_SEASONS = ("winter", "summer")
KNOWN_DR_DIRECTIONS = ("heating", "cooling")


class ComfortDefaults(ContractModel):
    """Fallback comfort reference used while building the SHARED profile when
    a record carries no explicit T_pref/band. Scenario priors, not per-household
    measurements."""

    T_pref_C: float = 20.0
    comfort_low_C: float = 19.0
    comfort_high_C: float = 24.0
    comfort_reference_source: str = "engineering_prior_declared"

    @model_validator(mode="after")
    def _band_ok(self) -> "ComfortDefaults":
        if self.comfort_low_C >= self.comfort_high_C:
            raise ValueError("comfort_low_C must be < comfort_high_C")
        return self


class SharedProfileConfig(ContractModel):
    """Everything needed to build the shared ResidentTraits record (D11).

    Passed identically to every policy family so the same raw/predicted input
    yields the same drawn categories and comfort reference."""

    priors: ProfilePriors = Field(default_factory=ProfilePriors)
    comfort_defaults: ComfortDefaults = Field(default_factory=ComfortDefaults)


class SurveyFeedbackV0Params(ContractModel):
    """Fixed parameters of survey_feedback_v0; all values are configurable and
    source-tagged. See DEFAULTS_DOC before treating defaults as facts."""

    policy_name: str = "survey_feedback_v0"
    prior_discomfort_beta: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    prior_withdrawal_gamma: float = Field(default=0.0, ge=0, allow_inf_nan=False)

    # --- Shared profile construction block (D11): identical block must be
    #     handed to every policy family consuming this profile ---
    profile: SharedProfileConfig = Field(default_factory=SharedProfileConfig)

    # --- Allowed request envelope (device/scenario engineering bounds) ---
    request_min_C: float = 15.0
    request_max_C: float = 26.0
    step_K: float = 0.5
    max_single_adjust_K: float = 1.0
    rate_limit_K_per_h: float = 2.0

    # --- Response timing (assumption; NOT the unverified survey field
    #     heating_system_set_point_change_time) ---
    reaction_delay_s: int = 600
    cooldown_s: int = 1800

    # --- Response mechanism ---
    # "hazard": cumulative hazard scheduling; "deterministic": threshold debug
    # reference (DeterministicThresholdPolicy forces this).
    response_model: str = "hazard"
    discomfort_deadband_K: float = 0.0  # deterministic mode deadband

    # lambda = lambda0(activity) * propensity_factor * habit_mult * g(...)
    lambda0_default_per_h: float = 0.5
    lambda0_by_activity: dict[str, float] = Field(
        default_factory=lambda: {
            "at_home": 0.5,
            "at_home_leisure": 0.5,
            "working_from_home": 0.4,
            "sleeping": 0.15,
            "away": 0.0,
            "unknown": 0.3,
        }
    )
    absent_lambda_multiplier: float = 0.0
    sleeping_lambda_multiplier: float = 0.5
    # g(cold, hot, exposure) multiplier, all coefficients scenario params
    g_k_cold_per_K: float = 0.5
    g_k_hot_per_K: float = 0.5
    g_k_discomfort_per_h: float = 0.2
    # persistent adjust propensity lerps lambda0 between min factor and 1.0
    propensity_lambda_min_factor: float = 0.2
    habit_multipliers: dict[str, float] = Field(default_factory=dict)

    # --- Named category -> propensity maps (assumption scenarios) ---
    adjust_frequency_map_name: str = "m4_assumption_v1"
    adjust_frequency_map: dict[str, float] = Field(
        default_factory=lambda: {
            "always": 0.9,
            "sometimes": 0.5,
            "sometime": 0.5,
            "rarely": 0.15,
            "never": 0.02,
        }
    )
    dr_acceptance_map_name: str = "m4_assumption_v1"
    # Keys cover predicted classes (always/sometimes/rarely_never), raw
    # frequency tokens, and raw willingness_DR answers (very_likely etc.).
    dr_acceptance_map: dict[str, float] = Field(
        default_factory=lambda: {
            "always": 0.9,
            "sometimes": 0.5,
            "sometime": 0.5,
            "rarely": 0.15,
            "never": 0.02,
            "rarely_never": 0.1,
            "very_likely": 0.85,
            "likely": 0.7,
            "somewhat_likely": 0.6,
            "not_sure": 0.35,
            "non_likely": 0.1,
            "unlikely": 0.1,
            "very_non_likely": 0.02,
        }
    )
    period_willingness_map_name: str = "m4_assumption_v1"
    period_willingness_map: dict[str, float] = Field(
        default_factory=lambda: {
            "mostly": 0.9,
            "sometime": 0.5,
            "sometimes": 0.5,
            "rarely": 0.15,
            "never": 0.02,
        }
    )
    # How trait propensity and period propensity combine into per-event p_accept
    dr_combine_rule: str = "product"  # product | min | geometric_mean

    # --- Season structure (D12). Winter is the only closed loop in this
    #     phase; summer params are a declared channel, not an implemented
    #     behavior. seasonal_overrides[season] may override any
    #     SEASONAL_PARAM_KEYS entry; missing keys fall back to the flat
    #     (winter) values. ---
    active_season: str = "winter"  # winter | summer
    seasonal_overrides: dict[str, dict] = Field(default_factory=dict)

    # --- DR direction semantics (D12/D13). offered_delta_K in a DRSpec is a
    #     NON-NEGATIVE magnitude of requested load reduction. The setpoint
    #     direction comes from dr_direction: "heating" lowers the heating
    #     target by delta, "cooling" raises the cooling target by delta.
    #     A per-event "direction" extra on DRSpec (or payload["direction"])
    #     overrides this default. ---
    dr_direction: str = "heating"  # heating | cooling

    # --- DR tolerance intervals in K. The survey category
    # temperature_range_set_point_change is a DR tolerance class, NOT the daily
    # comfort band. ">4C" requires the declared cap dr_delta_cap_K. ---
    dr_delta_intervals_K: dict[str, tuple[float, float]] = Field(
        default_factory=lambda: {
            "0": (0.0, 0.0),
            "1_2": (1.0, 2.0),
            "3_4": (3.0, 4.0),
            "3plus": (3.0, 6.0),  # predicted class; capped by dr_delta_cap_K
            "gt_4": (4.0, 6.0),  # raw ">4C" class; capped by dr_delta_cap_K
        }
    )
    dr_delta_cap_K: float = 6.0  # declared upper bound for open-ended classes

    # --- DR event dynamics ---
    dr_reduce_before_withdraw: bool = True
    dr_reduce_min_discomfort_s: int = 900
    dr_reduce_step_K: float = 0.5
    dr_withdraw_min_discomfort_s: int = 3600
    dr_withdraw_min_excess_K: float = 2.0
    dr_recovery: str = "immediate"  # immediate | rate_limited
    # Named config: whether crossing a survey time window re-opens the
    # participation decision inside the same event (default: hold).
    dr_reconsider_on_period_change: bool = False

    # --- Optional comfort-label scenario (OFF by default). If set to the named
    # scenario, comfort labels may modulate response speed / band half-width as
    # an explicit, removable assumption layer. ---
    comfort_label_scenario: str | None = None  # None | "comfort_label_response_v1"
    comfort_label_lambda_multiplier: dict[str, float] = Field(
        default_factory=lambda: {
            "very uncomfortable": 1.5,
            "uncomfortable": 1.2,
            "neutral": 1.0,
            "comfortable": 0.8,
            "very comfortable": 0.6,
        }
    )
    comfort_label_band_adjust_K: dict[str, float] = Field(default_factory=dict)

    # --- Provenance tags per parameter group ---
    parameter_sources: dict[str, str] = Field(
        default_factory=lambda: {
            "comfort_reference": "engineering_prior",
            "request_bounds": "engineering",
            "step_and_rate": "assumption",
            "reaction_delay": "assumption",
            "cooldown": "assumption",
            "hazard_lambda": "assumption",
            "category_maps": "assumption:m4_assumption_v1",
            "unknown_priors": "prior",
            "dr_delta_intervals": "survey+assumption_cap",
            "dr_dynamics": "assumption",
            "permissions": "scenario",
            "delegation": "survey_informational",
        }
    )

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_profile_fields(cls, data):
        """Backward-compat: pre-D11 flat keys are folded into ``profile``.

        Old configs may set T_pref_C / comfort_low_C / comfort_high_C /
        comfort_reference_source / prior_* / unknown_period_propensity /
        profile_priors at top level. Nested ``profile:`` values take
        precedence; flat keys are consumed, not stored (extra=forbid)."""
        if not isinstance(data, dict):
            return data
        data = dict(data)
        legacy = {}
        for k in (
            "T_pref_C", "comfort_low_C", "comfort_high_C",
            "comfort_reference_source",
            "prior_dr_willingness", "prior_period_willingness",
            "prior_dr_delta_class", "prior_adjust_frequency",
            "unknown_period_propensity", "profile_priors",
        ):
            if k in data:
                legacy[k] = data.pop(k)
        if not legacy:
            return data
        prof = dict(data.get("profile") or {})
        cd = dict(prof.get("comfort_defaults") or {})
        pri = dict(prof.get("priors") or {})
        for k in ("T_pref_C", "comfort_low_C", "comfort_high_C",
                  "comfort_reference_source"):
            if k in legacy:
                cd.setdefault(k, legacy.pop(k))
        pp = legacy.pop("profile_priors", None)
        if pp is not None:
            pri.update(pp.model_dump() if hasattr(pp, "model_dump") else dict(pp))
        pri.update(legacy)  # remaining keys are priors fields
        if cd:
            prof["comfort_defaults"] = cd
        if pri:
            prof["priors"] = pri
        data["profile"] = prof
        return data

    @model_validator(mode="after")
    def _sanity(self) -> "SurveyFeedbackV0Params":
        if self.request_min_C >= self.request_max_C:
            raise ValueError("request_min_C must be < request_max_C")
        if self.step_K <= 0 or self.max_single_adjust_K <= 0:
            raise ValueError("adjustment step sizes must be positive")
        if self.response_model not in ("hazard", "deterministic"):
            raise ValueError("response_model must be 'hazard' or 'deterministic'")
        if self.dr_combine_rule not in ("product", "min", "geometric_mean"):
            raise ValueError("unknown dr_combine_rule")
        if self.dr_recovery not in ("immediate", "rate_limited"):
            raise ValueError("dr_recovery must be 'immediate' or 'rate_limited'")
        if self.comfort_label_scenario not in (None, "comfort_label_response_v1"):
            raise ValueError("unknown comfort_label_scenario")
        if self.dr_delta_cap_K <= 0:
            raise ValueError("dr_delta_cap_K must be positive")
        if self.active_season not in KNOWN_SEASONS:
            raise ValueError(f"active_season must be one of {KNOWN_SEASONS}")
        if self.dr_direction not in KNOWN_DR_DIRECTIONS:
            raise ValueError(f"dr_direction must be one of {KNOWN_DR_DIRECTIONS}")
        for season, over in self.seasonal_overrides.items():
            if season not in KNOWN_SEASONS:
                raise ValueError(f"unknown season {season!r} in seasonal_overrides")
            unknown = set(over) - set(SEASONAL_PARAM_KEYS)
            if unknown:
                raise ValueError(
                    f"seasonal_overrides[{season}] keys {sorted(unknown)} "
                    f"not in SEASONAL_PARAM_KEYS"
                )
        return self

    def seasonal_value(self, key: str):
        """Effective value of a SEASONAL_PARAM_KEYS entry for the active
        season (override if present, else the flat field)."""
        if key not in SEASONAL_PARAM_KEYS:
            raise KeyError(f"{key!r} is not a seasonal param key")
        over = self.seasonal_overrides.get(self.active_season, {})
        if key in over:
            return over[key]
        return getattr(self, key)

    def dr_direction_sign(self, direction: str | None = None) -> float:
        """+1.0 raises the target (cooling DR), -1.0 lowers it (heating DR)."""
        d = direction or self.dr_direction
        if d == "heating":
            return -1.0
        if d == "cooling":
            return 1.0
        raise ValueError(f"unknown dr_direction {d!r}")

    def dr_interval(self, delta_class: str) -> tuple[float, float]:
        """Declared [lo, hi] interval (K) for a normalized tolerance class,
        with open-ended classes capped at dr_delta_cap_K."""
        lo, hi = self.dr_delta_intervals_K.get(delta_class, (0.0, 0.0))
        return lo, min(hi, self.dr_delta_cap_K)
