"""Persona channel for the LLM resident prompt (decision D10).

The pinned legacy persona source lives at
``data/local/raw/personas/agentsV3.json`` (see
``docs/handoff/file_manifest.csv``): a JSON list of records whose
``background_story`` field is a multi-paragraph English narrative
biography. Its final paragraph already contains a heating-attitude
sentence (e.g. "…open to adjusting the heating by significant
degrees…"), which is the designated revision point for the ``revised``
variant.

Variants (D15 supersedes the earlier D10 revision semantics)
------------------------------------------------------------
- ``original`` (default and the only live path this round): the
  biography is injected verbatim — same length, paragraph form and
  narrative voice as the source file. The biography is the resident's
  identity core; comfort/DR decisions reuse the same persona and state
  as the AgentSociety activity planning.
- ``revised``: **placeholder, no rewrite**. Per D15 the previous
  uniform comfort-band sentence replacement is suspended — the
  original text already encodes adjustment habits, savings willingness
  and magnitude preferences that must not be flattened. ``revised``
  currently renders verbatim (reserved ablation slot pending a
  dedicated revision spec); :func:`revise_biography` stays available
  for that future spec but is not invoked by the policy.

Missing-persona behaviour is explicit via ``on_missing``:

- ``error`` (default — the formal persona mode is strict): a missing
  biography or a person-id match failure raises.
- ``skip``: only for explicitly named no-persona ablation experiments;
  the persona block is omitted from the prompt.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

PersonaVariant = Literal["original", "revised"]
OnMissing = Literal["skip", "error"]

# Sentences describing stable heating/temperature traits — the only
# sentences the "revised" variant is allowed to touch.
_HEATING_RE = re.compile(
    r"(heating|heater|temperature|°c|degc|thermal|warmth|\bcool(?:ing)?\b"
    r"|\bwarm\b)",
    re.IGNORECASE,
)
# naive sentence splitter: split after . ! ? followed by whitespace
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


@dataclass
class PersonaConfig:
    """Where per-person biographies come from and how they are rendered.

    ``path`` points to a JSON file holding a list of records (the
    agentsV3.json layout); ``texts`` is an explicit ``person_id -> text``
    mapping for tests and other sources. Exactly one may be given.
    """

    path: str | None = None
    texts: dict[str, str] | None = None
    id_field: str = "id"
    text_field: str = "background_story"
    name_field: str = "name"
    variant: PersonaVariant = "original"
    on_missing: OnMissing = "error"
    # Optional population identifier (e.g. the survey/id namespace the
    # persona file was built for, or the agent-source path). When both
    # the profiles handed to policy.reset() and this are set, a mismatch
    # fails loudly — the persona file must describe the same population
    # as the simulated residents.
    id_namespace: str | None = None


@dataclass
class PersonaLibrary:
    """Loaded biographies plus display names, keyed by ``str(person_id)``."""

    texts: dict[str, str] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)

    def get(self, person_id: str) -> str | None:
        return self.texts.get(str(person_id))

    def name_of(self, person_id: str) -> str | None:
        return self.names.get(str(person_id))


def load_personas(cfg: PersonaConfig) -> PersonaLibrary:
    """Load a PersonaLibrary from the configured source.

    Raises ``ValueError`` for a malformed config and ``OSError`` /
    ``json.JSONDecodeError`` for an unreadable path — persona loading
    problems are config bugs and should fail loudly at setup, not at
    decision time.
    """
    if cfg.texts is not None and cfg.path is not None:
        raise ValueError("persona config takes either `texts` or `path`")
    if cfg.texts is not None:
        # empty/blank biographies do not resolve a persona (strict-mode
        # coverage then fails loudly instead of silently injecting a
        # default story — review R2 support item)
        return PersonaLibrary(
            texts={
                str(k): v
                for k, v in cfg.texts.items()
                if isinstance(v, str) and v.strip()
            }
        )
    if cfg.path is None:
        return PersonaLibrary()
    records = json.loads(Path(cfg.path).read_text(encoding="utf-8"))
    if not isinstance(records, list):
        raise ValueError(
            f"persona file {cfg.path} must contain a JSON list of records"
        )
    lib = PersonaLibrary()
    for rec in records:
        if not isinstance(rec, dict) or cfg.id_field not in rec:
            continue
        text = rec.get(cfg.text_field)
        if not isinstance(text, str) or not text.strip():
            continue  # records without a biography simply don't resolve
        pid = str(rec[cfg.id_field])
        lib.texts[pid] = text
        name = rec.get(cfg.name_field)
        if isinstance(name, str) and name.strip():
            lib.names[pid] = name.strip()
    return lib


def _preference_sentence(subject: str, low_C: float, high_C: float) -> str:
    """One narrative sentence expressing the comfort band (D10)."""
    return (
        f"{subject} is generally comfortable when the home stays between "
        f"{low_C} °C and {high_C} °C and prefers adjusting the heating "
        f"when it drifts outside that range."
    )


def revise_biography(
    text: str, *, name: str | None, low_C: float, high_C: float
) -> str:
    """Return ``text`` with existing heating sentences replaced by a
    narrative comfort-band sentence; append it if none are found.

    Only heating/temperature-related sentences are touched — every other
    sentence keeps the original wording, paragraph structure and voice.
    """
    subject = name or "The resident"
    sentence = _preference_sentence(subject, low_C, high_C)

    paragraphs = text.split("\n")
    replaced = False
    out_paragraphs: list[str] = []
    for para in paragraphs:
        sentences = _SENTENCE_SPLIT.split(para)
        if any(_HEATING_RE.search(s) for s in sentences):
            kept: list[str] = []
            for s in sentences:
                if _HEATING_RE.search(s):
                    if not replaced:
                        kept.append(sentence)
                        replaced = True
                    # drop any further heating sentences: the revised
                    # biography carries the trait in a single sentence
                else:
                    kept.append(s)
            para = " ".join(kept)
        out_paragraphs.append(para)
    if not replaced:
        # no existing heating sentence -> append to the last non-empty
        # paragraph (still expressed through the biography, D10)
        for i in range(len(out_paragraphs) - 1, -1, -1):
            if out_paragraphs[i].strip():
                out_paragraphs[i] = out_paragraphs[i].rstrip() + " " + sentence
                break
        else:
            out_paragraphs.append(sentence)
    return "\n".join(out_paragraphs)


def render_persona_block(
    lib: PersonaLibrary,
    person_id: str,
    *,
    variant: PersonaVariant,
    low_C: float | None = None,
    high_C: float | None = None,
) -> str | None:
    """Resolve the persona block text for one person.

    Returns ``None`` when the person has no biography (the caller decides
    skip vs error via ``PersonaConfig.on_missing``).

    ``variant="revised"`` is a reserved placeholder (D15): it renders the
    biography verbatim — the suspended auto-rewrite is NOT applied. The
    ``low_C``/``high_C`` arguments are accepted for forward compatibility
    with the future dedicated revision.
    """
    text = lib.get(person_id)
    if text is None or not text.strip():
        # blank biography behaves as "no biography" — the caller applies
        # on_missing (error -> raise, never a silent default story)
        return None
    if variant == "revised":
        return text  # D15: verbatim placeholder, no uniform rewrite
    return text
