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
  - ``_CompatVectorStore`` / ``_StreamCompatVectorStore``: subclasses of the
    vendor ``VectorStore`` installed in place of the default instances at
    agent build time. They only adapt the query call to the installed
    qdrant-client (``models.NamedSparseVector`` + ``client.search`` were
    removed in qdrant-client >= 1.16; the subclass detects the API and uses
    ``client.query_points(query=SparseVector, using="text-sparse")``) and,
    for the stream store only, tag indexed docs with ``type: "stream"`` —
    the tag ``StreamMemory.search`` filters on but ``StreamMemory.add``
    never writes (latent vendor mismatch; without it the type filter
    excludes every stream doc). No vendor file is edited.

Persona channel: agents are built from real ``agentsV3.json`` records
(id/name/gender/age/education/occupation/income/background_story); the
biography is written into ``memory.status["background_story"]`` verbatim
(variant ``original``). The injected comfort hook includes that biography in
its outbound LLM dialog, so captured requests prove per-resident persona
routing (D15).

Tick structure (review R2-01): ``advance()`` is invoked by the coordinator
once per sim tick. It (a) captures the pre-forward activity view that
:meth:`as1_frame` serves, (b) runs every agent's real ``run()``/``forward()``
— plan check/update, step execution, needs/cognition — unconditionally, and
(c) computes the cheap comfort/DR due schedule. The due flag now gates only
the EXPENSIVE comfort dialog inside the vendor ``comfort_dr_checkpoint``
(``comfort_decision_due``/``comfort_trigger_flags``), never whether
``forward()`` runs: ``step_count`` advances every sim tick regardless of
comfort state. ``decide()`` is the harvest path: it converts each due
person's ``pending_control_request`` into a contract Decision — it never
re-runs ``forward()``.

Failed one-shot events (review R2-03): when a due-reason source (one-shot
event, DR offer, trigger) yields a failed comfort call — timeout, error or
no well-formed decision — the offer is NOT consumed. It persists in
``_PersonState.pending_offer`` with a stable ``request_id`` (reused on every
retry, giving resolver-level idempotence), a ``retry_after_s`` backoff
(``ComfortPolicyConfig.retry_backoff_s``) and an attempt counter capped by
``ComfortPolicyConfig.max_attempts``. Exhausted offers are reported via
``policy.coordinator_failures`` and their trigger events consumed so the
run can terminate; the runner is expected to mark the run degraded.
Pending (not yet exhausted) offers survive ``snapshot()``/``restore()``
so a resumed run keeps retrying.

Snapshot boundary: ``snapshot()``/``restore()`` round-trip the full
``memory.status`` data dict, ``step_count``, ``NeedsBlock``/``PlanBlock``
scalar cursors, the stream-memory nodes + id counter, per-person
``_PersonState`` (incl. pending offers) and ``coordinator_failures``. The
agent ``context`` DotDict is NOT serialized (rebuilt by ``before_forward``
every forward); the Qdrant ANN index is NOT serialized but IS rebuilt on
restore by re-embedding every restored stream node's description with the
same tags ``StreamMemory.add`` writes. Non-JSON values (e.g. ``deque``) are
tagged; anything else degrades to a repr string.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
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
    BehaviorFrame,
    HouseholdBehavior,
    ObservationBatch,
    OccupancySemantics,
    OutcomeStatus,
    PersonObservation,
    PolicyKind,
    SourceKind,
)
from ..adapters.activity_map import PRESENCE, ActivityMapper
from ..survey_feedback.rng import derive_seed
from .as1_bridge import (
    observation_to_status_fields,
    pending_request_to_decision,
)
from .persona import PersonaConfig
from .policy import (
    ComfortPolicyConfig,
    DR_PROTOCOL_ACTIONS,
    EQUIPMENT_GATED_ACTIONS,
    ROUND1_ACTIONS,
    _PersonState,
    _compute_due_schedule,
    _consume_decision_triggers,
    _extract_profile_ids,
    _update_responded_dr_from_outcome,
)

POLICY_VERSION = "as1-comfort-v0.1"

# Vendor imports — installed editable from vendor/agentsociety_v1.
import agentsociety._agent_rng as _agent_rng
from agentsociety.agent import AgentToolbox
from agentsociety.agent.distribution import ChoiceDistribution
from agentsociety.environment import Environment, EnvironmentConfig
from agentsociety.llm.llm import LLM
from agentsociety.memory import Memory
from agentsociety.memory.memory import MemoryNode
from agentsociety.utils.decorators import lock_decorator
from agentsociety.vectorstore import VectorStore
from agentsociety_community.agents.citizens.cityagent.energyagent import (
    EnergyAgent,
)
from agentsociety_community.agents.citizens.cityagent.sharing_params import (
    SocietyAgentConfig,
)
from fastembed import SparseTextEmbedding
from fastembed.sparse.sparse_embedding_base import SparseEmbedding
from openai import NOT_GIVEN
from qdrant_client.http import models as _qmodels

log = logging.getLogger("urban_energy.behavior.llm.as1_runtime")


# ---------------------------------------------------------------------------
# scripted offline doubles (LLM service, environment clock, embedding model)
# ---------------------------------------------------------------------------


async def _kv(status, key: str, default=None):
    """KVMemory.get tolerating absent keys.

    Vendor ``KVMemory.get(key, None)`` raises ``KeyError`` when the key is
    missing (only non-None defaults are honored). Optional reads must go
    through this helper instead.
    """
    try:
        return await status.get(key, default)
    except KeyError:
        return default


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


