"""Coordinator wiring shared by decision-only, survey and replay runs."""

from __future__ import annotations

import json
from datetime import datetime

import httpx

from ..behavior.interventions import (
    ARMS,
    DIRECT,
    intervention_events,
    transparent_assignment,
    wording,
)
from ..config import resolve_path
from ..contracts import ActionType as A
from ..contracts import SimEvent
from ..contracts.feasibility import has_local_setpoint


def make_decision_policy(spec, scenario, config_dir, repo_root, live_ctx):
    from ..behavior.llm.client import LLMClient, LLMClientConfig, RetryPolicy
    from ..behavior.llm.decision_only import DecisionOnlyResidentPolicy, RuntimeMode
    from ..behavior.llm.persona import PersonaConfig, load_personas
    from ..behavior.llm.provider import ProviderFactory
    from .llm_mock import ScriptedEndpoint, _chat_response

    llm = spec.get("llm") or {}
    persona = dict(spec.get("persona") or {})
    if persona.get("path"):
        persona["path"] = str(resolve_path(persona["path"], config_dir, repo_root))
    texts = load_personas(PersonaConfig(**persona)).texts
    mode = RuntimeMode(spec.get("mode", "P0_DECISION_ONLY"))
    endpoint = http = None
    if llm.get("mode", "mock") == "mock":

        def reply(body, request):
            data = _chat_response([], body["model"])
            data["choices"][0].update(
                finish_reason="stop",
                message={
                    "role": "assistant",
                    "content": json.dumps(
                        llm.get("mock_action")
                        or {"action_type": "hold", "reason": "Keep the current controls."}
                    ),
                },
            )
            return data

        endpoint = ScriptedEndpoint(handler=reply)
        http = httpx.AsyncClient(transport=endpoint.transport(), trust_env=False)
        client = LLMClient(
            LLMClientConfig(
                model="decision-mock",
                base_url="http://mock.local/v1",
                offline=True,
                scientific=True,
                scientific_temperature=llm.get("temperature", 0.0),
                api_key_env=None,
                max_in_flight=int(llm.get("max_in_flight", 16)),
                omit_none_optionals=True,
                retry=RetryPolicy(max_attempts=int(llm.get("max_attempts", 3))),
            ),
            http_client=http,
        )
    else:
        if any(p.person_id not in texts and p.household_id not in texts for p in scenario.persons):
            raise ValueError("Real decision profiles require a biography for every resident")
        client = ProviderFactory.create(llm, live_ctx)
    policy = DecisionOnlyResidentPolicy(
        client,
        mode=mode.value,
        memory_enabled=spec.get("memory_enabled", True),
        biographies=texts,
        dwellings=spec.get("dwellings"),
        usual=spec.get("usual_evening_temp_C"),
    )
    policy.mock_endpoint, policy.mock_http_client = endpoint, http
    return policy


class Intervention:
    def __init__(self, wiring, scenario, params, caps, anchor: datetime, seed: int, start_s: int = 0):
        raw = wiring.get("intervention") or {}
        spec: dict = {"arm": raw} if isinstance(raw, str) else raw
        self.arm = spec.get("arm")
        if self.arm is not None and self.arm not in ARMS:
            raise ValueError("Unknown intervention arm")
        contexts = {
            p["household_id"]: p.get("heating_control_context")
            for p in wiring.get("profiles", [])
            if isinstance(p, dict) and "household_id" in p
        }
        contexts.update(wiring.get("heating_control", {}))
        self.local = {}
        self.devices = {}
        self.eligible = set()
        self.assignments = transparent_assignment(list(params.households), seed)
        self.hp = frozenset(
            hid
            for hid, h in params.households.items()
            if any(
                c.share > 0
                and (
                    "heat_pump" in (c.provenance or "").lower()
                    or c.carrier.value == "electricity"
                    and (c.cop > 1 or c.cop_model != "constant")
                )
                for c in h.carriers
            )
        )
        for person in scenario.persons:
            pid, hid = person.person_id, person.household_id
            perms = set(scenario.permissions.get(pid, []))
            self.local[pid] = (
                str(contexts.get(hid)).casefold() != "collective" and A.REQUEST_LOCAL_SETPOINT in perms
            )
            allowed = has_local_setpoint(perms, set(caps[pid]), self.local[pid])
            consent = set(spec.get("consented_devices", {}).get(hid, []))
            available = set(spec.get("available_devices", {}).get(hid, []))
            if allowed:
                available.add("heating")
            else:
                available.discard("heating")
            # Wet dispatch is deliberately unavailable until it has a resolver path.
            self.devices[pid] = frozenset(available & consent & {"heating"})
            if allowed and A.ACCEPT_DR in perms and (self.arm != "A" or "heating" in self.devices[pid]):
                self.eligible.add(pid)
        self.windows = intervention_events(anchor, scenario.horizon_s, int(spec.get("days", 7)), start_s)
        self.offers = wiring.get("dr_events") or []
        if self.arm == "B" or self.arm in DIRECT:
            self.offers = []
        elif self.arm and not self.offers:
            self.offers = self.windows

    def locks(self, elapsed: int) -> frozenset[str]:
        if self.arm in DIRECT and any(e["start_s"] <= elapsed < e["end_s"] for e in self.windows):
            return self.hp
        return frozenset()

    def signals(self, people, elapsed: int) -> list[SimEvent]:
        if not self.arm or self.arm == "B":
            return []
        notices = []
        for p in people:
            if self.arm in DIRECT:
                if p.household_id not in self.locks(elapsed):
                    continue
            elif not p.dr_event or p.dr_event.status != "offered":
                continue
            arm = self.assignments[p.household_id] if self.arm == "T" else self.arm
            notices.append(
                SimEvent(
                    event_id=f"notice:{p.person_id}:{elapsed}",
                    event_type="intervention",
                    effective_sim_s=elapsed,
                    person_id=p.person_id,
                    payload={"message": wording(arm, self.devices[p.person_id])},
                )
            )
        return notices
