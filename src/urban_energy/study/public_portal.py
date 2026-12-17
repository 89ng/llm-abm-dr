"""English release projection of the Lausanne portal's bilingual template and data."""
from __future__ import annotations

from contextlib import contextmanager
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

TABS = {
    "project-overview": "01 Project Overview",
    "spatial": "02 Spatial Map",
    "temporal": "03 Profiles & Equity",
    "inspector": "04 Building Inspector",
    "method-dr": "Framework & DR",
    "validation": "Validation",
}
CLIMATE = {
    "1pct": ("1% Growth · Moderate Climate", "1% Moderate"),
    "2pct": ("2% Growth · High Warming (+2.5°C, ~RCP 6)", "2% High Warming (~RCP 6)"),
}
TECHNOLOGY = {"te": "Economic-Only", "m1m2m3": "Behavioral + Social"}
STATUS = ("Preliminary results — actively updated. Energy system projections are live; urban water "
          "indicators currently show provisional values while water-system modeling is still being finalized.")
BADGE = "Preliminary · Updating"
WATER = {
    "domestic_consumption_l_person_day": "Provisional domestic water volume divided by resident-days.",
    "water_reuse_pct": "Provisional reused water share of domestic water demand.",
    "runoff_m3_event": "Provisional runoff reference for a 250 m cell under 20 mm rainfall.",
    "flood_depth_m": "Provisional local inundation depth reference.",
}
SETUP = {
    "2050 building stock & growth": (
        f"{CLIMATE['1pct'][0]} (32,146 buildings, 151,293 dwellings) and "
        f"{CLIMATE['2pct'][0]} (40,705 buildings, 195,464 dwellings). These inventory totals come from "
        "the Lausanne 2050 synthetic building stock. Energy results use a stratified residential simulation."
    ),
    "Climate trajectories": (
        "Moderate Climate represents typical Lausanne weather. High Warming (+2.5°C, ~RCP 6) applies the "
        "MeteoSwiss CH2025 +2.5°C global warming signal for Pully/Lausanne, aligned with an "
        "upper-intermediate ~RCP 6 trajectory."
    ),
    "Energy & comfort conventions": (
        "Rooftop solar assumes 50% of suitable roof area at 0.20 kWp/m² (0.10 kWp/m² effective). "
        "Space heating and cooling use a dynamic two-node building thermal model with outdoor- and "
        "supply-temperature-dependent heat pump COP. Occupied comfort tracks winter exposure below "
        "19°C and summer overheating above 28°C."
    ),
    "Release status": (
        "Preliminary results under active update. Energy and demand-response results are active; "
        "urban water indicators are provisional and still being finalized."
    ),
}


@contextmanager
def destination(output: Path, study: Path, stock: Path):
    """Build from scratch, never following stale output links or replacing an internal package."""
    protected = [stock, *(study / name for name in ("portal", "dashboard", "scenarios", "scenario_2pct_wfh"))]
    if (output.is_symlink() or study.resolve().is_relative_to(output.resolve())
            or any(output.resolve().is_relative_to(path.resolve()) for path in protected)):
        raise ValueError("refusing protected public portal destination")
    if output.exists() and any(output.iterdir()):
        marker = output / "data/core.json"
        if not marker.is_file() or json.loads(marker.read_bytes()).get("release") != "public":
            raise ValueError("public portal requires an empty directory or a previous public build")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as tmp:
        staged = Path(tmp) / "site"
        yield staged
        previous = Path(tmp) / "previous"
        if output.exists():
            output.rename(previous)
        try:
            staged.rename(output)
        except OSError:
            if previous.exists():
                previous.rename(output)
            raise


def public_copy(text: str) -> str:
    return (text.replace("all HERUS buildings", "all buildings in the synthetic building stock")
            .replace("HERUS stock", "the synthetic building stock")
            .replace("HT-conditioned", "conditioned").replace("HT weights", "sampling weights")
            .replace("HT dwelling", "weighted dwelling").replace("LR + HR", "Light + Heavy")
            .replace("direct_2h_staggered", "2h staggered DR").replace(" (id_city)", "")
            .replace("under WCC", "using weather-compensated control")
            .replace("GWh_th", "GWhₜₕ").replace("GWh_e", "GWhₑ").replace("kW_e", "kWₑ")
            .replace("kW_th", "kWₜₕ").replace("MW_th", "MWₜₕ").replace("MW_e", "MWₑ"))