class _CompatVectorStore(VectorStore):
    """qdrant-client compatibility shim (vendor files untouched).

    The vendor ``VectorStore.similarity_search`` builds
    ``models.NamedSparseVector`` and calls ``client.search`` — both removed
    in qdrant-client >= 1.16 (installed: 1.19.x), where sparse queries use
    ``client.query_points(query=SparseVector, using=<sparse-name>)``. This
    subclass keeps every other vendor behavior (in-memory client,
    collection schema, ``add_documents``/``delete_documents``) and only
    re-implements the query call behind an API-detection branch. The
    ``@lock_decorator`` contract is preserved; the method is re-implemented
    rather than delegating to ``super()`` because the vendor lock is not
    reentrant.
    """

    @lock_decorator
    async def similarity_search(
        self,
        query: str,
        k: int = 4,
        filter: Optional[dict] = None,
    ) -> list[tuple[str, float, dict]]:
        query_embedding = list(self._embeddings.query_embed(query))[0]
        sparse = _qmodels.SparseVector(
            indices=query_embedding.indices.tolist(),
            values=query_embedding.values.tolist(),
        )
        must_conditions = []
        for key, value in (filter or {}).items():
            if isinstance(value, dict):
                must_conditions.append(
                    _qmodels.FieldCondition(
                        key=key,
                        range=_qmodels.Range(
                            gte=value.get("gte"),
                            lte=value.get("lte"),
                            gt=value.get("gt"),
                            lt=value.get("lt"),
                        ),
                    )
                )
            else:
                must_conditions.append(
                    _qmodels.FieldCondition(
                        key=key,
                        match=_qmodels.MatchValue(value=value),
                    )
                )
        if hasattr(_qmodels, "NamedSparseVector") and hasattr(
            self._client, "search"
        ):
            # legacy qdrant-client (vendor's original target)
            named_vector = _qmodels.NamedSparseVector(
                name="text-sparse", vector=sparse
            )
            hits = self._client.search(
                collection_name=self._collection_name,
                query_vector=named_vector,
                limit=k,
                query_filter=_qmodels.Filter(must=must_conditions),
            )
        else:
            resp = self._client.query_points(
                collection_name=self._collection_name,
                query=sparse,
                using="text-sparse",
                query_filter=_qmodels.Filter(must=must_conditions),
                limit=k,
            )
            hits = resp.points
        results = []
        for hit in hits:
            if hit.payload is None:
                continue
            results.append(
                (
                    hit.payload.get("content", ""),
                    hit.score,
                    {
                        k_: v
                        for k_, v in hit.payload.items()
                        if k_ != "content"
                    },
                )
            )
        return results


class _StreamCompatVectorStore(_CompatVectorStore):
    """Stream-memory store: additionally tags docs ``type: "stream"``.

    ``StreamMemory.search`` filters on ``type == "stream"`` but the vendor
    ``StreamMemory.add`` only tags ``topic``/``day``/``time`` — on this
    qdrant-client version a missing payload key fails the ``must``
    condition, so un-tagged docs are unsearchable. The stream store only
    ever holds stream docs, so injecting the tag is a truthful fix of the
    latent vendor mismatch, not a semantic change.
    """

    async def add_documents(self, documents, extra_tags=None,
                            document_ids=None):
        tags = {"type": "stream"}
        if extra_tags:
            tags.update(extra_tags)
        return await super().add_documents(
            documents, extra_tags=tags, document_ids=document_ids)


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

def _bind_dr_event_id(
    decision: Decision, request: dict, person: PersonObservation
) -> Decision:
    """Bind a DR protocol decision to the published event id.

    The observation's published ``dr_event`` is the authoritative binding;
    the agent's own ``dr_event_id`` JSON field is only a fallback when no
    event is currently published.
    """
    if decision.action_type not in DR_PROTOCOL_ACTIONS:
        return decision
    event_id = (
        person.dr_event.event_id
        if person.dr_event is not None
        else request.get("dr_event_id")
    )
    if event_id is not None:
        decision.dr_event_id = str(event_id)
    return decision


# ---------------------------------------------------------------------------
# AS1 plan state -> canonical activity code mapping (as1_frame, R2-01)
# ---------------------------------------------------------------------------
#
# Canonical vocabulary: the codes of ``behavior/adapters/activity_map.py``
# (``PRESENCE`` keys: sleep, personal_care, cook, eat_home, dishwashing,
# laundry, cleaning, leisure_home, work_home, at_home_other, work_away,
# commute, eat_out, shopping, errands, social, leisure_out, exercise_out,
# travel, away_other, unknown). The AS1 intention text (current_plan step
# ``intention`` or plan ``target``) is mapped through the shared, declared
# ``ActivityMapper`` rule table — deterministic, conservative, no LLM:
# unmapped intentions yield "unknown", never fabricated precision.
#
# Position reconciliation: physical position (``memory.status["position"]``
# vs ``["home"]``, plus the "moving" status) is presence truth and wins over
# the code's declared presence prior:
#
#   | is_at_home | mapped code's prior | emitted code     |
#   |------------|---------------------|------------------|
#   | True       | away                | at_home_other    |
#   | False      | home / unknown      | away_other       |
#   | None       | any                 | mapped code      |
#
# A recoded row carries the ``position_override`` quality flag. The generic
# ``*_other`` codes record only the observed location — they fabricate no
# activity detail, and they keep ``person_activity`` consistent with the
# canonical presence vocabulary so away persons are never counted present.

