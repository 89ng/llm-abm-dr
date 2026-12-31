"""Survey-bound, address-free evidence and deterministic biography checks."""

from __future__ import annotations

import csv
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ...contracts.base import ContractModel
from ..adapters.trace import sha256_file

Status = Literal["observed", "unknown", "skipped", "refused", "missing", "conflicting"]
PRIVATE = {"Home", "Address", "name", "postal_code", "id"}
EVENING = "willingness_change_set_point_evening_4pm-8pm"
SCHEDULES = {
    "Iam at home": "home",
    "Iam away": "away",
    "Some members": "partial",
    "Flexible schedule": "flexible",
}


class EvidenceField(ContractModel):
    source_column: str
    status: Status
    value: str | None


def classify_field(column: str, raw: str | None) -> EvidenceField:
    value = raw.strip() if raw is not None else None
    token = (value or "").casefold().replace("’", "'").replace("'", "")
    status: Status
    if value is None or token in {"na", "n/a", "null", "nan"}:
        status = "missing"
    elif not value:
        status = "skipped"
    elif token == "no answer":
        status = "refused"
    elif token in {"dont know", "i dont know", "unknown"}:
        status = "unknown"
    else:
        status = "observed"
    return EvidenceField(source_column=column, status=status, value=value)


def _age_band(age: int) -> str:
    for low, high in ((0, 17), (18, 24), (25, 34), (35, 44), (45, 54), (55, 64), (65, 74)):
        if low <= age <= high:
            return f"{low}–{high}"
    return "75+"


class PersonaEvidenceV1(ContractModel):
    schema_version: Literal["persona_evidence.v1"] = "persona_evidence.v1"
    runtime_agent_id: str
    household_id: str
    survey_id: str
    persona_id: str
    source_sha256: str
    crosswalk_sha256: str
    evidence: dict[str, EvidenceField]
    age_band: str | None
    member_age_bands: tuple[str, ...]
    has_member_65plus: bool | None

    def field(self, column: str) -> EvidenceField:
        if column in self.evidence:
            return self.evidence[column]
        return classify_field(column, None)

    def observed(self, column: str) -> str | None:
        entry = self.field(column)
        return entry.value if entry.status == "observed" else None

    def count_lower_bound(self, device: str) -> int | None:
        value = self.observed(device + "_count")
        if value == "More than 2":
            return 3
        return int(value) if value is not None and value.isdecimal() else None

    @property
    def tenure(self) -> str | None:
        return self.observed("ownership")

    @property
    def heating_control(self) -> str | None:
        return self.observed("Heating_control")

    @property
    def schedule_type(self) -> str | None:
        raw = self.observed("schedule_type") or ""
        return next((v for k, v in SCHEDULES.items() if raw.startswith(k)), None)

    @property
    def laundry(self) -> str | None:
        shared = self.observed("washer_dryer_shared")
        if shared == "No":
            return "Private"
        if shared == "Yes":
            return {"Yes": "Shared-Fixed", "No": "Shared-Flex"}.get(
                self.observed("fixed_time_use_washer_dryer") or ""
            )
        return None

    @property
    def hems_present(self) -> bool | None:
        return {"Yes": True, "No": False}.get(self.observed("hems_has") or "")

    @property
    def heating_delegation(self) -> bool | None:
        value = self.observed("heating_system_set_point_control")
        return None if value is None else value == "Allow HEMS to control the operation"

    def compiler_row(self) -> dict[str, str]:
        """Input to compile_population(survey=...). No demographic ID arithmetic or delay priors."""
        return {
            "household_id": self.household_id,
            **{
                column: (item.value or "") if item.status == "observed" else ""
                for column, item in self.evidence.items()
            },
        }

    @classmethod
    def from_survey(
        cls,
        row: Mapping[str, str],
        identity: Mapping[str, str],
        *,
        source_sha256: str,
        crosswalk_sha256: str,
    ) -> PersonaEvidenceV1:
        if row["id"] != identity["survey_id"]:
            raise ValueError("crosswalk survey id mismatch")
        fields = {k: classify_field(k, v) for k, v in row.items() if k not in PRIVATE}

        def observed(name):
            f = fields.get(name)
            return f.value if f and f.status == "observed" else None

        def conflict(name):
            fields[name].status = "conflicting"

        members = observed("Age_of_all_members")
        ages = []
        if members:
            try:
                for v in members.split(";"):
                    age = float(v)
                    if not age.is_integer() or not 0 <= age <= 120:
                        raise ValueError
                    ages.append(int(age))
                if observed("Total_number_members") not in (None, str(len(ages))):
                    raise ValueError
            except ValueError:
                conflict("Age_of_all_members")
                ages = []
        respondent = observed("age")
        if respondent and (
            not respondent.isdecimal() or int(respondent) > 120 or (ages and int(respondent) not in ages)
        ):
            conflict("age")
            respondent = None
        if observed("washer_dryer_shared") == "No" and observed("fixed_time_use_washer_dryer") == "Yes":
            conflict("fixed_time_use_washer_dryer")
        for key, field in fields.items():
            if (
                key.endswith("_count")
                and field.status == "observed"
                and not (field.value == "More than 2" or (field.value or "").isdecimal())
            ):
                conflict(key)
        return cls(
            runtime_agent_id=identity["runtime_agent_id"],
            household_id=identity["household_id"],
            survey_id=identity["survey_id"],
            persona_id=identity["persona_id"],
            source_sha256=source_sha256,
            crosswalk_sha256=crosswalk_sha256,
            evidence=fields,
            age_band=_age_band(int(respondent)) if respondent else None,
            member_age_bands=tuple(map(_age_band, ages)),
            has_member_65plus=any(a >= 65 for a in ages) if ages else None,
        )