def project_core(core: dict) -> None:
    # Replace rather than mutate the bilingual module-level metric and water dictionaries.
    core["release"] = "public"
    core["climate"] = CLIMATE
    core["technology_labels"] = TECHNOLOGY
    core["water"] = dict({key: core["water"][key] for key in WATER}, status="provisional",
                         badge=BADGE, note_en=STATUS)
    core["primary_energy_profile"] = english_fields(core["primary_energy_profile"])
    definitions = {}
    for key, item in core["metric_definitions"].items():
        if key == "ev_peak_kw":
            continue
        definition = english_fields(item)
        definition["label_en"] = public_copy(item["label_en"])
        definition["definition_en"] = WATER.get(key, public_copy(item["definition_en"]))
        definitions[key] = definition
    core["metric_definitions"] = definitions
    for key, scenario in core["scenarios"].items():
        entry = core["scenarios"][key] = english_fields(scenario)
        full, short = CLIMATE[entry["growth"]]
        tech = TECHNOLOGY[entry["technology"]]
        wfh = entry["occupancy"] == "wfh"
        entry["label_en"] = f"{full} · {tech} · {'Expanded WFH' if wfh else 'Routine'}"
        entry["short_en"] = f"{short} · {tech} · {'WFH' if wfh else 'Routine'}"
        entry["kpis"].pop("ev_peak_kw", None)
        entry["kpis"].pop("ev_status", None)
        meta = entry["summary"]["meta"]
        meta.pop("provenance")
        meta.pop("achieved_cluster0_share", None)
        meta["wfh_target"] = meta.pop("target_cluster0_share", None)
        meta["scenario"] = entry["label_en"]


def english_fields(record: dict) -> dict:
    return {k: v for k, v in record.items() if not k.endswith("_zh")}


def project_methods(reference: dict) -> dict:
    graph = reference["flowcharts"]["dr"]
    graph["title"] = [graph["title"][1]]
    titles = {"stock": "Synthetic building stock", "replay": "Residential activity profiles",
              "report": "Citywide estimates"}
    for node in graph["nodes"]:
        node["title"] = [titles.get(node["id"], node["title"][1])]
        node["detail"] = [[line[1]] for line in node["detail"]]
        if node["id"] == "weather":
            node["detail"] = [["Weather and solar profiles"]]
        elif node["id"] == "engine":
            node["detail"][0] = ["Two-node model · Heat pump COP"]
        elif node["id"] == "report":
            node["detail"][0] = ["Weighted residential totals"]
    return {"flowcharts": {"dr": graph}, "survey_stats": reference["survey_stats"],
            "single_day_demo": reference["single_day_demo"]}


def project_validation(data: dict | None) -> dict | None:
    if not data:
        return None
    data.pop("ablation", None)
    data["ekz"].pop("replay", None)
    data["stock"]["coverage"]["label"] = "2024 Lausanne synthetic building stock ({0} buildings)"
    data["pv"]["production_PV50"]["clock"] = "Typical Lausanne weather, local standard time"
    data["cooling"].pop("legacy_A0", None)
    return data


class _Template(HTMLParser):
    """Read the well-nested dashboard template without an external HTML dependency."""

    def __init__(self):
        super().__init__()
        self.tree = ET.TreeBuilder()

    def handle_starttag(self, tag, attrs):
        self.tree.start(tag, {k: v if v is not None else "" for k, v in attrs})
        if tag in {"meta", "link", "input", "br", "hr", "img"}:
            self.tree.end(tag)

    def handle_endtag(self, tag):
        self.tree.end(tag)

    def handle_data(self, data):
        self.tree.data(data)


