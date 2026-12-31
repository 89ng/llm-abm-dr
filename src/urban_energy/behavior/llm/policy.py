"""LLM resident comfort policy (contract v0.1, M1 ownership).

Implements the :class:`ResidentPolicy` protocol over the shared contract
types:

- ``advance()`` is the cheap per-checkpoint update: it consumes the frozen
  :class:`ObservationBatch`, updates per-person trigger state and returns a
  :class:`DecisionSchedule` — it never calls the LLM. Comfort/DR checks run
  here, i.e. *before* the "activity still running -> skip" path, so a long
  activity (sleep, work) can still respond to a mid-interval event at the
  next checkpoint.
- ``decide()`` calls the configured LLM once per due person through a forced
  ``tool_call`` (OpenAI-compatible function calling). The tool schema only
  exposes the actions listed in that person's ``control_permissions`` plus
  the always-available ``hold``, so the model structurally cannot emit an
  unpermitted action. Output is mapped onto contract :class:`Decision`
  objects — the policy never writes room temperature, thermal power, COP or
  comfort bands directly.
- Prompt rendering is strict: any missing required observation field raises
  :class:`PromptRenderError` instead of silently rendering a "Don't know".
- ``ingest_feedback()`` stores action outcomes so rejected/clipped requests
  feed the next decision instead of being assumed applied.

Per-person state (cooldowns, responded DR events, seen triggers) is JSON
serializable via ``snapshot()``/``restore()``.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable

from ...contracts import (
    CONTRACT_VERSION,
    ActionType,
    Decision,
    DecisionBatch,
    DecisionSchedule,
    DecisionStatus,
    FeedbackBatch,
    ObservationBatch,
    OutcomeStatus,
    PersonObservation,
    PolicyKind,
    SimEvent,
)
from .client import (
    LLMClient,
    LLMDeadlineExceededError,
    LLMQueueTimeoutError,
)
from .persona import (
    PersonaConfig,
    PersonaLibrary,
    load_personas,
    render_persona_block,
)

POLICY_VERSION = "llm-comfort-v0.1"

# D13: actions valid for this round. Extended actions
# (change_clothing / open_window / defer_appliance / ...) stay in the
# contract enum but are never offered to the LLM here.
ROUND1_ACTIONS: frozenset[ActionType] = frozenset(
    {
        ActionType.HOLD,
        ActionType.REQUEST_LOCAL_SETPOINT,
        ActionType.ACCEPT_DR,
        ActionType.DECLINE_DR,
        ActionType.WITHDRAW_DR,
    }
)

# Only appear in the permitted list when the corresponding device-mode
# experiment explicitly enables them (ComfortPolicyConfig.
# enable_equipment_actions) AND the person's control_permissions allow.
EQUIPMENT_GATED_ACTIONS: frozenset[ActionType] = frozenset(
    {
        ActionType.REQUEST_TERMINAL_OPENING,
        ActionType.REQUEST_WCC_OFFSET,
    }
)

# DR protocol actions: bound to the published event id at emit and
# settled by their protocol ActionOutcome (three-phase responded_dr).
DR_PROTOCOL_ACTIONS: frozenset[ActionType] = frozenset(
    {
        ActionType.ACCEPT_DR,
        ActionType.DECLINE_DR,
        ActionType.WITHDRAW_DR,
    }
)

# Event types that force a decision checkpoint for the addressed person.
DEFAULT_TRIGGER_EVENTS = frozenset(
    {
        "schedule_end",
        "arrived_home",
        "dr_arrived",
        "dr_start",
        "dr_end",
        "comfort_breach",
        "control_ineffective",
    }
)

# Actions that require a numeric requested_value and their unit.
_VALUE_UNITS = {
    ActionType.REQUEST_LOCAL_SETPOINT: "degC",
    ActionType.REQUEST_WCC_OFFSET: "K",
    ActionType.REQUEST_TERMINAL_OPENING: "fraction",
}

COMFORT_DECISION_PROMPT = """You are deciding heating control actions for a simulated resident.