def load_persona_evidence(data_root: str | Path = "data/local") -> dict[str, PersonaEvidenceV1]:
    root = Path(data_root)
    path = root / "raw/households/data_survey_for_llm.csv"
    crosswalk = root / "derived/entity_crosswalk.csv"
    source_sha, crosswalk_sha = sha256_file(path), sha256_file(crosswalk)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        survey = list(csv.DictReader(stream))
    with crosswalk.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    if not rows or len(survey) != len(rows):
        raise ValueError("crosswalk and survey size mismatch")
    for key in ("runtime_agent_id", "household_id", "survey_id", "persona_id", "source_row_index"):
        if len({row[key] for row in rows if row[key]}) != len(rows):
            raise ValueError(f"duplicate or missing {key}")
    result = {}
    for row in rows:
        idx = int(row["source_row_index"])
        if (
            row["verification_status"] != "verified"
            or row["source_hash"] != source_sha
            or not 0 <= idx < len(survey)
            or row["survey_id"] != row["persona_id"]
            or row["runtime_agent_id"] != f"hh_{int(row['household_id']):04d}"
        ):
            raise ValueError("invalid survey crosswalk binding")
        result[row["runtime_agent_id"]] = PersonaEvidenceV1.from_survey(
            survey[idx], row, source_sha256=source_sha, crosswalk_sha256=crosswalk_sha
        )
    return result


@dataclass(frozen=True)
class BiographySlots:
    """Only two literal placeholders may vary. Whitespace and Unicode remain byte-exact."""

    template: str

    def __post_init__(self):
        if any(self.template.count(token) != 1 for token in ("{tenure}", "{age_band}")):
            raise ValueError("one tenure and one age_band placeholder required")
        if re.search(r"[{}]", self.template.replace("{tenure}", "").replace("{age_band}", "")):
            raise ValueError("unexpected biography slot")

    def render(self, *, tenure: str, age_band: str) -> str:
        if tenure not in {"Tenant", "Homeowner", "Co-owner", "Subtenant", "Free housing"}:
            raise ValueError("unrecognized tenure label")
        if age_band not in {_age_band(a) for a in range(121)}:
            raise ValueError("unrecognized age band")
        return self.template.format(tenure=tenure, age_band=age_band)

    def assert_match(self, text: str, *, tenure: str, age_band: str) -> None:
        if text.encode() != self.render(tenure=tenure, age_band=age_band).encode():
            raise ValueError("biography changed outside the declared label swap")