def render_html(template: str) -> str:
    parser = _Template()
    parser.feed(template)
    parser.close()
    root = parser.tree.close()
    root.attrib.update({"lang": "en", "class": "portal public"})
    ids = {node.get("id"): node for node in root.iter() if node.get("id")}
    # The internal app clones these cards from Legacy Overview during init.
    cards = ids["layer-overview"]
    for node in cards.iter():
        if node.get("id", "").startswith("comparison-"):
            node.set("id", "po-" + node.get("id"))
    ids["po-cards"].extend(cards)
    for parent in list(root.iter()):
        for node in list(parent):
            if (node.get("id") == "lang-switch"
                    or node.get("role") == "tab" and node.get("data-layer") not in TABS
                    or node.get("role") == "tabpanel" and node.get("id", "").removeprefix("layer-") not in TABS
                    or node.tag == "details" and ids["validation-ablation"] in node.iter()):
                parent.remove(node)
    # Portal scenario selectors are populated from the eight public records.
    ids["ctrl-scenario"][:] = []
    for node in root.iter():
        attrs = node.attrib
        for source, target in (("data-i18n-aria", "aria-label"), ("data-i18n-placeholder", "placeholder")):
            if source in attrs:
                attrs[target] = attrs.pop(source).replace("Illustrative day", "Representative day")
        if "data-i18n" in attrs:
            node.text = public_copy(attrs.pop("data-i18n"))
        if "data-i18n-html" in attrs:
            fragment = ET.fromstring(f'<span>{attrs.pop("data-i18n-html")}</span>')
            node.text, node[:] = fragment.text, list(fragment)
        if node.get("role") == "tab":
            node.text = TABS[attrs["data-layer"]]
        if node.get("class") == "setup-drawer":
            node.set("class", "setup-drawer study-setup")
        if node.get("class") == "placeholder":
            node.set("class", "provisional")
            node.text = BADGE
        if node.text and node.text.startswith("Once the water model"):
            node.text = "Provisional reference values. Scenario-specific urban water results are currently being updated."
        if node.text and node.text.startswith("City totals weight the 480"):
            node.text = ("Each simulated building represents similar homes across the city. Each 250 m cell "
                         "combines simulated results with estimates for other buildings in the same group.")
    for label in root.iter("label"):
        select = label.find("select")
        if select is not None and select.get("id") in {
            "ctrl-scenario", "ctrl-spatial-a", "ctrl-spatial-b", "po-pair-a", "po-pair-b",
            "water-pair-a", "water-pair-b", "tech-ctx-left", "tech-ctx-right",
        }:
            label.remove(select)
            wrapper = ET.SubElement(label, "span", {"class": "scenario-choice"})
            wrapper.append(select)
            ET.SubElement(wrapper, "span", {"class": "scenario-caption", "aria-hidden": "true"})
    for btn in ids["po-matrix-layout"].findall("button"):
        active = btn.get("data-value") == "quad-2x3"
        btn.set("class", "seg-btn active" if active else "seg-btn")
        btn.set("aria-pressed", str(active).lower())
    ids["technology-title"].text = "Technology Diffusion · Economic-Only vs. Behavioral + Social"
    ids["comparison-weather"].text = ""
    ids["po-exclusions"].text = STATUS
    for title, description in SETUP.items():
        item = ET.SubElement(ids["study-setup"], "div")
        ET.SubElement(item, "dt").text = title
        ET.SubElement(item, "dd").text = description
    fields = ["Heating and evening participation", "Temperature tolerance", "Evening willingness",
              "Appliance control consent", "Maximum delay"]
    headers = ids["layer-method-dr"].findall(".//th[code]")
    for header, label in zip(headers, fields, strict=True):
        header[:], header.text = [], label
    return "<!doctype html>\n" + ET.tostring(root, encoding="unicode", method="html") + "\n"


def write_assets(assets: Path, output: Path) -> None:
    html = render_html((assets / "index.html").read_text(encoding="utf-8"))
    js = (assets / "app.js").read_text(encoding="utf-8")
    css = (assets / "styles.css").read_text(encoding="utf-8")
    # Exclude internal metadata readers and unused bilingual copy from the downloadable source.
    js = re.sub(r"(?ms)^ +// @internal-begin$.*?^ +// @internal-end$", "", js)
    if "@internal-" in js:
        raise ValueError("unpaired internal JavaScript block")
    unused = re.compile(r"[\u4e00-\u9fff]|\bTE\b|M1\+M2\+M3|[Pp]laceholder|PopSynth|\bHT-|Cluster 0|"
                        r"21-day|LR\+HR|Worst-case|\bBAU\b|TMYx|GWL")
    # Keep t(zh, en, ...) argument positions intact. Copy in this asset uses double-quoted literals.
    js = re.sub(rf'"[^"\n]*(?:{unused.pattern})[^"\n]*"', '""', js)
    if re.search(r"[\u4e00-\u9fff]", html + js):
        raise ValueError("untranslated public asset")
    for name, text in (("index.html", html), ("app.js", js), ("styles.css", css.replace(".placeholder", ".provisional"))):
        (output / name).write_text(text.replace("direct_2h_staggered", "staggered"), encoding="utf-8")