# Declared non-HVAC load model (ASSUMPTION, not an appliance model):
# per-person average power by canonical activity code, applied only while
# the person is present. Away codes draw nothing at the home. ``unknown``
# falls back to ``default_activity_power_W``; the household row is computed
# ONCE here (never once per appliance).
DEFAULT_ACTIVITY_POWER_W: dict[str, float] = {
    "sleep": 40.0,
    "personal_care": 150.0,
    "cook": 1200.0,
    "eat_home": 150.0,
    "dishwashing": 800.0,
    "laundry": 800.0,
    "cleaning": 300.0,
    "leisure_home": 150.0,
    "work_home": 200.0,
    "at_home_other": 120.0,
    "work_away": 0.0,
    "commute": 0.0,
    "eat_out": 0.0,
    "shopping": 0.0,
    "errands": 0.0,
    "social": 0.0,
    "leisure_out": 0.0,
    "exercise_out": 0.0,
    "travel": 0.0,
    "away_other": 0.0,
    "unknown": 100.0,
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
        """Stop the loop, join the daemon thread, close the loop.

        Idempotent and safe from any thread except the loop's own; called
        from ``AS1ResidentPolicy.close`` on both normal and exception paths
        (runner ``finally``) so no private thread outlives the run.
        """
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except Exception:
            pass
        if self._thread.is_alive() and (
            threading.current_thread() is not self._thread
        ):
            self._thread.join(timeout=10.0)
        try:
            self._loop.close()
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
    # R2-01 as1_frame: declared non-HVAC load model (ASSUMPTION — tagged in
    # quality_flags, NOT a fabricated appliance model). Per-present-person
    # average power by canonical activity code, plus a standby baseline per
    # household; ``unknown``/unlisted codes use default_activity_power_W.
    activity_power_W: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_ACTIVITY_POWER_W)
    )
    base_load_W: float = 60.0
    default_activity_power_W: float = 100.0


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
    treat it as a drop-in.

    Activity surface (R2-01): every ``advance()`` runs each agent's real
    ``forward()`` — the AS1 plan/needs/cognition chain advances every sim
    tick whether or not a comfort decision is due. The live plan/position
    state is exposed two ways: the observational :meth:`as1_activity`, and
    :meth:`as1_frame` which emits a contract ``BehaviorFrame`` for the
    interval ``[elapsed_s, elapsed_s + dt_s)`` built from the activity in
    effect at interval start (the pre-forward state — no lookahead). The
    frame carries canonical activity codes (``activity_map.py`` PRESENCE
    vocabulary), count-semantics occupancy and a declared non-HVAC load
    model; the coordinator may source BehaviorFrames from it when the
    wiring selects online-AS1 activity. Fixed-activity replay
    (synthetic/archived sources) remains a first-class control mode —
    ``as1_frame`` is an additional surface, not a replacement.

    Failure surface (R2-03): ``coordinator_failures`` is a cumulative list
    of ``{person_id, reason_code, event_id, attempts}`` records — one per
    comfort offer that exhausted ``ComfortPolicyConfig.max_attempts``
    retries (or hit an unrecoverable error). The runner reads it after
    ``decide()``; a non-empty list means the run should not be reported
    clean. ``forward()``-level agent errors are recorded the same way
    with ``event_id=None``.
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
        # spawn the private loop LAST: anything above may raise, and the
        # caller can only close a policy this constructor actually returned
        # (R3-07 residual — a ctor failure must not leak the agent thread)
        self._loop = _AgentLoop()
        self._agents: dict[str, EnergyAgent] = {}
        self._persons: dict[str, _PersonState] = {}
        self._last_obs: dict[str, PersonObservation] = {}
        self._last_schedule: DecisionSchedule | None = None
        self._calendar_synced = False
        self._closed = False
        # R2-01: activity/frame surfaces. _pre_forward_activity caches the
        # activity view captured at the START of each advance() (before
        # that tick's forward) so as1_frame() reports the activity in
        # effect at interval start regardless of coordinator call order.
        self._activity_mapper = ActivityMapper()
        self._pre_forward_activity: dict[int, dict[str, dict]] = {}
        self._household_of: dict[str, str] = {}
        self._building_of: dict[str, str | None] = {}
        # R2-03: coordinator-visible failure records (see class docstring)
        self.coordinator_failures: list[dict[str, Any]] = []
        # R3-01: declared-seed-bound per-agent RNG streams. Derived in
        # reset() from (base_seed, replicate_id, person_id, "activity")
        # via the shared derive_seed helper (same one M4's survey policy
        # uses); every agent.run() executes inside that agent's ContextVar
        # stream so ambient random.seed / interleaving / resume order can
        # never change a resident's activity draws.
        self._replicate_id = "r000"
        self._base_seed = 0
        self._agent_rngs: dict[str, _agent_rng.AgentRng] = {}
        # populated by restore(): pids whose snapshot lacked rng state
        # (they keep fresh derived streams — flagged, never silent)
        self._rng_restore_notes: list[str] = []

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
            # strict persona coverage also rejects an EXISTING record whose
            # biography text is empty/blank — otherwise the agent silently
            # falls back to a default story (review R2 support item)
            empty = sorted(
                pid
                for pid in set(ids) - set(missing)
                if not (
                    isinstance(
                        self._persona_records.get(pid, {}).get(
                            pcfg.text_field
                        ),
                        str,
                    )
                    and str(
                        self._persona_records[pid][pcfg.text_field]
                    ).strip()
                )
            )
            if (missing or empty) and pcfg.on_missing == "error":
                detail = []
                if missing:
                    detail.append(
                        f"profiles reference {missing} with no record "
                        "in the persona source"
                    )
                if empty:
                    detail.append(
                        f"persona records {empty} carry an empty/blank "
                        f"{pcfg.text_field!r} text"
                    )
                raise AS1PersonaError(
                    "persona coverage failure: "
                    + "; ".join(detail)
                    + " (on_missing='error')"
                )
        # R3-01: consume the declared seed_spec — same tolerant parsing
        # as the survey_feedback policy (SeedSpec | dict | attrs object).
        if isinstance(seed_spec, dict):
            replicate_id = seed_spec.get("replicate_id", "r000")
            base_seed = int(seed_spec.get("base_seed", 0) or 0)
        else:
            replicate_id = getattr(seed_spec, "replicate_id", "r000")
            base_seed = int(getattr(seed_spec, "base_seed", 0) or 0)
        self._replicate_id = str(replicate_id)
        self._base_seed = base_seed
        self._agent_rngs = {}
        self._rng_restore_notes = []
        self._persons = {}
        self._agents = {}
        self._pre_forward_activity = {}
        self._household_of = {}
        self._building_of = {}
        # household/building membership is known at reset from the profile
        # records — the first as1_frame (before any advance) must already
        # produce real household rows, not flagged placeholders (verifier F1)
        profile_rows = (
            profiles.get("persons", []) if isinstance(profiles, dict)
            else list(profiles) if isinstance(profiles, list) else [])
        for rec in profile_rows:
            if isinstance(rec, dict):
                pid = str(rec.get("person_id") or "")
                if pid:
                    self._household_of[pid] = str(
                        rec.get("household_id") or pid)
                    self._building_of[pid] = rec.get("building_id")
        self.coordinator_failures = []
        self._calendar_synced = False
        for pid in sorted(ids):
            self._agent_rngs[pid] = self._new_agent_rng(pid)
            self._loop.run(self._build_agent(pid))

    def _new_agent_rng(self, person_id: str) -> _agent_rng.AgentRng:
        """Per-agent "activity" stream pair derived from the declared seed.

        Seeds come from the SHARED ``derive_seed`` helper (the same
        SHA-256 (base_seed, replicate_id, entity, purpose[, extra])
        derivation M4's survey_feedback policy uses) — never from ambient
        state, call order, or wall clock. ``random.Random`` takes the
        full 64-bit derived seed; ``numpy.random.RandomState`` is masked
        to its 32-bit seed domain.
        """
        seed_py = derive_seed(
            self._base_seed, self._replicate_id, person_id,
            "activity", "stdlib-random",
        )
        seed_np = (
            derive_seed(
                self._base_seed, self._replicate_id, person_id,
                "activity", "numpy-randomstate",
            )
            & 0xFFFFFFFF
        )
        return _agent_rng.AgentRng(
            py=random.Random(seed_py),
            np_random=np.random.RandomState(seed_np),
        )

    def _rng_for(self, person_id: str) -> _agent_rng.AgentRng:
        """Agent's RNG bundle; lazily derived if somehow missing."""
        rng = self._agent_rngs.get(person_id)
        if rng is None:
            rng = self._new_agent_rng(person_id)
            self._agent_rngs[person_id] = rng
        return rng

    async def _build_agent(self, person_id: str) -> None:
        # The build path itself draws (distribution sampling + the
        # work_skill choice in memory_config_societyagent) — bind it to
        # the same per-agent stream so construction is order-free too.
        with _agent_rng.use_agent_rng(self._rng_for(person_id)):
            await self._build_agent_inner(person_id)

    async def _build_agent_inner(self, person_id: str) -> None:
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
        # qdrant-client compat shim: replace the vendor vector stores with
        # subclasses that speak the installed query API (no vendor edits).
        # The stream store additionally tags docs ``type: "stream"`` so the
        # vendor search filter can match them (see _StreamCompatVectorStore).
        memory.stream._vectorstore = _StreamCompatVectorStore(
            self._embedding
        )
        memory.status._vectorstore = _CompatVectorStore(self._embedding)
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

    def _allowed_actions_status(
        self, permissions: Iterable, capabilities: Iterable = ()
    ) -> list[str]:
        permitted = {ActionType(str(a)) for a in permissions or []}
        allowed = permitted & ROUND1_ACTIONS
        if self.config.comfort.enable_equipment_actions:
            allowed |= permitted & EQUIPMENT_GATED_ACTIONS
        # C-02: DR protocol actions are phase-bound — the shared protocol
        # layer advertises the currently legal ones through
        # control_capabilities (offered→accept/decline, accepted+live→
        # withdraw); static permissions alone never expose them, and a
        # declined/withdrawn/expired event offers no new DR action.
        allowed -= DR_PROTOCOL_ACTIONS
        allowed |= DR_PROTOCOL_ACTIONS & {
            ActionType(str(a)) for a in capabilities or []
        } & permitted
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
            st = self._persons.setdefault(person_id, _PersonState())
            now = int(self.environment._tick)
            cfg = self.config.comfort

            # A stored-but-unconsumed request is replayed verbatim: the
            # checkpoint re-stores it and clears the flags, keeping the
            # logical request idempotent until decide() harvests it.
            existing = (
                await status.get("pending_control_request", {}) or {}
            )
            if existing:
                return existing

            offer = st.pending_offer
            if offer is not None and offer.get("exhausted"):
                # terminal: never retry; make sure the checkpoint flags
                # are cleared so the hook is not re-entered
                await status.update("comfort_trigger_flags", [])
                await status.update("comfort_decision_due", False)
                return None
            if offer is None:
                # hook fired without a policy-created offer (edge: flags
                # restored from memory, plan_finished triggers, ...)
                offer = self._new_offer(
                    st, person_id, now, "due_flag", []
                )
                st.pending_offer = offer
            retry_after = offer.get("retry_after_s")
            if retry_after is not None and now < int(retry_after):
                return None  # backoff: flags stay set, no LLM call

            story = await status.get("background_story", "")
            indoor = await _kv(status, "indoor_temperature_C")
            low = await _kv(status, "comfort_low_C")
            high = await _kv(status, "comfort_high_C")
            sensation = await status.get("thermal_sensation", "neutral")
            discomfort = await status.get("discomfort_duration_s", 0)
            setpoint = await _kv(status, "requested_setpoint_C")
            perms = await status.get("control_permissions", [])
            caps = await status.get("control_capabilities", [])
            dr_event = await status.get("dr_event", {})
            flags = await status.get("comfort_trigger_flags", [])
            # R2-03/feedback: the next prompt must carry the resolver's
            # verdict on the last action and the currently applied control
            outcome = await status.get("last_action_outcome", {}) or {}
            applied = (
                await status.get("current_applied_control", {}) or {}
            )
            outcome_str = (
                f"{outcome.get('status', '?')} "
                f"({outcome.get('reason_code') or 'no reason'})"
                if outcome
                else "none yet"
            )
            allowed = self._allowed_actions_status(perms, caps)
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
                f"- Result of your last action request: {outcome_str}\n"
                f"- Currently applied control: "
                f"{json.dumps(applied, default=str)}\n"
                f"- DR event: {json.dumps(dr_event, default=str)}\n"
                f"- Trigger flags: {', '.join(map(str, flags))}\n"
                f"- Permitted actions: {', '.join(allowed)}\n\n"
                "Choose ONE permitted action. Respond in JSON, e.g. "
                '{"action_type": "request_local_setpoint", '
                '"requested_value": 21.0, "unit": "degC", '
                '"reason": "too cold"} '
                'or {"action_type": "hold", "reason": "comfortable"}.'
            )
            offer["attempts"] = int(offer.get("attempts", 0)) + 1
            try:
                resp = await agent.llm.atext_request(
                    [{"role": "user", "content": user}],
                    response_format={"type": "json_object"},
                )
            except Exception as e:  # noqa: BLE001 - offer retry, see below
                await self._offer_attempt_failed(
                    st, offer, now, type(e).__name__, status
                )
                return None
            parsed = _extract_json_object(str(resp))
            action = parsed.get("action_type") if parsed else None
            if action not in allowed:
                # malformed/unpermitted answer: a failed attempt, retried
                # on the same schedule as transport errors
                await self._offer_attempt_failed(
                    st, offer, now, "malformed_decision", status
                )
                return None
            req: dict[str, Any] = {
                "action_type": action,
                "reason_code": "as1_comfort_decision",
                "note": str(parsed.get("reason", ""))[:240] or None,
                # the SAME logical request id is reused on every retry —
                # resolver dedup makes the eventual application idempotent
                "request_id": offer["request_id"],
            }
            if parsed.get("requested_value") is not None:
                req["requested_value"] = float(parsed["requested_value"])
            if parsed.get("unit") is not None:
                req["unit"] = str(parsed["unit"])
            elif action == ActionType.REQUEST_LOCAL_SETPOINT.value:
                req["unit"] = "degC"
            if parsed.get("dr_event_id") is not None:
                req["dr_event_id"] = str(parsed["dr_event_id"])
            st.pending_offer = None
            st.retry_not_before_elapsed_s = None
            return req

        return hook

    def _new_offer(
        self,
        st: _PersonState,
        person_id: str,
        now: int,
        reason: str,
        event_ids: list[str],
        offer_id: str | None = None,
    ) -> dict:
        """Create a pending comfort offer with a stable logical request id."""
        st.offer_seq += 1
        if offer_id is None:
            offer_id = (
                f"evt:{','.join(sorted(event_ids))}"
                if event_ids
                else f"chk:{reason}"
            )
        # C-01: one offer = one logical request = one decision cycle. Only
        # retries of THIS offer reuse the request_id; every new offer gets
        # a fresh, deterministic, checkpoint-stable sequence suffix
        # (offer_seq is snapshotted), so a later decision about the same
        # DR event never collides with its earlier protocol request_id.
        offer_id = f"{offer_id}:o{st.offer_seq}"
        return {
            "offer_id": offer_id,
            "person_id": person_id,
            "reason": reason,
            "event_ids": list(event_ids),
            "request_id": f"{self.run_id}:{person_id}:{offer_id}",
            "attempts": 0,
            "created_at_s": int(now),
            "failed_at_s": None,
            "retry_after_s": None,
            "last_error": None,
            "exhausted": False,
        }

    async def _offer_attempt_failed(
        self,
        st: _PersonState,
        offer: dict,
        now: int,
        error: str,
        status,
    ) -> None:
        """Book a failed comfort attempt: schedule retry or exhaust.

        The one-shot trigger is NOT consumed on failure — the same offer
        (and request_id) is retried at ``retry_after_s``; the shared due
        machinery re-flags the person once ``elapsed_s`` reaches it. At
        ``max_attempts`` the offer is exhausted: a coordinator-visible
        failure is recorded, the trigger events are consumed (terminal —
        the run must be able to end) and the checkpoint flags cleared.
        """
        cfg = self.config.comfort
        offer["failed_at_s"] = int(now)
        offer["last_error"] = error
        offer["retry_after_s"] = int(now) + int(cfg.retry_backoff_s)
        st.retry_not_before_elapsed_s = int(offer["retry_after_s"])
        if int(offer.get("attempts", 0)) >= int(cfg.max_attempts):
            offer["exhausted"] = True
            self._record_coordinator_failure(
                str(offer.get("person_id") or ""),
                f"as1_offer_exhausted:{offer.get('last_error')}",
                offer,
            )
            st.seen_events.update(offer.get("event_ids") or [])
            await status.update("comfort_trigger_flags", [])
            await status.update("comfort_decision_due", False)

    def _record_coordinator_failure(
        self, person_id: str, reason_code: str, offer: dict | None
    ) -> None:
        """Append a coordinator-visible failure record (cumulative)."""
        self.coordinator_failures.append(
            {
                "person_id": person_id,
                "reason_code": reason_code,
                "event_id": (
                    ",".join(offer.get("event_ids") or [])
                    if offer
                    else None
                ),
                "attempts": int((offer or {}).get("attempts", 0)),
            }
        )

    # -- protocol: advance ---------------------------------------------------

    def advance(self, observations: ObservationBatch) -> DecisionSchedule:
        """Write obs + run every agent's real forward; return due schedule.

        Per-tick structure (R2-01): (1) the frozen observation is written
        into ``memory.status`` and the pre-forward activity view is
        captured for :meth:`as1_frame`; (2) the cheap shared due logic
        flags persons for the *comfort decision only*; (3) EVERY agent
        runs its real ``run()``/``forward()`` — plan check/update, step
        execution, needs/cognition — so ``step_count`` advances every sim
        tick regardless of comfort state; the expensive comfort dialog
        fires only inside ``comfort_dr_checkpoint`` for flagged persons.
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
            self._household_of[p.person_id] = p.household_id
            self._building_of[p.person_id] = p.building_id

        # frozen interval input: the activity in effect at interval start
        # — captured BEFORE this tick's forward (as1_frame must not see
        # the plan/position changes this forward makes).
        self._pre_forward_activity[observations.elapsed_s] = (
            await self._capture_activity_views()
        )
        for stale in sorted(self._pre_forward_activity)[:-4]:
            del self._pre_forward_activity[stale]

        due, reasons_by, next_due = _compute_due_schedule(
            self._persons, self.config.comfort, observations
        )
        # R2-03: a live pending offer IS a due reason at/after its
        # retry_after_s. One-shot triggers appear in the obs only once —
        # the offer itself re-surfaces the person through the same due
        # mechanism so decide() is invoked to harvest the request the
        # (possibly successful) retry stored in memory.
        observed_ids = {p.person_id for p in observations.persons}
        for pid, st in self._persons.items():
            if pid in due or pid not in observed_ids:
                continue
            offer = st.pending_offer
            if (
                offer is not None
                and not offer.get("exhausted")
                and (
                    offer.get("retry_after_s") is None
                    or observations.elapsed_s
                    >= int(offer["retry_after_s"])
                )
            ):
                due.append(pid)
                reasons_by[pid] = ["offer_retry"]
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
            # R2-03: bind a pending offer to the due-reason source so a
            # failed attempt retries the SAME logical request. An offer
            # already in flight keeps its identity — new due sources queue
            # behind it (their flags stay merged above); replacing it
            # would reset the attempt counter and lose request_id
            # continuity. Only a settled (None) or exhausted offer makes
            # room for a fresh one.
            st = self._persons[pid]
            offer_id, reason, event_ids = self._offer_identity(
                pid, reasons_by[pid], observations, st
            )
            if (
                st.pending_offer is None
                or st.pending_offer.get("exhausted")
            ):
                st.pending_offer = self._new_offer(
                    st,
                    pid,
                    observations.elapsed_s,
                    reason,
                    event_ids,
                    offer_id=offer_id,
                )

        # every agent's real forward, EVERY sim tick — the due flags
        # only gate the comfort dialog inside comfort_dr_checkpoint.
        # Each forward runs inside that agent's own RNG context (R3-01):
        # the vendor activity path draws consumed_time/dispatch values
        # from the ContextVar stream, so ambient random.seed() or another
        # resident's draw order can never leak into this resident's plan.
        for pid, agent in self._agents.items():
            self.llm.current_agent = pid
            # telemetry attribution for the live adapter (harmless on the
            # scripted double): tick id and elapsed seconds are DISTINCT
            # fields — never collapse one into the other (M6-02).
            try:
                self.llm.current_tick_id = int(observations.tick_id)
                self.llm.current_elapsed_s = int(observations.elapsed_s)
            except Exception:
                pass
            try:
                with _agent_rng.use_agent_rng(self._rng_for(pid)):
                    await agent.run()
            except Exception as e:  # noqa: BLE001 - visible, not fatal
                self._record_coordinator_failure(
                    pid, f"as1_forward_error:{type(e).__name__}", None
                )
            await self._reflect_activity(agent)
        return DecisionSchedule(
            due_person_ids=due,
            next_due_s=next_due,
            reason_codes=reasons_by,
        )

    def _offer_identity(
        self,
        person_id: str,
        reasons: list[str],
        observations: ObservationBatch,
        st: _PersonState,
    ) -> tuple[str, str, list[str]]:
        """Stable identity for the offer behind this due checkpoint.

        One-shot sim events dominate: the offer is keyed by their
        event_ids so a retry addresses the SAME logical request. DR offers
        key on the DR event id; other reasons (discomfort, action_rejected,
        cooldown) get a checkpoint-scoped id — they re-trigger via the
        cooldown anyway, so per-offer uniqueness is all that is needed.
        """
        cfg = self.config.comfort
        events = [
            ev
            for ev in observations.events
            if ev.person_id == person_id
            and ev.event_type in cfg.trigger_event_types
            and ev.event_id not in st.seen_events
        ]
        if events:
            ids = sorted(ev.event_id for ev in events)
            return f"evt:{','.join(ids)}", ";".join(reasons), ids
        obs = next(
            (p for p in observations.persons if p.person_id == person_id),
            None,
        )
        dr = obs.dr_event if obs is not None else None
        if (
            dr is not None
            and (dr.status or "").lower() == "offered"
            and not st.responded_dr.get(dr.event_id)
        ):
            # an unanswered DR offer keys on the event id; once responded
            # (or declined/expired — the projection is retained for
            # feedback) later comfort decisions are ordinary new cycles
            # and MUST NOT reuse the protocol request's identity.
            return f"dr:{dr.event_id}", ";".join(reasons), []
        primary = reasons[0] if reasons else "due"
        return f"chk:{primary}", ";".join(reasons), []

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
        """Harvest each due person's pending request into a Decision.

        ``decide`` never re-runs ``forward()`` — the agent already
        advanced during this tick's ``advance()``. It reads the
        ``pending_control_request`` the vendor ``comfort_dr_checkpoint``
        stored (the injected hook ran inside that forward for due
        persons), converts it via the contract bridge and consumes the
        one-shot triggers. A due person with no stored request means the
        attempt failed inside the hook — a DEFERRED decision carrying the
        offer's stable ``request_id`` keeps the failure visible in the
        decision trace without consuming resolver dedup (DEFERRED never
        marks a request_id seen, so the retry can still succeed).
        """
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
            offer = st.pending_offer or {}
            request_id = offer.get("request_id") or (
                f"{observations.run_id}:{p.person_id}:"
                f"{observations.snapshot_id}"
            )
            request = (
                await agent.memory.status.get(
                    "pending_control_request", {}
                )
                or {}
            )
            if not request:
                # the comfort attempt failed (or is suppressed by the
                # retry backoff): keep triggers pending and surface the
                # failure deterministically — retry is scheduled through
                # offer.retry_after_s / retry_not_before_elapsed_s
                reason = (
                    f"as1_error:{offer.get('last_error')}"
                    if offer.get("last_error")
                    else "as1_no_request"
                )
                decisions.append(
                    self._deferred(p, observations, request_id, reason)
                )
                # the resolver's "decision_not_ready" rejection of this
                # DEFERRED is bookkeeping, not a resident-facing action
                # rejection — pre-mark it responded so the action_rejected
                # due reason does not spawn a parallel retry loop (the
                # offer mechanism owns retries)
                st.responded_outcomes.add(request_id)
                continue
            await agent.memory.status.update(
                "pending_control_request", {}
            )
            try:
                decision = _bind_dr_event_id(
                    pending_request_to_decision(
                        request, obs=observations, person=p,
                        policy_kind=self.policy_kind,
                    ),
                    request, p,
                )
            except Exception as e:  # noqa: BLE001 - surfaced as deferred
                decisions.append(
                    self._deferred(
                        p, observations, request_id,
                        f"as1_invalid_request:{type(e).__name__}",
                    )
                )
                continue
            decisions.append(decision)
            _consume_decision_triggers(
                st, decision.action_type, p, observations, cfg
            )
            # the produced decision resolves all triggers presented this
            # checkpoint — any in-flight offer is settled, and the events
            # bound to it (which may predate this obs) are consumed
            st.seen_events.update(offer.get("event_ids") or [])
            st.pending_offer = None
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
                "is_at_home": await _kv(status, "is_at_home", False),
                "presence": await _kv(status, "presence"),
            }
        return out

    # -- behavior frame surface (spec item f, R2-01) -------------------------

    async def _capture_activity_views(self) -> dict[str, dict[str, Any]]:
        """Raw per-person activity view at the CURRENT memory state."""
        return {
            pid: await self._activity_view(agent)
            for pid, agent in self._agents.items()
        }

    async def _activity_view(self, agent) -> dict[str, Any]:
        """Plan intention + physical presence for one agent.

        Reads the real plan state (``current_plan`` step ``intention`` /
        ``target``) and the real position (``position`` vs ``home`` status,
        plus vendor ``status == 2`` "moving"). ``is_at_home`` is
        three-valued: True/False on position evidence, None when neither
        position nor home is recorded — the obs-derived ``presence`` key
        is the fallback.
        """
        status = agent.memory.status
        plan = await status.get("current_plan", {}) or {}
        steps = plan.get("steps", []) or []
        idx = int(plan.get("index", 0) or 0)
        current = steps[idx] if 0 <= idx < len(steps) else {}
        intention = current.get("intention") or plan.get("target") or None
        position = await status.get("position", {}) or {}
        home = await status.get("home", {}) or {}
        # KVMemory.get raises KeyError when the default is None — use a
        # sentinel int (vendor status 2 means "moving")
        motion_status = await status.get("status", 0)
        pos_aoi = position.get("aoi_position")
        home_aoi = home.get("aoi_position")
        if motion_status == 2:
            is_home: bool | None = False  # in transit: not at home
        elif pos_aoi is not None and home_aoi is not None:
            is_home = pos_aoi == home_aoi
        else:
            is_home = None
        return {
            "intention": str(intention) if intention else None,
            "plan_target": plan.get("target"),
            "is_at_home": is_home,
            "presence": await _kv(status, "presence"),
        }

    def _map_activity(
        self, intention: str | None, is_home: bool | None
    ) -> tuple[str, bool]:
        """Intention + position -> canonical activity code (declared table).

        The shared ``ActivityMapper`` maps intention text onto the
        canonical vocabulary; physical position then reconciles codes
        whose declared presence prior contradicts it (see module table).
        Returns ``(code, position_override)``.
        """
        res = self._activity_mapper.map(intention)
        code, prior = res.code, res.presence
        if is_home is True and prior == "away":
            return "at_home_other", True
        if is_home is False and prior != "away":
            return "away_other", True
        return code, False

    async def as1_frame(self, elapsed_s: int, dt_s: int) -> BehaviorFrame:
        """BehaviorFrame over [elapsed_s, elapsed_s + dt_s) from AS1 state.

        The frame is built from the activity in effect at interval start:
        the pre-forward view captured during ``advance(elapsed_s)``. If the
        coordinator calls this before that advance, the live memory state
        is used — identical, since memory only changes inside a forward.
        Unknown intentions map to ``"unknown"`` (never fabricated); away
        persons are never counted present; the non-HVAC load is the
        declared config assumption (``activity_power_W`` +
        ``base_load_W``), tagged in ``quality_flags``.
        """
        views = self._pre_forward_activity.get(int(elapsed_s))
        if views is None:
            views = await self._loop.arun(self._capture_activity_views())
        return self._build_frame(views, int(elapsed_s), int(dt_s))

    def _build_frame(
        self,
        views: dict[str, dict[str, Any]],
        elapsed_s: int,
        dt_s: int,
    ) -> BehaviorFrame:
        cfg = self.config
        # group persons by household (membership learned from obs; a
        # person never seen in an observation is bucketed under its own
        # id — flagged, since fabrication is worse than a marker)
        members: dict[str, list[str]] = {}
        flags_extra: dict[str, set[str]] = {}
        for pid in views:
            hid = self._household_of.get(pid)
            if hid is None:
                hid = str(pid)
                flags_extra.setdefault(hid, set()).add(
                    "household_unresolved"
                )
            members.setdefault(hid, []).append(pid)

        rows: list[HouseholdBehavior] = []
        for hid in sorted(members):
            person_activity: dict[str, str] = {}
            present = 0
            sleeping = 0
            power = float(cfg.base_load_W)
            overridden = False
            for pid in sorted(members[hid]):
                v = views[pid]
                code, ovr = self._map_activity(
                    v.get("intention"), v.get("is_at_home")
                )
                overridden = overridden or ovr
                person_activity[pid] = code
                # presence: position truth, else obs-derived presence,
                # else the canonical prior of the emitted code
                is_home = v.get("is_at_home")
                if is_home is None:
                    is_home = v.get("presence")
                if is_home is None:
                    is_home = PRESENCE.get(code) != "away"
                if is_home:
                    present += 1
                    if code == "sleep":
                        sleeping += 1
                    power += float(
                        cfg.activity_power_W.get(
                            code, cfg.default_activity_power_W
                        )
                    )
            flags = [
                "as1_activity",
                f"activity_map:{self._activity_mapper.version}",
                "as1_declared_load_model",
            ]
            if overridden:
                flags.append("position_override")
            flags.extend(sorted(flags_extra.get(hid, ())))
            rows.append(
                HouseholdBehavior(
                    household_id=hid,
                    building_id=next(
                        (
                            self._building_of.get(pid)
                            for pid in members[hid]
                            if self._building_of.get(pid)
                        ),
                        None,
                    ),
                    occupants_present=present,
                    occupants_sleeping=sleeping,
                    household_occupied=present > 0,
                    household_sleeping=present > 0
                    and sleeping == present,
                    occupancy_semantics=OccupancySemantics.COUNT,
                    non_hvac_electric_power_W=power,
                    authoritative_power="aggregate",
                    person_activity=person_activity,
                    quality_flags=flags,
                    mapping_provenance=(
                        "as1_runtime: real EnergyAgent plan/position -> "
                        "canonical activity_map codes; position reconciles "
                        "presence priors; declared per-activity load model"
                    ),
                )
            )
        return BehaviorFrame(
            schema_version=CONTRACT_VERSION,
            run_id=self.run_id,
            tick_id=elapsed_s // dt_s,
            elapsed_s=elapsed_s,
            dt_s=dt_s,
            source_kind=SourceKind.GENERATED_REALTIME,
            source_run_id="as1_policy",
            households=rows,
        )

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
            _update_responded_dr_from_outcome(st, outcome)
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
            rng = self._agent_rngs.get(pid)
            agents[pid] = {
                "agent_id": agent.id,
                "step_count": agent.step_count,
                # R3-01: full state of this agent's activity RNG streams —
                # restore() resumes the same draws the uninterrupted run
                # would have produced. JSON-able via AgentRng.get_state.
                "rng": rng.get_state() if rng is not None else None,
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
                    # R2-03: pending offers + attempts survive round-trip —
                    # a resumed run keeps retrying with the same request_id
                    "pending_offer": (
                        _jsonable(st.pending_offer)
                        if st.pending_offer is not None
                        else None
                    ),
                    "offer_seq": st.offer_seq,
                }
                for pid, st in self._persons.items()
            },
            "coordinator_failures": [
                dict(f) for f in self.coordinator_failures
            ],
            "agents": agents,
            "environment": {
                "tick": self.environment._tick,
                "start_tick": self.environment._environment_config.start_tick,
            },
            "calendar_synced": self._calendar_synced,
            # the declared seed basis the activity streams were derived
            # from (observability; reset() remains the source of truth)
            "seed_spec": {
                "replicate_id": self._replicate_id,
                "base_seed": self._base_seed,
            },
            # surfaced (and warned on) during the last restore() — notes
            # never silently vanish (R3 residual)
            "rng_restore_notes": list(self._rng_restore_notes),
        }

    def restore(self, state: dict) -> None:
        self._loop.run(self._restore_async(state))

    async def _restore_async(self, state: dict) -> None:
        persons = state.get("persons", {})
        self._persons = {}
        for pid, raw in persons.items():
            offer_raw = raw.get("pending_offer")
            self._persons[pid] = _PersonState(
                last_decision_elapsed_s=raw.get("last_decision_elapsed_s"),
                responded_dr=dict(raw.get("responded_dr", {})),
                seen_events=set(raw.get("seen_events", [])),
                responded_outcomes=set(raw.get("responded_outcomes", [])),
                last_outcome_status=raw.get("last_outcome_status"),
                retry_not_before_elapsed_s=raw.get(
                    "retry_not_before_elapsed_s"
                ),
                pending_offer=(
                    _from_jsonable(offer_raw)
                    if offer_raw is not None
                    else None
                ),
                offer_seq=int(raw.get("offer_seq", 0) or 0),
            )
        self.coordinator_failures = [
            dict(f) for f in state.get("coordinator_failures", [])
        ]
        # frame caches are re-derived at the next advance()
        self._pre_forward_activity = {}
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

        self._rng_restore_notes = []
        for pid, raw in (state.get("agents") or {}).items():
            agent = self._agents.get(pid)
            if agent is None:
                continue
            # R3-01: restore the agent's activity RNG streams. Snapshots
            # written before this change carry no "rng" key — keep the
            # fresh derived stream from reset() and flag it (never
            # silently diverge).
            rng_raw = raw.get("rng")
            if rng_raw is None:
                self._rng_restore_notes.append(
                    f"{pid}: snapshot carries no rng state; "
                    "fresh derived activity stream kept"
                )
            else:
                try:
                    self._rng_for(pid).set_state(rng_raw)
                except Exception as e:  # noqa: BLE001 - flag, keep fresh
                    self._rng_restore_notes.append(
                        f"{pid}: rng state failed to apply "
                        f"({type(e).__name__}: {e}); fresh derived "
                        "activity stream kept"
                    )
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
                stream_mem = agent.memory.stream
                stream_mem._memories = deque(
                    [MemoryNode(**n) for n in nodes],
                    maxlen=stream_mem._memories.maxlen,
                )
                # rebuild the ANN index: the Qdrant collection is runtime
                # state, not serialized — re-embed every restored node
                # with the same tags StreamMemory.add() writes so
                # stream.search can find them again (review R2 support).
                stream_mem._vectorstore = _StreamCompatVectorStore(
                    self._embedding
                )
                for n in stream_mem._memories:
                    await stream_mem._vectorstore.add_documents(
                        documents=[n.description],
                        document_ids=[f"stream-node-{n.id}"],
                        extra_tags={
                            "topic": n.topic,
                            "day": n.day,
                            "time": n.t,
                        },
                    )
            if stream.get("counter") is not None:
                agent.memory.stream._memory_id_counter = int(
                    stream["counter"]
                )
        # agents with no snapshot entry at all keep their fresh derived
        # streams — flagged the same way (empty/new agents case)
        restored_pids = set(state.get("agents") or {})
        for pid in self._agents:
            if pid not in restored_pids:
                self._rng_restore_notes.append(
                    f"{pid}: no agent entry in snapshot; fresh derived "
                    "activity stream kept"
                )
        if self._rng_restore_notes:
            # surface, never silent: notes also travel inside snapshot()
            log.warning(
                "as1 rng restore: %d note(s): %s",
                len(self._rng_restore_notes),
                "; ".join(self._rng_restore_notes))

    # -- lifecycle ------------------------------------------------------------

    def close(self) -> None:
        """Idempotent shutdown of the private agent loop + thread.

        Safe to call twice, on exception paths (runner ``finally``), and
        before ``reset()`` was ever called — no live private thread may
        outlive the policy. ``ScriptedAS1LLM`` holds no resources of its
        own (recorded dialogs only); its owning loop is what is closed.
        """
        if not self._closed:
            self._closed = True
            try:
                # live-smoke: the real endpoint client must close on the
                # private loop where all its requests ran — never from
                # the coordinator's loop (single-loop invariant)
                live_client = getattr(
                    getattr(self, "llm", None), "_owned_client", None)
                if live_client is not None:
                    try:
                        self._loop.run(live_client.aclose())
                    except Exception:
                        log.warning("live llm client close raised",
                                    exc_info=True)
                self._loop.close()
            except Exception:  # noqa: BLE001 - close must never raise
                pass

    async def aclose(self) -> None:
        """Async alias for :meth:`close` (runner finally-path friendly)."""
        self.close()