_BANNED = re.compile(
    r"\b(?:demand response|dr participant|grid flexibility|peak shaving|load shifting|"
    r"grid operator|willingness score|survey respondent|setpoint tolerance|"
    r"energy optimi[sz]ation|hems|kwh|chf)\b",
    re.IGNORECASE,
)
_DEVICES = {
    "dishwasher": r"dish[ -]?washers?",
    "washer": r"washers?|washing machines?",
    "dryer": r"(?:tumble )?dryers?",
    "electric_stove": r"electric stoves?",
    "refrigerator": r"refrigerators?|fridges?",
    "oven": r"ovens?",
    "kettle": r"kettles?",
    "microwave": r"microwaves?",
    "television": r"televisions?|tvs?",
    "desktop_and_laptop": r"desktop(?: computers?)?|laptops?",
    "Vacuum_cleaner": r"vacuum cleaners?",
    "air_conditioner": r"air conditioners?",
    "cooling_fans": r"cooling fans?",
}
_NEGATED = re.compile(
    r"\b(?:no|neither|nor|without(?: relying on)?|rather than|lacks?|"
    r"does not (?:own|have|use)|doesn['’]t (?:own|have|use)|"
    r"do not (?:own|have|use)|don['’]t (?:own|have|use))\b(?:[\w'-]*\s+){0,8}$"
)
_SHARED = r"\b(?:shared|communal|common|building['’]s)\b"
_PRIVATE = r"(?:private|in[- ]unit|own|personal) (?:laundry|washer|washing machine|machine)"
_FIXED = (
    r"(?:fixed|assigned|reserved) (?:(?:[\w-]+ ){0,4}(?:slot|booking)s?|"
    r"(?:(?:laundry|washing|building|wash|room) ){0,3}(?:hours?|schedules?|times?|days?))"
)
_HARDWARE = r"(?:smart[- ]home (?:hub|controller|devices?)|home energy (?:manager|management system))"


def _claims(text: str, pattern: str):
    """Limit negation and shared-use evidence to the local clause of each mention."""
    for clause in re.split(r"[.,;:!?\n—]|\b(?:but|whereas|while|though)\b|(?=\brather than\b)", text):
        for match in re.finditer(rf"\b(?:{pattern})\b", clause):
            prefix = clause[: match.start()]
            suffix = clause[match.end() :]
            negative = bool(
                _NEGATED.search(prefix)
                or re.match(r"\s+(?:is|are) (?:absent|missing|unavailable|not installed)\b", suffix)
            )
            yield clause, negative