{persona_block}Current situation for resident {person_id} (household {household_id}):
- Current activity: {current_activity}
- Present at home: {presence}
- Indoor temperature: {indoor_temperature_C} degC
- Personal comfort band: {comfort_low_C} .. {comfort_high_C} degC (source: {comfort_source})
- Deviation: cold excess {cold_excess_K} K / hot excess {hot_excess_K} K
- Continuous out-of-band duration: {discomfort_s} s
- Occupied degree-hours so far: {occupied_degree_hours}
- Currently requested setpoint: {requested_setpoint_C} degC
- Currently applied control: {applied_control}
- Result of your last action request: {last_outcome}
- Demand response event: {dr_event}
- Trigger(s) for this decision: {reasons}

You may ONLY choose one of the permitted actions:
{permitted_actions}

Rules:
- Pick "hold" to keep the current control unchanged.
- "request_local_setpoint" requires a new target temperature in degC.
- Respond to a published DR event with "accept_dr", "decline_dr" or
  "withdraw_dr" as appropriate.
- Do not request actions that are not in the permitted list.
- Give a short reason for your choice.
"""


class PromptRenderError(RuntimeError):
    """A required observation field is missing; never render a guess."""


class PersonaConsistencyError(PromptRenderError):
    """Persona configuration does not cover the simulated population.

    Raised at ``reset()`` (fail fast, before any LLM call) when the
    profile person-id set cannot be matched against the configured
    persona source, or when the persona ``id_namespace`` disagrees with
    the profiles' namespace. Subclasses PromptRenderError so existing
    "fail loudly" handlers keep working.
    """


def _extract_profile_ids(profiles: Any) -> set[str] | None:
    """Best-effort person-id extraction from a ``reset()`` profiles payload.

    Supports ScenarioConfig-like objects (``profiles.persons``), dicts
    with a ``"persons"`` list, plain ``person_id -> profile`` mappings,
    and iterables of objects/dicts carrying ``person_id``. Returns
    ``None`` when no recognizable id source exists.
    """
    if profiles is None:
        return None
    persons = getattr(profiles, "persons", None)
    if persons is None:
        if isinstance(profiles, dict):
            if "persons" in profiles:
                persons = profiles["persons"]
            elif profiles and all(
                isinstance(v, dict) for v in profiles.values()
            ):
                return {str(k) for k in profiles}
            else:
                return None
        elif isinstance(profiles, (list, tuple, set, frozenset)):
            persons = profiles
        else:
            return None
    ids: set[str] = set()
    for item in persons:
        pid = getattr(item, "person_id", None)
        if pid is None and isinstance(item, dict):
            pid = item.get("person_id")
        if pid is not None:
            ids.add(str(pid))
    return ids


@dataclass
class ComfortPolicyConfig:
    """Versioned behavior parameters for the LLM comfort policy."""

    policy_version: str = POLICY_VERSION
    discomfort_trigger_s: int = 1800
    decision_cooldown_s: int = 900
    decision_validity_s: int = 1800
    trigger_event_types: frozenset[str] = field(
        default_factory=lambda: frozenset(DEFAULT_TRIGGER_EVENTS)
    )
    prompt_template: str = COMFORT_DECISION_PROMPT
    temperature: float = 0.7
    max_tokens: int | None = 256
    deadline_s: float | None = None
    # After a failed LLM call (no Decision produced) the one-shot
    # triggers stay pending and the decision cooldown does NOT start;
    # only this short retry backoff (sim seconds) suppresses an immediate
    # re-call at the next checkpoint. Audit finding A-2.
    retry_backoff_s: int = 60
    # R2-03: cap on attempts per pending comfort "offer" (one-shot event,
    # DR offer, trigger). Attempt n+1 is allowed when
    # elapsed_s >= last_attempt + retry_backoff_s; once ``attempts``
    # reaches this cap the offer is declared exhausted and reported to
    # the coordinator. Read by AS1ResidentPolicy; the LLM policy's own
    # retry semantics are unchanged.
    max_attempts: int = 3
    # D10/D15: persona wiring. None disables the channel; otherwise
    # PersonaConfig(path= or texts=, variant="original" (verbatim; the
    # "revised" slot is a no-rewrite placeholder pending a dedicated
    # revision spec), on_missing="error" (strict default; "skip" is only
    # for named no-persona ablations), id_namespace for population check).
    persona: PersonaConfig | None = None
    # D13: request_terminal_opening / request_wcc_offset only enter the
    # permitted list for device-mode experiments that enable this flag.
    enable_equipment_actions: bool = False


@dataclass
class _PersonState:
    last_decision_elapsed_s: int | None = None
    responded_dr: dict[str, str] = field(default_factory=dict)  # event_id -> action
    seen_events: set[str] = field(default_factory=set)
    responded_outcomes: set[str] = field(default_factory=set)  # request_ids
    last_outcome_status: str | None = None
    # earliest elapsed_s at which a failed call may be retried; triggers
    # stay pending in the meantime (one-shots are NOT consumed on failure)
    retry_not_before_elapsed_s: int | None = None
    # R2-03 (AS1): the pending comfort "offer" being worked on — a dict
    # {offer_id, reason, event_ids, request_id, attempts, failed_at_s,
    # retry_after_s, last_error, exhausted} or None. Created at the first
    # due checkpoint for a due-reason source; survives failed attempts so
    # the SAME logical request_id is reused on every retry.
    pending_offer: dict[str, Any] | None = None
    # R2-03 (AS1): monotonically increasing offer counter — gives each
    # offer a unique, stable identity (and request_id) across retries.
    offer_seq: int = 0


def _person_due_reasons(
    p: PersonObservation, st: _PersonState, cfg: ComfortPolicyConfig,
    elapsed_s: int, person_events: list[str],
) -> list[str]:
    """Cheap (no-LLM) trigger evaluation for one person."""
    # A failed LLM call leaves every trigger pending; only the short
    # retry backoff (not the decision cooldown) suppresses re-evaluation.
    if (
        st.retry_not_before_elapsed_s is not None
        and elapsed_s < st.retry_not_before_elapsed_s
    ):
        return []
    reasons: list[str] = []
    cooldown_ok = (
        st.last_decision_elapsed_s is None
        or (elapsed_s - st.last_decision_elapsed_s) >= cfg.decision_cooldown_s
    )

    # 1) published DR events needing a response or review
    dr = p.dr_event
    if dr is not None:
        status = (dr.status or "").lower()
        # any non-empty mark — pending, confirmed or rejected — counts as
        # responded: rejected intents re-engage via the action_rejected
        # due reason, not by re-offering the event
        if status == "offered" and not st.responded_dr.get(dr.event_id):
            reasons.append("dr_offered")
        elif status in ("accepted", "active") and cooldown_ok:
            disc = p.comfort_state.continuous_discomfort_s
            if disc >= cfg.discomfort_trigger_s:
                reasons.append("discomfort_during_dr")

    # 2) sustained comfort breach while present (unknown presence -> treat as
    #    present only when the evaluator says the person is home; absence
    #    suppresses comfort triggers but not DR ones)
    if (p.presence is not False) and cooldown_ok:
        if p.comfort_state.continuous_discomfort_s >= cfg.discomfort_trigger_s:
            reasons.append("discomfort")

    # 3) rejected last action: the resident learns it did not take effect
    outcome = p.previous_action_outcome
    if (
        outcome is not None
        and outcome.status == OutcomeStatus.REJECTED
        and outcome.request_id not in st.responded_outcomes
        and cooldown_ok
    ):
        reasons.append("action_rejected")

    # 4) explicit sim events addressed to this person
    reasons.extend(person_events)
    return reasons


def _compute_due_schedule(
    persons: dict[str, "_PersonState"],
    cfg: ComfortPolicyConfig,
    observations: ObservationBatch,
) -> tuple[list[str], dict[str, list[str]], int | None]:
    """Shared due-person evaluation for LLM and AS1 resident policies.

    Returns ``(due_person_ids, reasons_by_person, next_due_s)``. Cheap:
    no LLM, no side effects besides ``setdefault`` on the per-person state
    map (owned by the caller).
    """
    due: list[str] = []
    reasons_by: dict[str, list[str]] = {}
    next_due: int | None = None

    # index trigger events by (person, event_id) so the same event is
    # reported until decide() consumes it, but not twice afterwards
    events_by_person: dict[str, list[SimEvent]] = {}
    for ev in observations.events:
        if (
            ev.event_type in cfg.trigger_event_types
            and ev.person_id is not None
        ):
            events_by_person.setdefault(ev.person_id, []).append(ev)

    for p in observations.persons:
        st = persons.setdefault(p.person_id, _PersonState())
        person_events = [
            f"event:{ev.event_type}"
            for ev in events_by_person.get(p.person_id, [])
            if ev.event_id not in st.seen_events
        ]
        reasons = _person_due_reasons(
            p, st, cfg, observations.elapsed_s, person_events
        )
        if reasons:
            due.append(p.person_id)
            reasons_by[p.person_id] = reasons
        else:
            # not due now — report the earliest pending wake-up: the
            # retry backoff after a failed call, or the cooldown
            # boundary after a produced decision.
            cands: list[int] = []
            if (
                st.retry_not_before_elapsed_s is not None
                and st.retry_not_before_elapsed_s > observations.elapsed_s
            ):
                cands.append(st.retry_not_before_elapsed_s)
            if st.last_decision_elapsed_s is not None:
                remaining = cfg.decision_cooldown_s - (
                    observations.elapsed_s - st.last_decision_elapsed_s
                )
                if remaining > 0:
                    cands.append(observations.elapsed_s + remaining)
            if cands:
                cand = min(cands)
                next_due = cand if next_due is None else min(next_due, cand)
    return due, reasons_by, next_due


def _consume_decision_triggers(
    st: "_PersonState",
    action: ActionType,
    p: PersonObservation,
    observations: ObservationBatch,
    cfg: ComfortPolicyConfig,
) -> None:
    """Post-decision bookkeeping shared by LLM and AS1 policies.

    A Decision was produced this checkpoint: start the cooldown, clear any
    retry backoff and consume the one-shot triggers that were presented.
    """
    st.last_decision_elapsed_s = observations.elapsed_s
    st.retry_not_before_elapsed_s = None
    if action in DR_PROTOCOL_ACTIONS and p.dr_event is not None:
        # emit-time intent only: the protocol ActionOutcome settles the
        # mark in ingest_feedback ("<action>:pending" -> confirmed /
        # ":rejected"); intent is never recorded as done early.
        st.responded_dr[p.dr_event.event_id] = f"{action.value}:pending"
    if (
        p.previous_action_outcome is not None
        and p.previous_action_outcome.status == OutcomeStatus.REJECTED
    ):
        st.responded_outcomes.add(p.previous_action_outcome.request_id)
    for ev in observations.events:
        if (
            ev.person_id == p.person_id
            and ev.event_type in cfg.trigger_event_types
        ):
            st.seen_events.add(ev.event_id)


def _update_responded_dr_from_outcome(
    st: "_PersonState", outcome
) -> None:
    """Settle a pending DR protocol mark from its ActionOutcome.

    ``ACCEPTED``/``CLIPPED`` confirm the protocol action (NOT physical
    execution — the shared DR layer emits the companion setpoint);
    ``REJECTED`` marks the intent rejected; ``DUPLICATE`` is an idempotent
    replay that leaves the existing mark untouched. The event is bound by
    ``requested_action.dr_event_id``, falling back to the pending mark
    for the same action.
    """
    action = outcome.requested_action.action_type
    if action not in DR_PROTOCOL_ACTIONS:
        return
    event_id = getattr(outcome.requested_action, "dr_event_id", None)
    if event_id is None:
        event_id = next(
            (
                eid
                for eid, v in st.responded_dr.items()
                if v == f"{action.value}:pending"
            ),
            None,
        )
    if event_id is None:
        return
    if outcome.status in (OutcomeStatus.ACCEPTED, OutcomeStatus.CLIPPED):
        st.responded_dr[event_id] = action.value
    elif outcome.status == OutcomeStatus.REJECTED:
        st.responded_dr[event_id] = f"{action.value}:rejected"


def _allowed_actions(
    p: PersonObservation, cfg: ComfortPolicyConfig
) -> list[str]:
    """Tool-visible actions for this round (D13).

    Permitted = control_permissions intersected with the round-1 action
    set, plus the always-available ``hold``. Extended actions
    (change_clothing / open_window / defer_appliance) are never offered;
    terminal/WCC actions only when the device-mode experiment enabled
    them via ``cfg.enable_equipment_actions``.
    """
    from ...contracts.feasibility import feasible_actions

    allowed = feasible_actions(p) & (ROUND1_ACTIONS | DR_PROTOCOL_ACTIONS | {ActionType.HOLD})
    if cfg.enable_equipment_actions:
        # Legacy synthetic tool probes without a HOLD capability use
        # the explicit equipment experiment switch as their device roster.
        if p.dr_event is None and DR_PROTOCOL_ACTIONS.issubset(p.control_capabilities):
            p = p.model_copy(update={"control_capabilities": [*p.control_capabilities, *EQUIPMENT_GATED_ACTIONS]})
        allowed |= feasible_actions(p) & EQUIPMENT_GATED_ACTIONS
    return sorted(a.value for a in allowed)


def _tool_schema(allowed: list[str]) -> Any:
    """Forced tool-call schema; only permitted value params are exposed."""
    allowed_set = set(allowed)
    properties: dict[str, Any] = {
        "action_type": {"type": "string", "enum": allowed},
        "reason": {"type": "string"},
    }
    if ActionType.REQUEST_LOCAL_SETPOINT.value in allowed_set:
        properties["setpoint_C"] = {
            "type": "number",
            "description": "new room target in degC",
        }
    if ActionType.REQUEST_WCC_OFFSET.value in allowed_set:
        properties["wcc_offset_K"] = {
            "type": "number",
            "description": "water-side curve offset in K",
        }
    if ActionType.REQUEST_TERMINAL_OPENING.value in allowed_set:
        properties["terminal_opening"] = {
            "type": "number",
            "description": "terminal opening fraction",
        }
    return {
        "type": "function",
        "function": {
            "name": "report_resident_control",
            "description": (
                "Report the resident's chosen control action for this "
                "checkpoint. action_type must be one of the permitted values; "
                "setpoint_C is required for request_local_setpoint."
            ),
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": ["action_type", "reason"],
            },
        },
    }


def _require(cond: bool, what: str, person_id: str) -> None:
    if not cond:
        raise PromptRenderError(
            f"missing required field {what!r} for person {person_id!r}; "
            "refusing to render a comfort decision prompt without it"
        )


def build_decision_prompt(
    p: PersonObservation,
    reasons: list[str],
    template: str,
    *,
    cfg: ComfortPolicyConfig | None = None,
    persona_text: str | None = None,
) -> list[dict]:
    """Render the comfort decision prompt; fails loudly on missing fields.

    ``persona_text`` is the already-resolved biography block (D10); when
    ``None`` the ``{persona_block}`` slot renders empty. The persona block
    sits before the volatile situation lines so its stable prefix can be
    provider-cached.
    """
    if cfg is None:
        cfg = ComfortPolicyConfig()
    _require(p.presence is not None, "presence", p.person_id)
    _require(
        p.indoor_temperature_C is not None or p.sensation is not None,
        "indoor_temperature_C/sensation",
        p.person_id,
    )
    _require(
        p.comfort_reference is not None
        and p.comfort_reference.low_C is not None
        and p.comfort_reference.high_C is not None,
        "comfort_reference",
        p.person_id,
    )
    _require(p.comfort_state is not None, "comfort_state", p.person_id)
    if any(r.startswith("dr_") for r in reasons):
        _require(p.dr_event is not None, "dr_event", p.person_id)
    _require(p.control_permissions is not None, "control_permissions", p.person_id)

    temp = (
        f"{p.indoor_temperature_C}"
        if p.indoor_temperature_C is not None
        else f"sensation: {p.sensation}"
    )
    outcome = p.previous_action_outcome
    outcome_str = (
        f"{outcome.status.value} ({outcome.reason_code or 'no reason'})"
        if outcome is not None
        else "none yet"
    )
    dr_str = (
        json.dumps(p.dr_event.model_dump(), ensure_ascii=False, default=str)
        if p.dr_event is not None
        else "none"
    )
    allowed = _allowed_actions(p, cfg)
    persona_block = (
        f"Resident background:\n{persona_text}\n\n"
        if persona_text
        else ""
    )
    body = template.format(
        persona_block=persona_block,
        person_id=p.person_id,
        household_id=p.household_id,
        current_activity=p.current_activity or "unknown",
        presence=p.presence,
        indoor_temperature_C=temp,
        comfort_low_C=p.comfort_reference.low_C,
        comfort_high_C=p.comfort_reference.high_C,
        comfort_source=p.comfort_reference.source or "unspecified",
        cold_excess_K=p.comfort_state.cold_excess_K,
        hot_excess_K=p.comfort_state.hot_excess_K,
        discomfort_s=p.comfort_state.continuous_discomfort_s,
        occupied_degree_hours=p.comfort_state.occupied_degree_hours,
        requested_setpoint_C=p.requested_setpoint_C,
        applied_control=(
            p.current_applied_control.model_dump()
            if p.current_applied_control is not None
            else "none"
        ),
        last_outcome=outcome_str,
        dr_event=dr_str,
        reasons=", ".join(reasons),
        permitted_actions=", ".join(allowed),
    )
    return [{"role": "user", "content": body}]


def _parse_tool_decision(
    tool_calls: Iterable | None, allowed: list[str]
) -> dict:
    """Extract and validate the forced tool call arguments."""
    if not tool_calls:
        raise ValueError("LLM response contains no tool_calls")
    call = list(tool_calls)[0]
    args_raw = call.function.arguments
    args = json.loads(args_raw) if isinstance(args_raw, str) else dict(args_raw)
    action = args.get("action_type")
    if action not in allowed:
        raise ValueError(
            f"action_type {action!r} not in permitted set {allowed}"
        )
    return args


def _value_for(action: ActionType, args: dict) -> tuple[float | None, str | None]:
    unit = _VALUE_UNITS.get(action)
    if unit is None:
        return None, None
    key = {
        "degC": "setpoint_C",
        "K": "wcc_offset_K",
        "fraction": "terminal_opening",
    }[unit]
    raw = args.get(key)
    if raw is None:
        return None, unit
    return float(raw), unit


class LLMResidentPolicy:
    """ResidentPolicy protocol implementation backed by an LLMClient."""

    def __init__(
        self,
        client: LLMClient,
        config: ComfortPolicyConfig | None = None,
        *,
        run_id: str = "run",
        policy_kind: PolicyKind = PolicyKind.LLM,
    ) -> None:
        self.client = client
        self.config = config or ComfortPolicyConfig()
        self.run_id = run_id
        self.policy_kind = policy_kind
        self._persons: dict[str, _PersonState] = {}
        # D10: persona library is loaded once at construction; a malformed
        # persona config/path fails loudly here, not mid-decision.
        self._personas: PersonaLibrary = (
            load_personas(self.config.persona)
            if self.config.persona is not None
            else PersonaLibrary()
        )

    def _persona_text(self, p: PersonObservation) -> str | None:
        """Resolve the biography block for one person (D10).

        Missing persona data follows ``cfg.persona.on_missing``: ``skip``
        omits the block, ``error`` raises PromptRenderError.
        """
        pcfg = self.config.persona
        if pcfg is None:
            return None
        text = render_persona_block(
            self._personas,
            p.person_id,
            variant=pcfg.variant,
            low_C=p.comfort_reference.low_C,
            high_C=p.comfort_reference.high_C,
        )
        if text is None and pcfg.on_missing == "error":
            raise PromptRenderError(
                f"no persona biography resolved for person {p.person_id!r} "
                f"(persona.on_missing='error')"
            )
        return text

    # ---- protocol -------------------------------------------------------
    def reset(self, profiles: Any, seed_spec: Any) -> None:
        self._persons = {}
        self._check_persona_consistency(profiles)

    def _check_persona_consistency(self, profiles: Any) -> None:
        """Verify persona coverage against the simulated population (D15).

        Runs at ``reset()`` — chosen over first-use because a misconfigured
        persona source is a wiring bug that must surface before any
        decision/LLM call, not mid-run. Checks:

        1. population namespace: if both ``profiles.id_namespace`` (or
           dict key) and ``persona.id_namespace`` are set they must match —
           the persona file and the profiles must describe the same
           population.
        2. id coverage: every profile person_id must resolve to a
           biography in the persona library when ``on_missing="error"``
           (the strict default). Extra persona entries are tolerated —
           the source file is the full population of which a run may
           simulate a subset.
        """
        pcfg = self.config.persona
        if pcfg is None:
            return
        profile_ns = getattr(profiles, "id_namespace", None)
        if profile_ns is None and isinstance(profiles, dict):
            profile_ns = profiles.get("id_namespace")
        if (
            pcfg.id_namespace
            and profile_ns
            and str(pcfg.id_namespace) != str(profile_ns)
        ):
            raise PersonaConsistencyError(
                f"persona id_namespace {pcfg.id_namespace!r} does not match "
                f"profiles id_namespace {profile_ns!r} — persona source and "
                "simulated profiles must describe the same population"
            )
        ids = _extract_profile_ids(profiles)
        if ids is None:
            raise PersonaConsistencyError(
                "persona is configured but the profiles payload carries no "
                "recognizable person ids; cannot verify persona coverage"
            )
        missing = sorted(ids - set(self._personas.texts))
        if missing and pcfg.on_missing == "error":
            raise PersonaConsistencyError(
                f"persona id mismatch: profiles reference {missing} with no "
                "biography in the persona source (on_missing='error')"
            )

    def _state(self, person_id: str) -> _PersonState:
        return self._persons.setdefault(person_id, _PersonState())

    def advance(self, observations: ObservationBatch) -> DecisionSchedule:
        """Cheap per-checkpoint update; never calls the LLM."""
        due, reasons_by, next_due = _compute_due_schedule(
            self._persons, self.config, observations
        )
        return DecisionSchedule(
            due_person_ids=due,
            next_due_s=next_due,
            reason_codes=reasons_by,
        )

    async def decide(self, observations: ObservationBatch) -> DecisionBatch:
        """Call the LLM once per due person; emit contract Decisions.

        One-shot semantics (audit finding A-2): cooldown and trigger
        consumption are tied to a Decision actually being produced —
        whether READY or a well-formed DEFERRED (``missing_value``). A
        call that fails before that point emits a DEFERRED hold with a
        deterministic ``reason_code``, leaves seen_events /
        responded_dr / responded_outcomes untouched and does NOT start
        ``decision_cooldown_s``; only ``retry_backoff_s`` separates the
        retry from the failure.
        """
        cfg = self.config
        schedule = self.advance(observations)
        due_ids = set(schedule.due_person_ids)
        decisions: list[Decision] = []
        for p in observations.persons:
            if p.person_id not in due_ids:
                continue
            st = self._state(p.person_id)
            reasons = schedule.reason_codes.get(p.person_id, [])
            request_id = f"{observations.run_id}:{p.person_id}:{observations.snapshot_id}"
            try:
                messages = build_decision_prompt(
                    p,
                    reasons,
                    cfg.prompt_template,
                    cfg=cfg,
                    persona_text=self._persona_text(p),
                )
                allowed = _allowed_actions(p, cfg)
                result = await self.client.complete(
                    messages,
                    tools=[_tool_schema(allowed)],
                    tool_choice={
                        "type": "function",
                        "function": {"name": "report_resident_control"},
                    },
                    temperature=cfg.temperature,
                    max_tokens=cfg.max_tokens,
                    deadline_s=cfg.deadline_s,
                    request_id=request_id,
                )
                args = _parse_tool_decision(result.tool_calls, allowed)
                action = ActionType(args["action_type"])
                value, unit = _value_for(action, args)
                if unit is not None and value is None:
                    decisions.append(
                        self._deferred(
                            p, observations, request_id, action,
                            f"missing_value:{unit}",
                        )
                    )
                else:
                    decisions.append(
                        Decision(
                            request_id=request_id,
                            person_id=p.person_id,
                            household_id=p.household_id,
                            action_type=action,
                            requested_value=value,
                            unit=unit,
                            effective_from_s=observations.elapsed_s,
                            valid_until_s=observations.elapsed_s
                            + cfg.decision_validity_s,
                            reason_code=reasons[0] if reasons else "checkpoint",
                            note=str(args.get("reason", ""))[:240] or None,
                            dr_event_id=(
                                p.dr_event.event_id
                                if action in DR_PROTOCOL_ACTIONS
                                and p.dr_event is not None
                                else None
                            ),
                            policy_kind=self.policy_kind,
                            decision_status=DecisionStatus.READY,
                        )
                    )
            except PromptRenderError:
                raise
            except Exception as e:  # noqa: BLE001 - surfaced as deferred
                decisions.append(
                    self._deferred(
                        p,
                        observations,
                        request_id,
                        ActionType.HOLD,
                        self._failure_reason(e),
                    )
                )
                # no Decision was produced: keep the one-shot triggers
                # pending and do NOT start the decision cooldown — only
                # a short retry backoff applies.
                st.retry_not_before_elapsed_s = (
                    observations.elapsed_s + cfg.retry_backoff_s
                )
                continue
            # a Decision was produced this checkpoint: start the cooldown,
            # clear any retry backoff and consume the one-shot triggers
            # that were presented in the prompt.
            _consume_decision_triggers(st, action, p, observations, cfg)
        return DecisionBatch(
            schema_version=CONTRACT_VERSION,
            run_id=observations.run_id,
            tick_id=observations.tick_id,
            elapsed_s=observations.elapsed_s,
            snapshot_id=observations.snapshot_id,
            decisions=decisions,
        )

    @staticmethod
    def _failure_reason(e: BaseException) -> str:
        """Deterministic reason_code for a call that produced no Decision."""
        if isinstance(e, LLMQueueTimeoutError):
            # kind is set by the client: deadline_permit_wait | queue_timeout
            return getattr(e, "kind", None) or "deadline_permit_wait"
        if isinstance(e, LLMDeadlineExceededError):
            return "deadline_exceeded"
        return f"llm_error:{type(e).__name__}"

    def _deferred(
        self,
        p: PersonObservation,
        obs: ObservationBatch,
        request_id: str,
        action: ActionType,
        reason_code: str,
    ) -> Decision:
        return Decision(
            request_id=request_id,
            person_id=p.person_id,
            household_id=p.household_id,
            action_type=action,
            effective_from_s=obs.elapsed_s,
            reason_code=reason_code,
            policy_kind=self.policy_kind,
            decision_status=DecisionStatus.DEFERRED,
        )

    def ingest_feedback(self, feedback: FeedbackBatch) -> None:
        """Store action outcomes; rejected results inform the next decision."""
        for outcome in feedback.action_outcomes:
            st = self._state(outcome.requested_action.person_id)
            st.last_outcome_status = outcome.status.value
            _update_responded_dr_from_outcome(st, outcome)

    def snapshot(self) -> dict:
        return {
            "policy_version": self.config.policy_version,
            "persons": {
                pid: {
                    "last_decision_elapsed_s": st.last_decision_elapsed_s,
                    "responded_dr": dict(st.responded_dr),
                    "seen_events": sorted(st.seen_events),
                    "responded_outcomes": sorted(st.responded_outcomes),
                    "last_outcome_status": st.last_outcome_status,
                    "retry_not_before_elapsed_s": st.retry_not_before_elapsed_s,
                }
                for pid, st in self._persons.items()
            },
        }

    def restore(self, state: dict) -> None:
        persons = state.get("persons", {})
        self._persons = {}
        for pid, raw in persons.items():
            self._persons[pid] = _PersonState(
                last_decision_elapsed_s=raw.get("last_decision_elapsed_s"),
                responded_dr=dict(raw.get("responded_dr", {})),
                seen_events=set(raw.get("seen_events", [])),
                responded_outcomes=set(raw.get("responded_outcomes", [])),
                last_outcome_status=raw.get("last_outcome_status"),
                retry_not_before_elapsed_s=raw.get(
                    "retry_not_before_elapsed_s"
                ),
            )
