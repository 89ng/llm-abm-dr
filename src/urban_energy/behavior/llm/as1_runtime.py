"""AS1-backed resident policy: real AgentSociety EnergyAgents in the M5 loop.

This module closes the wiring gap between the contract ``ResidentPolicy``
protocol and the vendored AS1 community agent chain
(``agentsociety_community ... cityagent.energyagent.EnergyAgent`` on the
``m1-baseline-fixes`` vendor branch). One real ``EnergyAgent`` is constructed
per scenario person; the M5 runner drives them through the same
advance/decide/feedback cadence as :class:`LLMResidentPolicy`.

What is real vs doubled
------------------------
REAL (vendor code, unmodified):
  - ``EnergyAgent`` / ``SocietyAgent.forward()`` ordering (reflection gate ->
    ``comfort_dr_checkpoint`` -> ``check_and_update_step`` -> ``NeedsBlock`` ->
    ``PlanBlock`` -> step execution -> ``CognitionBlock``);
  - ``Memory`` / ``KVMemory`` status store, ``StreamMemory`` and the in-memory
    Qdrant vector store;
  - ``AgentToolbox`` wiring and ``MemoryConfig`` construction via
    ``EnergyAgent.with_energy_memory_config``;
  - the ``_comfort_decision_hook`` seam added by ``m1-baseline-fixes``.

DOUBLED (injectable, offline-only):
  - ``ScriptedAS1LLM``: a subclass of the vendor ``LLM`` that never spawns Ray
    actors; ``atext_request`` is answered by a scripted handler and every
    dialog is recorded. Only the LLM *service* is stubbed — all block code
    that renders prompts and parses answers is real.
  - ``SimClockEnvironment``: a subclass of the vendor ``Environment`` whose
    tick is driven by the M5 ``elapsed_s`` (one authoritative clock; network
    waits never advance sim time). Mobility/economy RPCs are in-process
    no-ops; agent position stays at the home AOI.
  - ``DeterministicSparseEmbedding``: a subclass of ``SparseTextEmbedding``
    producing token-hash sparse vectors so the real in-memory Qdrant store
    works without downloading the fastembed model. Embedding quality is not
    the object of integration evidence.

Persona channel: agents are built from real ``agentsV3.json`` records
(id/name/gender/age/education/occupation/income/background_story); the
biography is written into ``memory.status["background_story"]`` verbatim
(variant ``original``). The injected comfort hook includes that biography in
its outbound LLM dialog, so captured requests prove per-resident persona
routing (D15).

Snapshot boundary: ``snapshot()``/``restore()`` round-trip the full
``memory.status`` data dict, ``step_count``, ``NeedsBlock``/``PlanBlock``
scalar cursors and the stream-memory nodes + id counter. The Qdrant ANN
index and the agent ``context`` DotDict are NOT serialized — they are
re-derived (context is rebuilt by ``before_forward`` every forward; ANN
search degrades to "Nothing" until new documents are embedded). Non-JSON
values (e.g. ``deque``) are tagged; anything else degrades to a repr string.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable, Optional

import numpy as np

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
)
from .as1_bridge import (
    observation_to_status_fields,
    pending_request_to_decision,
)
from .persona import PersonaConfig
from .policy import (
    ComfortPolicyConfig,
    EQUIPMENT_GATED_ACTIONS,
    ROUND1_ACTIONS,
    _PersonState,
    _compute_due_schedule,
    _consume_decision_triggers,
    _extract_profile_ids,
)

POLICY_VERSION = "as1-comfort-v0.1"

# Vendor imports — installed editable from vendor/agentsociety_v1.
from agentsociety.agent import AgentToolbox
from agentsociety.agent.distribution import ChoiceDistribution
from agentsociety.environment import Environment, EnvironmentConfig
from agentsociety.llm.llm import LLM
from agentsociety.memory import Memory
from agentsociety.memory.memory import MemoryNode
from agentsociety_community.agents.citizens.cityagent.energyagent import (
    EnergyAgent,
)
from agentsociety_community.agents.citizens.cityagent.sharing_params import (
    SocietyAgentConfig,
)
from fastembed import SparseTextEmbedding
from fastembed.sparse.sparse_embedding_base import SparseEmbedding
from openai import NOT_GIVEN


# ---------------------------------------------------------------------------
# scripted offline doubles (LLM service, environment clock, embedding model)
# ---------------------------------------------------------------------------


class DeterministicSparseEmbedding(SparseTextEmbedding):
    """Token-hash sparse embeddings for the real in-memory Qdrant store.

    Subclasses the vendor embedding type so ``AgentToolbox``/``Memory``
    isinstance validation holds; ``__init__`` intentionally skips the parent
    (no model download). Each whitespace token maps to a stable index, which
    preserves real lexical-overlap similarity behaviour.
    """

    _SPACE = 60000

    def __init__(self) -> None:
        pass  # deliberately not super().__init__: no model file offline

    def _embed_one(self, text: str) -> SparseEmbedding:
        idx = sorted(
            {
                int(hashlib.md5(t.encode("utf-8")).hexdigest(), 16)
                % self._SPACE
                for t in str(text).lower().split()
            }
            or {0}
        )
        return SparseEmbedding(
            values=np.ones(len(idx), dtype=np.float32),
            indices=np.asarray(idx, dtype=np.int64),
        )

    def embed(self, documents, batch_size=256, parallel=None, **kwargs):
        docs = (
            [documents] if isinstance(documents, str) else list(documents)
        )
        return iter([self._embed_one(d) for d in docs])

    def query_embed(self, query, **kwargs):
        return iter([self._embed_one(query)])

    def passage_embed(self, texts, **kwargs):
        return iter([self._embed_one(t) for t in texts])


class _NullEconomyClient:
    """In-process stand-in for the economy simulator client."""

    def __init__(self) -> None:
        self.agents: list[dict] = []

    async def add_agents(self, spec: dict) -> None:
        self.agents.append(dict(spec))


class SimClockEnvironment(Environment):
    """Sim-clock environment double for offline AS1 agents.

    Subclasses the vendor ``Environment`` but does not call its ``__init__``
    (no map data / simulator server). ``_tick`` is advanced only by
    :meth:`set_tick` from the M5 ``elapsed_s`` — one authoritative clock.
    ``get_datetime``/``get_tick``/``sense``/``sense_aoi`` are the inherited
    real implementations. Mobility (``add_person``/``get_person``/
    ``reset_person_position``) and economy binding are recorded no-ops.
    """

    def __init__(
        self,
        *,
        start_tick: int = 8 * 60 * 60,
        weather: str = "The weather is cold and clear",
        temperature: str = "The temperature is 0C",
        workday: bool = True,
    ) -> None:
        self._tick = 0
        self._environment_config = EnvironmentConfig(
            start_tick=int(start_tick),
            weather=weather,
            temperature=temperature,
            workday=workday,
        )
        self._environment_prompt = self._environment_config.to_prompts()
        self._aoi_message: dict[int, dict[int, list[str]]] = {}
        self._positions: dict[int, dict] = {}
        self._economy_client = _NullEconomyClient()
        self._city_client = None
        self._added_persons: list[dict] = []

    # --- clock -------------------------------------------------------------
    def set_tick(self, tick: int) -> None:
        self._tick = int(tick)

    # --- motion / binding no-ops -------------------------------------------
    def set_person_motion(
        self, person_id: int, aoi_id: int, status: int = 0
    ) -> None:
        self._positions[int(person_id)] = {
            "position": {"aoi_position": {"aoi_id": int(aoi_id)}},
            "status": int(status),
        }

    async def get_person(self, person_id: int) -> dict:
        motion = self._positions.get(
            int(person_id),
            {"position": {"aoi_position": {"aoi_id": 0}}, "status": 0},
        )
        return {"person": {"motion": dict(motion)}}

    async def add_person(self, dict_person: dict) -> None:
        self._added_persons.append(dict(dict_person))

    async def reset_person_position(
        self, person_id: int, aoi_id: int
    ) -> None:
        self.set_person_motion(person_id, aoi_id)


DEFAULT_AS1_PLAN = {
    "target": "Stay at home",
    "steps": [
        {"intention": "Rest at home", "type": "other"},
        {"intention": "Quiet leisure activity", "type": "other"},
    ],
}


class ScriptedAS1LLM(LLM):
    """Scripted offline LLM double for the vendored AS1 stack.

    Subclasses ``agentsociety.llm.LLM`` so ``AgentToolbox`` validation holds,
    but never builds Ray actors or HTTP clients. ``atext_request`` records
    the dialog (tagged with the agent id set via :attr:`current_agent`) and
    delegates the reply to ``handler``. The default handler routes on prompt
    content (needs init / guidance / plan / cognition / the comfort-decision
    marker) and returns deterministic JSON.
    """

    COMFORT_MARKER = "AS1_COMFORT_CONTROL_DECISION"

    def __init__(
        self,
        *,
        handler: Optional[Callable[[str, dict], str]] = None,
        comfort_decision: Optional[dict] = None,
        guidance_option: str = "Stay at home",
        plan: Optional[dict] = None,
    ) -> None:
        # deliberately not super().__init__: no configs, no Ray actors
        self.handler = handler
        self.comfort_decision = comfort_decision or {
            "action_type": "request_local_setpoint",
            "requested_value": 21.0,
            "reason": "scripted comfort decision",
        }
        self.guidance_option = guidance_option
        self.plan = plan or DEFAULT_AS1_PLAN
        self.current_agent: str | None = None
        self.requests: list[dict] = []
        self._log_list: list[dict] = []
        self.prompt_tokens_used = 0
        self.completion_tokens_used = 0

    async def atext_request(
        self,
        dialog,
        response_format=NOT_GIVEN,
        temperature=1,
        max_tokens=None,
        top_p=None,
        frequency_penalty=None,
        presence_penalty=None,
        timeout=300.0,
        retries=10,
        tools=NOT_GIVEN,
        tool_choice=NOT_GIVEN,
        thinking=NOT_GIVEN,
        provider_options=NOT_GIVEN,
    ):
        text = "\n".join(str(m.get("content", "")) for m in dialog)
        self.requests.append(
            {
                "agent": self.current_agent,
                "dialog": [
                    {"role": m.get("role"), "content": m.get("content")}
                    for m in dialog
                ],
            }
        )
        if self.handler is not None:
            return self.handler(text, {"response_format": response_format})
        return self._default_response(text)

    def _default_response(self, text: str) -> str:
        if self.COMFORT_MARKER in text:
            return json.dumps(self.comfort_decision)
        if "satisfaction initialization" in text:
            return json.dumps(
                {
                    "current_satisfaction": {
                        "hunger_satisfaction": 0.8,
                        "energy_satisfaction": 0.7,
                        "safety_satisfaction": 0.9,
                        "social_satisfaction": 0.6,
                    }
                }
            )
        if "Guidance Options" in text:
            return json.dumps(
                {
                    "selected_option": self.guidance_option,
                    "evaluation": {
                        "attitude": 0.8,
                        "subjective_norm": 0.7,
                        "perceived_control": 0.9,
                        "reasoning": "scripted guidance selection",
                    },
                }
            )
        if "execution steps" in text or '"plan"' in text:
            return json.dumps({"plan": self.plan})
        if "evaluation system" in text and "satisfaction" in text:
            return json.dumps(
                {
                    "hunger_satisfaction": 0.9,
                    "energy_satisfaction": 0.8,
                    "safety_satisfaction": 0.9,
                    "social_satisfaction": 0.6,
                }
            )
        if "attitude towards topic" in text or (
            "attitude" in text and "0-10" in text
        ):
            return json.dumps({"attitude": 5})
        if "emotion intensities" in text:
            return json.dumps(
                {
                    "sadness": 5,
                    "joy": 5,
                    "fear": 5,
                    "disgust": 5,
                    "anger": 5,
                    "surprise": 5,
                    "conclusion": "I feel steady.",
                    "word": "Relief",
                }
            )
        if '"thought"' in text or "thoughts and feelings" in text:
            return json.dumps({"thought": "All is well."})
        return "I feel fine."


class _AgentLoop:
    """Private event loop on a daemon thread.

    All AS1 memory/block calls run on this single loop so the vendor
    ``asyncio.Lock`` objects are always used from one thread. Sync protocol
    methods (:meth:`run`) block until the coroutine finishes; the async
    ``decide`` path uses :meth:`arun` so agent code still executes here.
    """

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, daemon=True, name="as1-agent-loop"
        )
        self._thread.start()

    def run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    async def arun(self, coro):
        return await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(coro, self._loop)
        )

    def close(self) -> None:
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# persona records
# ---------------------------------------------------------------------------


def load_persona_records(cfg: PersonaConfig) -> dict[str, dict]:
    """Load full persona records keyed by ``str(id)``.

    Unlike ``load_personas`` (which keeps only id/name/biography) this keeps
    the whole record — age/gender/education/occupation/income feed the AS1
    agent profile attributes. ``texts`` mode produces minimal records
    carrying only the biography.
    """
    if cfg.texts is not None and cfg.path is not None:
        raise ValueError("persona config takes either `texts` or `path`")
    if cfg.texts is not None:
        return {
            str(pid): {
                cfg.id_field: str(pid),
                cfg.text_field: text,
            }
            for pid, text in cfg.texts.items()
        }
    if cfg.path is None:
        return {}
    from pathlib import Path

    records = json.loads(Path(cfg.path).read_text(encoding="utf-8"))
    if not isinstance(records, list):
        raise ValueError(
            f"persona file {cfg.path} must contain a JSON list of records"
        )
    out: dict[str, dict] = {}
    for rec in records:
        if not isinstance(rec, dict) or cfg.id_field not in rec:
            continue
        out[str(rec[cfg.id_field])] = rec
    return out


# ---------------------------------------------------------------------------
# snapshot JSON helpers
# ---------------------------------------------------------------------------


def _jsonable(v: Any) -> Any:
    """JSON-safe transform for memory.status values (lossy for exotics)."""
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    if isinstance(v, deque):
        return {
            "__deque__": {
                "maxlen": v.maxlen,
                "items": [_jsonable(x) for x in v],
            }
        }
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, (set, frozenset)):
        return {"__set__": [_jsonable(x) for x in sorted(v, key=repr)]}
    return {"__repr__": f"{type(v).__name__}:{v!r}"}


def _from_jsonable(v: Any) -> Any:
    if isinstance(v, dict):
        if "__deque__" in v:
            spec = v["__deque__"]
            return deque(
                [_from_jsonable(x) for x in spec["items"]],
                maxlen=spec.get("maxlen"),
            )
        if "__set__" in v:
            return {_from_jsonable(x) for x in v["__set__"]}
        if "__repr__" in v:
            return v["__repr__"]  # lossy by design (documented boundary)
        return {k: _from_jsonable(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_from_jsonable(x) for x in v]
    return v


def _int_or_none(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _float_or_none(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _extract_json_object(text: str) -> dict | None:
    """First balanced ``{...}`` span parsed as JSON; None on failure."""
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        out = json.loads(text[start : end + 1])
    except (ValueError, TypeError):
        return None
    return out if isinstance(out, dict) else None


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


@dataclass
class AS1PolicyConfig:
    """Versioned parameters for the AS1-backed resident policy."""

    policy_version: str = POLICY_VERSION
    # persona source (strict: every profile person_id must resolve a record)
    persona: PersonaConfig | None = None
    # comfort/DR due-checkpoint parameters — shared with LLMResidentPolicy
    comfort: ComfortPolicyConfig = field(default_factory=ComfortPolicyConfig)
    # vendor SocietyAgentConfig overrides (e.g. enable_cognition,
    # reflection_policy)
    agent_params: dict[str, Any] = field(default_factory=dict)
    # AOI ids used for the offline sim environment
    home_aoi_base: int = 1000
    work_aoi_base: int = 2000


class AS1PersonaError(ValueError):
    """Persona coverage failure — raised at reset(), never silently skipped."""


# ---------------------------------------------------------------------------
# the policy
# ---------------------------------------------------------------------------


class AS1ResidentPolicy:
    """ResidentPolicy protocol implementation over real AS1 EnergyAgents.

    Seam choice: a single policy class (not a separate source+policy pair).
    The contract gives the policy the obs -> Decision path and the behavior
    source the frame path; keeping the AS1 agents inside the policy mirrors
    ``LLMResidentPolicy`` one-for-one so ``make_policy``/``run_closed_loop``
    treat it as a drop-in. The agents' own activity planning still advances
    in parallel (``forward()`` runs the real Needs/Plan blocks) and is
    exposed via :meth:`as1_activity` + ``memory.status["as1_activity"]`` /
    ``["is_at_home"]``; BehaviorFrames still come from the configured source
    this round (documented limitation — occupancy truth for physics stays
    with the archived/configured source).
    """

    policy_kind = PolicyKind.LLM  # contract kind for LLM-driven residents

    def __init__(
        self,
        config: AS1PolicyConfig | None = None,
        *,
        llm: ScriptedAS1LLM | None = None,
        environment: SimClockEnvironment | None = None,
        embedding: DeterministicSparseEmbedding | None = None,
        run_id: str = "run",
    ) -> None:
        self.config = config or AS1PolicyConfig()
        self.run_id = run_id
        self._loop = _AgentLoop()
        self.llm = llm or ScriptedAS1LLM()
        self.environment = environment or SimClockEnvironment()
        self._embedding = embedding or DeterministicSparseEmbedding()
        self._toolbox = AgentToolbox(
            llm=self.llm,
            environment=self.environment,
            messager=None,
            embedding=self._embedding,
            database_writer=None,
        )
        self._persona_records: dict[str, dict] = (
            load_persona_records(self.config.persona)
            if self.config.persona is not None
            else {}
        )
        self._agents: dict[str, EnergyAgent] = {}
        self._persons: dict[str, _PersonState] = {}
        self._last_obs: dict[str, PersonObservation] = {}
        self._last_schedule: DecisionSchedule | None = None
        self._calendar_synced = False
        self._closed = False

    # -- construction ------------------------------------------------------

    def reset(self, profiles: Any, seed_spec: Any) -> None:
        """Build one real EnergyAgent per profile person (strict personas)."""
        ids = _extract_profile_ids(profiles)
        if ids is None:
            raise AS1PersonaError(
                "profiles payload carries no recognizable person ids; "
                "cannot construct AS1 agents"
            )
        if self.config.persona is not None:
            pcfg = self.config.persona
            profile_ns = getattr(profiles, "id_namespace", None)
            if profile_ns is None and isinstance(profiles, dict):
                profile_ns = profiles.get("id_namespace")
            if (
                pcfg.id_namespace
                and profile_ns
                and str(pcfg.id_namespace) != str(profile_ns)
            ):
                raise AS1PersonaError(
                    f"persona id_namespace {pcfg.id_namespace!r} does not "
                    f"match profiles id_namespace {profile_ns!r}"
                )
            missing = sorted(set(ids) - set(self._persona_records))
            if missing and pcfg.on_missing == "error":
                raise AS1PersonaError(
                    f"persona id mismatch: profiles reference {missing} "
                    "with no record in the persona source "
                    "(on_missing='error')"
                )
        self._persons = {}
        self._agents = {}
        for pid in sorted(ids):
            self._loop.run(self._build_agent(pid))

    async def _build_agent(self, person_id: str) -> None:
        rec = self._persona_records.get(person_id, {})
        idx = len(self._agents) + 1
        home_aoi = self.config.home_aoi_base + idx
        work_aoi = self.config.work_aoi_base + idx

        def choice(key: str, default: Any) -> ChoiceDistribution:
            v = rec.get(key, default)
            return ChoiceDistribution(choices=[v])

        age = _int_or_none(rec.get("age"))
        dists = {
            "name": choice("name", f"resident-{person_id}"),
            "gender": choice("gender", "unknown"),
            "age": ChoiceDistribution(choices=[age if age is not None else 40]),
            "education": choice("education", "unknown"),
            "occupation": choice("occupation", "unknown"),
            "marriage_status": choice("marriage_status", "unknown"),
            "home_aoi_id": ChoiceDistribution(choices=[home_aoi]),
            "work_aoi_id": ChoiceDistribution(choices=[work_aoi]),
        }
        memory_config = EnergyAgent.with_energy_memory_config(dists)
        memory = Memory(
            environment=self.environment,
            embedding=self._embedding,
            memory_config=memory_config,
        )
        params = SocietyAgentConfig.model_validate(
            dict(self.config.agent_params)
        )
        agent = EnergyAgent(
            id=idx,
            name=str(rec.get("name") or f"resident-{person_id}"),
            toolbox=self._toolbox,
            memory=memory,
            agent_params=params,
            blocks=None,
        )
        # persona channel: verbatim biography + profile fields from the
        # agentsV3 record (variant 'original'; never rewritten).
        verbatim: dict[str, Any] = {}
        for k in (
            "background_story",
            "name",
            "gender",
            "education",
            "occupation",
            "personality",
            "consumption",
            "marriage_status",
            "residence",
            "skill",
        ):
            if isinstance(rec.get(k), str) and rec[k].strip():
                verbatim[k] = rec[k]
        if age is not None:
            verbatim["age"] = age
        income = _float_or_none(rec.get("income"))
        if income is not None:
            verbatim["income"] = income
        for k, v in verbatim.items():
            await memory.status.update(k, v)
        self.environment.set_person_motion(agent.id, home_aoi)
        await agent.init()
        await memory.initialize_embeddings()
        agent._comfort_decision_hook = self._make_comfort_hook(person_id)
        self._agents[person_id] = agent

    # -- comfort decision hook (injected seam, vendor calls it) -------------

    def _allowed_actions_status(self, permissions: Iterable) -> list[str]:
        permitted = {ActionType(str(a)) for a in permissions or []}
        allowed = permitted & ROUND1_ACTIONS
        if self.config.comfort.enable_equipment_actions:
            allowed |= permitted & EQUIPMENT_GATED_ACTIONS
        allowed.add(ActionType.HOLD)
        return sorted(a.value for a in allowed)

    def _make_comfort_hook(self, person_id: str):
        """Injected ``_comfort_decision_hook`` for one agent.

        The hook runs inside the real ``comfort_dr_checkpoint``. It reads
        the comfort state the bridge wrote into ``memory.status``, asks the
        (scripted-or-real) LLM for a control decision with the resident's
        verbatim biography in the dialog, and returns the
        ``pending_control_request`` dict the checkpoint stores.
        """

        async def hook(agent) -> dict | None:
            status = agent.memory.status
            story = await status.get("background_story", "")
            indoor = await status.get("indoor_temperature_C", None)
            low = await status.get("comfort_low_C", None)
            high = await status.get("comfort_high_C", None)
            sensation = await status.get("thermal_sensation", "neutral")
            discomfort = await status.get("discomfort_duration_s", 0)
            setpoint = await status.get("requested_setpoint_C", None)
            perms = await status.get("control_permissions", [])
            dr_event = await status.get("dr_event", {})
            flags = await status.get("comfort_trigger_flags", [])
            allowed = self._allowed_actions_status(perms)
            day, t = self.environment.get_datetime(format_time=True)
            user = (
                f"{ScriptedAS1LLM.COMFORT_MARKER}\n"
                f"Resident background:\n{story}\n\n"
                f"Current situation (day {day} {t}):\n"
                f"- Indoor temperature: {indoor} degC\n"
                f"- Comfort band: {low} .. {high} degC\n"
                f"- Thermal sensation: {sensation}\n"
                f"- Continuous discomfort: {discomfort} s\n"
                f"- Requested setpoint: {setpoint} degC\n"
                f"- DR event: {json.dumps(dr_event, default=str)}\n"
                f"- Trigger flags: {', '.join(map(str, flags))}\n"
                f"- Permitted actions: {', '.join(allowed)}\n\n"
                "Choose ONE permitted action. Respond in JSON, e.g. "
                '{"action_type": "request_local_setpoint", '
                '"requested_value": 21.0, "unit": "degC", '
                '"reason": "too cold"} '
                'or {"action_type": "hold", "reason": "comfortable"}.'
            )
            resp = await agent.llm.atext_request(
                [{"role": "user", "content": user}],
                response_format={"type": "json_object"},
            )
            parsed = _extract_json_object(str(resp))
            if not parsed:
                return None
            action = parsed.get("action_type")
            if action not in allowed:
                return None  # out-of-scope answer: due flag stays, retry later
            req: dict[str, Any] = {
                "action_type": action,
                "reason_code": "as1_comfort_decision",
                "note": str(parsed.get("reason", ""))[:240] or None,
            }
            if parsed.get("requested_value") is not None:
                req["requested_value"] = float(parsed["requested_value"])
            if parsed.get("unit") is not None:
                req["unit"] = str(parsed["unit"])
            elif action == ActionType.REQUEST_LOCAL_SETPOINT.value:
                req["unit"] = "degC"
            return req

        return hook

    # -- protocol: advance ---------------------------------------------------

    def advance(self, observations: ObservationBatch) -> DecisionSchedule:
        """Write obs into agent memory + comfort flags; return due schedule.

        Cheap per-checkpoint update (no agent forward, no LLM). Runs on the
        private agent loop because ``memory.status`` writes are async.
        """
        schedule = self._loop.run(self._advance_async(observations))
        self._last_schedule = schedule
        return schedule

    async def _advance_async(
        self, observations: ObservationBatch
    ) -> DecisionSchedule:
        self._sync_clock(observations)
        for p in observations.persons:
            agent = self._agents.get(p.person_id)
            if agent is None:
                raise KeyError(
                    f"no AS1 agent for person {p.person_id!r}; profiles/"
                    "persona coverage is established at reset()"
                )
            fields = observation_to_status_fields(p)
            for k, v in fields.items():
                await agent.memory.status.update(k, v)
            self._last_obs[p.person_id] = p

        due, reasons_by, next_due = _compute_due_schedule(
            self._persons, self.config.comfort, observations
        )
        # coordinator flags: merge (do not clobber flags the agent is
        # already carrying, e.g. an unconsumed plan_finished).
        for pid in due:
            agent = self._agents[pid]
            status = agent.memory.status
            existing = (
                await status.get("comfort_trigger_flags", []) or []
            )
            merged = list(dict.fromkeys(list(existing) + reasons_by[pid]))
            await status.update("comfort_trigger_flags", merged)
            await status.update("comfort_decision_due", True)
        return DecisionSchedule(
            due_person_ids=due,
            next_due_s=next_due,
            reason_codes=reasons_by,
        )

    def _sync_clock(self, observations: ObservationBatch) -> None:
        """One authoritative clock: M5 elapsed_s + scenario.calendar_start."""
        if not self._calendar_synced:
            ct = observations.calendar_time
            if ct:
                dt = datetime.fromisoformat(str(ct))
                self.environment._environment_config.start_tick = (
                    dt.hour * 3600 + dt.minute * 60 + dt.second
                )
                self.environment._environment_prompt = (
                    self.environment._environment_config.to_prompts()
                )
            self._calendar_synced = True
        self.environment.set_tick(observations.elapsed_s)

    # -- protocol: decide ----------------------------------------------------

    async def decide(self, observations: ObservationBatch) -> DecisionBatch:
        """Run each due agent's real forward(); harvest pending requests."""
        return await self._loop.arun(self._decide_async(observations))

    async def _decide_async(
        self, observations: ObservationBatch
    ) -> DecisionBatch:
        cfg = self.config.comfort
        decisions: list[Decision] = []
        for p in observations.persons:
            agent = self._agents.get(p.person_id)
            if agent is None:
                continue
            st = self._persons.setdefault(p.person_id, _PersonState())
            request_id = (
                f"{observations.run_id}:{p.person_id}:"
                f"{observations.snapshot_id}"
            )
            self.llm.current_agent = p.person_id
            try:
                # real path: before_forward (context + motion sync) ->
                # forward (reflection -> comfort_dr_checkpoint -> needs ->
                # plan -> step execution -> cognition) -> status_summary.
                await agent.run()
                await self._reflect_activity(agent)
                request = (
                    await agent.memory.status.get(
                        "pending_control_request", {}
                    )
                    or {}
                )
                if not request:
                    # no pending request: triggers stay pending; short
                    # retry backoff mirrors the LLM policy's failure path.
                    st.retry_not_before_elapsed_s = (
                        observations.elapsed_s + cfg.retry_backoff_s
                    )
                    continue
                await agent.memory.status.update(
                    "pending_control_request", {}
                )
                decision = pending_request_to_decision(
                    request, obs=observations, person=p,
                    policy_kind=self.policy_kind,
                )
            except Exception as e:  # noqa: BLE001 - surfaced as deferred
                decisions.append(
                    self._deferred(
                        p, observations, request_id,
                        f"as1_error:{type(e).__name__}",
                    )
                )
                st.retry_not_before_elapsed_s = (
                    observations.elapsed_s + cfg.retry_backoff_s
                )
                continue
            decisions.append(decision)
            _consume_decision_triggers(
                st, decision.action_type, p, observations, cfg
            )
        return DecisionBatch(
            schema_version=CONTRACT_VERSION,
            run_id=observations.run_id,
            tick_id=observations.tick_id,
            elapsed_s=observations.elapsed_s,
            snapshot_id=observations.snapshot_id,
            decisions=decisions,
        )

    async def _reflect_activity(self, agent) -> None:
        """Expose the agent's own plan state in memory.status fields."""
        status = agent.memory.status
        plan = await status.get("current_plan", {}) or {}
        steps = plan.get("steps", []) or []
        idx = int(plan.get("index", 0) or 0)
        current = steps[idx] if 0 <= idx < len(steps) else {}
        intention = current.get("intention") or plan.get("target") or "idle"
        home = await status.get("home", {}) or {}
        position = await status.get("position", {}) or {}
        is_home = bool(
            "aoi_position" in position
            and position.get("aoi_position") == home.get("aoi_position")
        )
        await status.update("as1_activity", str(intention))
        await status.update("is_at_home", is_home)

    def _deferred(
        self,
        p: PersonObservation,
        obs: ObservationBatch,
        request_id: str,
        reason_code: str,
    ) -> Decision:
        return Decision(
            request_id=request_id,
            person_id=p.person_id,
            household_id=p.household_id,
            action_type=ActionType.HOLD,
            effective_from_s=obs.elapsed_s,
            reason_code=reason_code,
            policy_kind=self.policy_kind,
            decision_status=DecisionStatus.DEFERRED,
        )

    # -- activity surface (spec item f) ---------------------------------------

    async def as1_activity(self) -> dict[str, dict[str, Any]]:
        """Current plan activity/presence per person from real plan state.

        Exposed for observability this round; BehaviorFrames still come from
        the configured source. A future BehaviorSource adapter can consume
        this mapping to put AS1 activity + occupancy into the frame.
        """
        out: dict[str, dict[str, Any]] = {}
        for pid, agent in self._agents.items():
            status = agent.memory.status
            plan = await status.get("current_plan", {}) or {}
            steps = plan.get("steps", []) or []
            idx = int(plan.get("index", 0) or 0)
            current = steps[idx] if 0 <= idx < len(steps) else {}
            out[pid] = {
                "activity": current.get("intention")
                or plan.get("target")
                or "idle",
                "plan_target": plan.get("target"),
                "is_at_home": await status.get("is_at_home", False),
                "presence": await status.get("presence", None),
            }
        return out

    # -- protocol: feedback --------------------------------------------------

    def ingest_feedback(self, feedback: FeedbackBatch) -> None:
        """Write outcomes/comfort back into agent memory.status."""
        self._loop.run(self._ingest_async(feedback))

    async def _ingest_async(self, feedback: FeedbackBatch) -> None:
        for outcome in feedback.action_outcomes:
            pid = outcome.requested_action.person_id
            agent = self._agents.get(pid)
            if agent is None:
                continue
            st = self._persons.setdefault(pid, _PersonState())
            st.last_outcome_status = outcome.status.value
            await agent.memory.status.update(
                "last_action_outcome",
                {
                    "request_id": outcome.request_id,
                    "status": outcome.status.value,
                    "reason_code": outcome.reason_code,
                },
            )
        for fp in feedback.persons:
            agent = self._agents.get(fp.person_id)
            if agent is None:
                continue
            if fp.indoor_temperature_C is not None:
                await agent.memory.status.update(
                    "indoor_temperature_C", fp.indoor_temperature_C
                )
            if fp.comfort_state is not None:
                await agent.memory.status.update(
                    "discomfort_duration_s",
                    fp.comfort_state.continuous_discomfort_s,
                )
            if fp.comfort_reference is not None:
                await agent.memory.status.update(
                    "comfort_low_C", fp.comfort_reference.low_C
                )
                await agent.memory.status.update(
                    "comfort_high_C", fp.comfort_reference.high_C
                )
            if fp.current_applied_control is not None:
                await agent.memory.status.update(
                    "current_applied_control",
                    fp.current_applied_control.model_dump(),
                )
            await agent.memory.status.update(
                "dr_event",
                fp.dr_event.model_dump()
                if fp.dr_event is not None
                else {},
            )

    # -- snapshot / restore ---------------------------------------------------

    def snapshot(self) -> dict:
        agents: dict[str, Any] = {}
        for pid, agent in self._agents.items():
            nb = agent.needs_block
            stream = agent.memory.stream
            agents[pid] = {
                "agent_id": agent.id,
                "step_count": agent.step_count,
                "status": _jsonable(dict(agent.memory.status._data)),
                "needs_block": {
                    "initialized": nb.initialized,
                    "now_day": nb.now_day,
                    "last_evaluation_time": nb.last_evaluation_time,
                    "need_work": nb.need_work,
                    "need_to_do": nb._need_to_do,
                    "need_to_do_checked": nb._need_to_do_checked,
                },
                "stream": {
                    "counter": stream._memory_id_counter,
                    "nodes": [
                        {
                            "topic": n.topic,
                            "day": n.day,
                            "t": n.t,
                            "location": n.location,
                            "description": n.description,
                            "cognition_id": n.cognition_id,
                            "id": n.id,
                        }
                        for n in stream._memories
                    ],
                },
            }
        return {
            "policy_version": self.config.policy_version,
            "persons": {
                pid: {
                    "last_decision_elapsed_s": st.last_decision_elapsed_s,
                    "responded_dr": dict(st.responded_dr),
                    "seen_events": sorted(st.seen_events),
                    "responded_outcomes": sorted(st.responded_outcomes),
                    "last_outcome_status": st.last_outcome_status,
                    "retry_not_before_elapsed_s": (
                        st.retry_not_before_elapsed_s
                    ),
                }
                for pid, st in self._persons.items()
            },
            "agents": agents,
            "environment": {
                "tick": self.environment._tick,
                "start_tick": self.environment._environment_config.start_tick,
            },
            "calendar_synced": self._calendar_synced,
        }

    def restore(self, state: dict) -> None:
        self._loop.run(self._restore_async(state))

    async def _restore_async(self, state: dict) -> None:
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
        env = state.get("environment") or {}
        if env.get("start_tick") is not None:
            self.environment._environment_config.start_tick = int(
                env["start_tick"]
            )
            self.environment._environment_prompt = (
                self.environment._environment_config.to_prompts()
            )
        if env.get("tick") is not None:
            self.environment.set_tick(int(env["tick"]))
        self._calendar_synced = bool(state.get("calendar_synced", True))

        for pid, raw in (state.get("agents") or {}).items():
            agent = self._agents.get(pid)
            if agent is None:
                continue
            status_data = raw.get("status") or {}
            agent.memory.status._data.clear()
            agent.memory.status._data.update(
                {k: _from_jsonable(v) for k, v in status_data.items()}
            )
            agent.step_count = int(raw.get("step_count", agent.step_count))
            nb = raw.get("needs_block") or {}
            for attr, key in (
                ("initialized", "initialized"),
                ("now_day", "now_day"),
                ("last_evaluation_time", "last_evaluation_time"),
                ("need_work", "need_work"),
                ("_need_to_do", "need_to_do"),
                ("_need_to_do_checked", "need_to_do_checked"),
            ):
                if key in nb:
                    setattr(agent.needs_block, attr, nb[key])
            stream = raw.get("stream") or {}
            nodes = stream.get("nodes")
            if nodes is not None:
                agent.memory.stream._memories = deque(
                    [MemoryNode(**n) for n in nodes],
                    maxlen=agent.memory.stream._memories.maxlen,
                )
            if stream.get("counter") is not None:
                agent.memory.stream._memory_id_counter = int(
                    stream["counter"]
                )

    # -- lifecycle ------------------------------------------------------------

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._loop.close()