def validate_biography_v4(text: str, evidence: PersonaEvidenceV1) -> list[str]:
    """Return stable hard-gate violations. The empty list denotes a pass."""
    errors = []
    if not 180 <= len(text.split()) <= 280:
        errors.append("word_count")
    if not 2 <= len(re.split(r"\n\s*\n", text.strip())) <= 3:
        errors.append("paragraph_count")
    plain = " ".join(text.casefold().replace("’", "'").split())
    if _BANNED.search(re.sub(r"[-\s]+", " ", plain)) or re.search(r"\d(?:kwh|chf)\b", plain):
        errors.append("focalism")
    # Common words are labels only at field boundaries. Prose may introduce
    # a list with a colon, as in "a quiet evening at home: dinner and a book".
    labels = {
        m.group(1).casefold()
        for m in re.finditer(r"""(?:^|[.!?;,{|])\s*["']?(\w+)["']?\s*:""", text, re.MULTILINE)
    }
    for name in (*evidence.evidence, *PRIVATE):
        pattern = rf"(?<!\w){re.escape(name.casefold())}(?!\w)"
        if "_" not in name:
            pattern += r"\s*="
        if name.casefold() in labels or re.search(pattern, plain):
            errors.append("raw_column")
            break
    if re.search(
        r"\bhh_\d+|\b(?:household|persona|survey)[ _-]?id\b|\b\d+(?:\.\d+)?\s*°\s*[cf]\b", plain
    ):
        errors.append("identifier_or_temperature")
    if (
        re.search(r"\b(?:lives?|living) alone\b", plain)
        and evidence.observed("Total_number_members") != "1"
    ):
        errors.append("household_size")
    if (
        re.search(r"\b(?:lives?|living) with (?:a |his |her |their )?", plain)
        and evidence.observed("Total_number_members") == "1"
    ):
        errors.append("household_size")
    for age in re.findall(
        r"\b(\d{1,3})[ -]year[ -]old (?:woman|man|resident|tenant|homeowner)\b", plain
    ):
        if age != evidence.observed("age"):
            errors.append("respondent_age")
    if any(s in re.sub(r"(?<=\d)-(?=\d)", "–", plain) and s != evidence.age_band for s in {_age_band(a) for a in range(121)}):
        errors.append("age_band")
    if (
        evidence.observed("gender") == "Woman"
        and re.search(r"\bhe is a\b", plain)
        or evidence.observed("gender") == "Man"
        and re.search(r"\bshe is a\b", plain)
    ):
        errors.append("respondent_gender")
    dwelling = evidence.observed("house_type")
    if (dwelling == "Apartment" and re.search(r"\b(?:terraced|detached) house\b", plain)) or (
        dwelling and dwelling.endswith("house") and re.search(r"\b(?:flat|apartment)\b", plain)
    ):
        errors.append("dwelling")
    owns = re.search(
        r"\b(?:home[- ]?owner|owner[- ]occupier|owns? (?!no\b)(?:\w+ ){0,8}(?:flat|home|house|apartment)(?![- ](?:hub|devices?|controller)))\b",
        plain,
    )
    rents = re.search(r"\b(?:tenant|renter|renting|rents)\b", plain)
    if (owns and evidence.tenure != "Homeowner") or (rents and evidence.tenure != "Tenant"):
        errors.append("tenure")
    central = re.search(
        r"\b(?:collective(?:ly)?|centrally (?:managed|controlled)|managed centrally|"
        r"building[- ]managed|central building heat pump)\b",
        plain,
    )
    individual = re.search(
        r"\b(?:individual(?:ly)? (?:heating|heat pump|control|controlled)|"
        r"(?:controls?|manages?) (?:\w+ ){0,3}heating (?:\w+ ){0,2}(?:directly|individually)|"
        r"(?:heating|heat) (?:is )?(?:individually|personally) controlled|"
        r"(?:controls?|manages?) (?:her|his|their) own heating|"
        r"(?:heating|heat) is (?:individual|under (?:her|his|their) control)|"
        r"(?:full|sole|direct) control (?:over|of) (?:\w+ ){0,2}heating)\b",
        plain,
    )
    if any(
        not neg and evidence.observed("heat_pumps_has") != "Yes"
        for _, neg in _claims(plain, "heat[ -]pumps?")
    ):
        errors.append("heat_pump")
    if (central and evidence.heating_control != "Collective") or (
        individual and evidence.heating_control != "Individual"
    ):
        errors.append("heating_control")
    for device, pattern in _DEVICES.items():
        count = evidence.count_lower_bound(device)
        for clause, negative in _claims(plain, pattern):
            if device in ("washer", "dryer") and re.search(_SHARED, clause) and not negative:
                if evidence.observed("washer_dryer_shared") != "Yes":
                    errors.append("shared_laundry")
                continue
            if (not negative and not count) or (negative and count):
                errors.append(f"ownership:{device}")
    shared = any(not neg for _, neg in _claims(
        plain, r"(?:shared|communal|common) (?:\w+ ){0,2}(?:laundry|washing)"
    ))
    private = any(not neg for _, neg in _claims(plain, _PRIVATE))
    fixed = any(not neg for _, neg in _claims(plain, _FIXED))
    flexible = re.search(
        r"\b(?:flexible (?:\w+ ){0,2}(?:laundry|booking|slots?)|"
        r"(?:laundry|wash\w*) (?:\w+ ){0,4}(?:whenever|any time)|no fixed slot)\b",
        plain,
    )
    if (shared and evidence.observed("washer_dryer_shared") != "Yes") or (
        private and not evidence.count_lower_bound("washer")
    ):
        errors.append("laundry_access")
    if (fixed and evidence.laundry != "Shared-Fixed") or (
        flexible and evidence.laundry == "Shared-Fixed"
    ):
        errors.append("laundry_booking")
    hardware = _HARDWARE
    if evidence.hems_present is None:
        hardware += r"(?! ownership is (?:unspecified|unknown)\b)"
    for _, negative in _claims(plain, hardware):
        if evidence.hems_present is None or evidence.hems_present == negative:
            errors.append("automation_hardware")
    if (
        re.search(
            r"\b(?:delegates?|allows?|lets?|authori[sz]es?) (?:\w+ ){0,6}(?:automated|automatic|automation|system) "
            r"(?:\w+ ){0,5}(?:heating|temperature)\b",
            plain,
        )
        and evidence.heating_delegation is not True
    ):
        errors.append("heating_delegation")
    if re.search(r"\b(?:uses?|has|owns?) (?:\w+ ){0,2}timers?\b", plain) and (
        "timer" not in (evidence.observed("cooling_needs") or "").casefold()
    ):
        errors.append("timer_evidence")
    return list(dict.fromkeys(errors))
