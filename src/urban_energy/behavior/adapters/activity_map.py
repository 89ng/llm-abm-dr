"""Deterministic free-text activity -> stable ``activity_code`` mapper.

Rules are an ordered (keyword-list, code) table applied to the lower-cased
action text: first matching rule wins.  No LLM is ever invoked (CI-safe).
Unmapped text yields ``unknown`` plus a coverage counter; the most frequent
unmapped texts are kept (truncated) for manual review per
docs/handoff/05_REPLAY_TESTING.md.

``presence`` attached to each code is the declared location prior used by the
trace adapter: ``home`` / ``away`` / ``unknown``.  It is an adapter assumption,
recorded in ``mapping_provenance`` -- not a measurement.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

MAPPER_VERSION = "activity_map_v1"

# code -> declared presence prior
PRESENCE: dict[str, str] = {
    "sleep": "home",
    "personal_care": "home",
    "cook": "home",
    "eat_home": "home",
    "dishwashing": "home",
    "laundry": "home",
    "cleaning": "home",
    "leisure_home": "home",
    "work_home": "home",
    "at_home_other": "home",
    "work_away": "away",
    "commute": "away",
    "eat_out": "away",
    "shopping": "away",
    "errands": "away",
    "social": "away",
    "leisure_out": "away",
    "exercise_out": "away",
    "travel": "away",
    "away_other": "away",
    "unknown": "unknown",
}

# Ordered rules: (rule_id, code, [regex alternatives]).  First match wins.
_RULES: list[tuple[str, str, str]] = [
    # ---- sleep & bedtime (checked before generic 'bed') ----
    ("sleep_wake", "personal_care", r"wake up|get out of bed|get up and|waking up"),
    ("sleep_main", "sleep", r"fall asleep|sleep|asleep|sleepwear|pyjama|nightwear|"
     r"into bed|in bed|bedtime|prepare (for )?(the )?bed|go to bed|pre-sleep|"
     r"before sleep|snooze|nap"),
    # ---- commute / travel ----
    ("commute", "commute", r"commut|drive to|drives? (to|back)|head(ing|s)? (to|back|home)|"
     r"travel(?:l|er|ing|s)?\b.*\b(to|toward|back|home)|return home|"
     r"walk(ing|s)? to (the )?(workplace|office|work|bus|tram|train|metro|station|stop)|"
     r"take (the )?(bus|tram|train|metro|car)|bike to|cycle to|ride to"),
    ("travel", "travel", r"travel|journey|trip to|depart"),
    # ---- work ----
    ("work_home", "work_home", r"remote work|work(ing)? from home|home office|"
     r"laptop.*(personal|remote)|desktop.*(personal|remote)|personal matters"),
    ("work_away", "work_away", r"workplace|office|work task|work dut|focused work|"
     r"at work|work activit|professional|job\b|meeting|colleague|lunch break"),
    # ---- food ----
    ("eat_out", "eat_out", r"restaurant|café|cafe\b|dine out|eat out|bistro|canteen|"
     r"nearby (place|spot) to eat"),
    ("dishwash", "dishwashing", r"dishwash|wash(ing)? (the )?dishes|clean dishes|"
     r"dishes after|load.*dishwasher|unload.*dishwasher"),
    ("cook", "cook", r"cook|prepare (the |a |simple |ingredients|meal|dinner|lunch|"
     r"breakfast|food)|meal prep|kitchen.*(prepare|ingredient)|check available food|"
     r"set (the |dining )?table"),
    ("eat", "eat_home", r"\beat|breakfast|lunch|dinner|meal|snack"),
    # ---- household chores ----
    ("laundry", "laundry", r"laundr|wash(ing)? machine|washer|dryer|clothes.*(wash|dry)|"
     r"hang.*(laundry|clothes)"),
    ("clean", "cleaning", r"clean(ing|s|ed)?\b|tidy|vacuum|dust|mop|wipe|"
     r"clean up|household chore|declutter|organiz"),
    # ---- shopping / errands / social ----
    ("shop", "shopping", r"shop(ping)?\b|grocer|supermarket|market\b|store\b|"
     r"buy\b|purchase|bakery|pharmacy|errand"),
    ("social", "social", r"friend|visit|sociali|call\b|phone|contact|guest|family|"
     r"chat with|invite"),
    # ---- out-of-home leisure / exercise ----
    ("exercise", "exercise_out", r"exercis|gym\b|jog|run\b|yoga|sport|swim|"
     r"fitness|stretch|workout"),
    ("leisure_out", "leisure_out", r"walk(ing|s)? (around|in|to) (the )?(park|outdoor|"
     r"neighbou?rhood|outside|area)|park\b|bench|outdoor|stroll|"
     r"take a (short )?walk|fresh air|garden"),
    # ---- home leisure ----
    ("leisure_home", "leisure_home", r"television|tv\b|watch|sofa|couch|read|book|"
     r"newspaper|relax|rest\b|leisure|music|radio|hobby|game|brows|"
     r"online article|emails|unwind|calming"),
    # ---- care / hygiene ----
    ("care", "personal_care", r"brush teeth|hygiene|bathroom|shower|wash face|"
     r"toilet|groom|dress|change (into|clothes)|personal care|morning routine|"
     r"prepare for (work|the day)|gather (work )?items|get ready|pack\b"),
    # ---- fallbacks ----
    ("home_misc", "at_home_other", r"home\b|lights|electronic devices|alarm"),
]


@dataclass
class MapResult:
    code: str
    rule_id: str | None  # None when unknown
    presence: str        # home | away | unknown


class ActivityMapper:
    """Deterministic dictionary/rule mapper with coverage accounting."""

    def __init__(self, rules: list[tuple[str, str, str]] | None = None,
                 version: str = MAPPER_VERSION) -> None:
        self.version = version
        self._rules = [
            (rid, code, re.compile(pat, re.IGNORECASE))
            for rid, code, pat in (rules or _RULES)
        ]
        self.counts: Counter[str] = Counter()
        self.rule_hits: Counter[str] = Counter()
        self._unknown: Counter[str] = Counter()

    def map(self, text: str | None) -> MapResult:
        if text is None or not str(text).strip():
            self.counts["unknown"] += 1
            self._unknown["<empty>"] += 1
            return MapResult("unknown", None, "unknown")
        norm = " ".join(str(text).lower().split())
        for rid, code, rx in self._rules:
            if rx.search(norm):
                self.counts[code] += 1
                self.rule_hits[rid] += 1
                return MapResult(code, rid, PRESENCE.get(code, "unknown"))
        self.counts["unknown"] += 1
        self._unknown[norm[:80]] += 1
        return MapResult("unknown", None, "unknown")

    def coverage(self) -> dict:
        """Coverage statistics for the run manifest / audit."""
        total = sum(self.counts.values()) or 1
        return {
            "mapper_version": self.version,
            "total_texts": sum(self.counts.values()),
            "counts": dict(self.counts),
            "unknown_share": self.counts.get("unknown", 0) / total,
            "top_unknown": [t for t, _ in self._unknown.most_common(25)],
            "rule_hits": dict(self.rule_hits),
        }
