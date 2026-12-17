"""Build and optionally serve the Lausanne 2050 interactive dashboard."""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from contextlib import nullcontext
import csv
import functools
from html import escape
import http.server
import json
from math import hypot, isfinite
import shutil
import socketserver
from pathlib import Path
from statistics import mean, quantiles
from xml.etree import ElementTree as ET

ASSETS_DIR = Path(__file__).resolve().parent / "dashboard_assets"
DEFAULT_INPUT = Path("outputs/lausanne_480_study_2026-11-29/dashboard_data.json")
DEFAULT_OUTPUT = Path("outputs/lausanne_480_study_2026-11-29/dashboard")
DEFAULT_BOUNDARY = Path("outputs/thermal_parameter_map_2026-10-22/boundary.geojson")
DEFAULT_THERMAL_MAP = Path("outputs/thermal_parameter_map_2026-10-22/data.json")
DEFAULT_COMMUNES = Path("PopSynth-main/PopSynth-main/validation/results/A_D_counts_by_municipality.csv")
STUDY_BBOX = (6.49, 46.48, 6.81, 46.64)
# The source has no canton field. These are the Fribourg communes in the study bbox.
FRIBOURG_CONTEXT = {"Auboranges", "Ecublens (FR)", "Montet (Glâne)", "Rue"}
REPO_ROOT = Path(__file__).resolve().parents[3]
GEAK_CSV = Path("data/reference/thermal/Pongelli_2023_construction_priors.csv")
TAU_EDGES = [0, 20, 40, 60, 80, 100, 140, 200]  # Final bin includes every value at or above 140 h.
QB_DEFAULT_CAPACITY = 119.4  # Wh/(m²·K)
DIAGRAM_FILES = {
    "dr": "01_coupled_dr_workflow.drawio",
    "nonhvac": "02_non_hvac_simulator_architecture.drawio",
}


def _shares(values, categories):
    counts = Counter(values)
    n = sum(counts.values())
    return {str(category): counts[category] / n if n else None for category in categories}


def _distribution(values):
    if not values:
        return {}
    q1, median, q3 = quantiles(values, n=4, method="inclusive") if len(values) > 1 else values * 3
    return {"min": min(values), "q1": q1, "median": median, "mean": mean(values), "q3": q3, "max": max(values)}


def _histogram(values, edges):
    bins = [0] * (len(edges) - 1)
    for value in values:
        bins[min(bisect_right(edges, value) - 1, len(bins) - 1)] += 1
    return {"edges": edges, "counts": bins}


def _thermal_quantiles(values, percentiles=(10, 25, 50, 75, 90)):
    if not values:
        return {}
    cuts = quantiles(values, n=100, method="inclusive") if len(values) > 1 else values * 99
    return {f"p{p}": round(cuts[p - 1], 3) for p in percentiles}


def _paired_thermal_row(h, c_orig, c_geak):
    return h, c_orig, c_geak, c_orig / h, c_geak / h


def _tau_summary(rows):
    metrics = ("h_over_a", "c_orig", "c_geak", "tau_orig", "tau_geak")
    values = dict(zip(metrics, zip(*rows))) if rows else dict.fromkeys(metrics, ())
    return {
        "n": len(rows),
        "edges": TAU_EDGES,
        **{f"{key}_counts": _histogram(values[key], TAU_EDGES)["counts"] for key in ("tau_orig", "tau_geak")},
        **{key: _thermal_quantiles(value) for key, value in values.items()},
    }


def _fast_time_constant(row):
    """Return the fast decay time of the unforced 2R2C model, in hours."""
    fields = ("c_air_J_K", "c_mass_J_K", "h_out_W_K", "h_out_mass_W_K", "h_mass_W_K")
    if any(row.get(field) in (None, "") for field in fields):
        return None
    values = [float(row[key]) for key in fields]
    c_air, c_mass, h_air, h_envelope_mass, h_couple = values
    if not all(isfinite(value) and value >= 0 for value in values) or min(c_air, c_mass) == 0:
        return None
    # The matrix is similar to a symmetric one after scaling by sqrt(C).
    a = -(h_air + h_couple) / c_air
    d = -(h_envelope_mass + h_couple) / c_mass
    fast_eigenvalue = (a + d - hypot(a - d, 2 * h_couple / (c_air * c_mass)**0.5)) / 2
    return -1 / fast_eigenvalue / 3600 if fast_eigenvalue < 0 else None


def _lv95_grid(lat, lon):
    # Swisstopo's WGS84-to-LV95 approximation, also used for the Canvas basemap.
    lp = (lat * 3600 - 169028.66) / 10000
    bp = (lon * 3600 - 26782.5) / 10000
    east = 2600072.37 + 211455.93 * bp - 10938.51 * bp * lp - 0.36 * bp * lp**2 - 44.54 * bp**3
    north = 1200147.07 + 308807.95 * lp + 3745.25 * bp**2 + 76.63 * lp**2 - 194.56 * bp**2 * lp + 119.79 * lp**3
    return int(east // 250), int(north // 250)


def load_thermal_map(path: Path, sample) -> dict:
    """Summarize paired stock data and the study's own sampled thermal parameters."""
    from .regional_480 import lv95_to_wgs84

    regional, sampled, fast = [], [], []
    cells = defaultdict(list)
    west, south, east, north = STUDY_BBOX
    fields = ("lat", "lon", "h_over_a_w_m2k", "c_original_wh_m2k", "c_geak_wh_m2k")
    buildings = json.loads(path.read_text(encoding="utf-8"))["buildings"] if path.is_file() else []
    for building in buildings:
        values = [building.get(field) for field in fields]
        if not all(isinstance(v, (int, float)) and isfinite(v) for v in values):
            continue
        lat, lon, h, c_orig, c_geak = values
        if min(h, c_orig, c_geak) <= 0:
            continue
        pair = _paired_thermal_row(h, c_orig, c_geak)
        regional.append(pair)
        if west <= lon <= east and south <= lat <= north:
            cells[_lv95_grid(lat, lon)].append(pair)

    means = ("h_mean", "c_orig_mean", "c_geak_mean", "tau_orig_mean", "tau_geak_mean")
    grids = []
    for (gx, gy), rows in sorted(cells.items()):
        lat, lon = lv95_to_wgs84((gx + 0.5) * 250, (gy + 0.5) * 250)
        grids.append({
            "grid_x": gx, "grid_y": gy, "lat": round(lat, 4), "lon": round(lon, 4), "n": len(rows),
            **{key: round(mean(values), 2) for key, values in zip(means, zip(*rows))},
        })

    for row in sample:
        if not all(row.get(field) for field in ("ua_W_K", "area_m2", "c_J_K")):
            continue
        ua, area, capacity = (float(row[field]) for field in ("ua_W_K", "area_m2", "c_J_K"))
        if not all(isfinite(value) and value > 0 for value in (ua, area, capacity)):
            continue
        sampled.append(_paired_thermal_row(ua / area, QB_DEFAULT_CAPACITY, capacity / area / 3600))
        tau = _fast_time_constant(row)
        if tau is not None:
            fast.append(tau)
    return {
        "grids": grids,
        "tau_comparison": {
            "region_42k": _tau_summary(regional),
            "sample_480": {**_tau_summary(sampled), "tau_fast": _thermal_quantiles(fast, (10, 50, 90))},
        },
    }


def _survey_stats(paths):
    from .regional_480 import WET_DEVICES, load_survey

    groups, _, _, total = load_survey(*paths)
    stats = {"total_respondents": total, "matched_respondents": sum(map(len, groups.values())), "by_housing": {}}

    def proportion(values, n):
        return sum(values) / n if n else None

    for kind, traits in groups.items():
        n = len(traits)
        probs = [t.voluntary_accept_prob for t in traits]
        stats["by_housing"][kind] = {
            "n": n,
            "voluntary_accept_prob": {
                **_distribution(probs),
                "histogram": _histogram(probs, [0, 0.2, 0.4, 0.6, 0.8, 1]),
            },
            "tolerance_K": _shares((t.tolerance_K for t in traits), (0.0, 1.5, 3.0)),
            "never_evening": proportion((t.never_evening for t in traits), n),
            "hems_consent": {
                "overall": proportion((t.hems_consent for t in traits), n),
                **{device: proportion((t.hems_wet_devices[i] for t in traits), n)
                   for i, device in enumerate(WET_DEVICES)},
            },
            "wet_delay_max_h": {
                device: _shares((t.wet_delay_max_h[i] for t in traits), (1, 4, 24))
                for i, device in enumerate(WET_DEVICES)
            },
        }
    return stats


def _single_day_demos(weeks):
    from .regional_480 import ARMS, STEPS_DAY

    demo = {}
    for season in ("winter", "summer", "spring"):
        arms = weeks.get(season, {}).get("arms", {})
        if not all(arm in arms for arm in ARMS):
            continue
        series = {arm: arms[arm]["timeseries_15min"] for arm in ARMS}
        base = series["baseline"]
        starts = range(0, len(base["timestamps"]) - STEPS_DAY + 1, STEPS_DAY)
        if not starts:
            continue
        if season == "spring":
            # Choose the day with the clearest direct-control change in the wet-load profile.
            direct = series["direct_2h_staggered"]
            start = max(starts, key=lambda i: sum(
                abs(a - b) for a, b in zip(base["wet_mw"][i:i + STEPS_DAY], direct["wet_mw"][i:i + STEPS_DAY])
            ))
            fields = ("non_hvac_mw", "wet_mw")
            keys = ("baseline", "voluntary_dual", "direct_2h_staggered")
            name = "non_hvac_day"
        else:
            select = min if season == "winter" else max
            start = select(starts, key=lambda i: mean(base["t_out_C"][i:i + STEPS_DAY]))
            fields = ("total_elec_mw", "wet_mw", "pv_50_mw", "t_out_C", "mean_t_air_hp")
            fields += ("hp_elec_mw",) if season == "winter" else ("cool_elec_mw", "mean_t_air_other")
            keys = ARMS
            name = f"{season}_day"

        day = slice(start, start + STEPS_DAY)
        sliced = {arm: {field: series[arm][field][day] for field in fields} for arm in keys}
        if season == "spring":
            for data in sliced.values():
                data["base_dry_mw"] = [total - wet for total, wet in zip(data["non_hvac_mw"], data["wet_mw"])]
        demo[name] = {
            "season": season,
            "date": base["timestamps"][start][:10],
            "timestamps": base["timestamps"][day],
            "mean_t_out_C": mean(base["t_out_C"][day]),
            "arms": sliced,
        }
    return demo


def load_method_reference(bundle: dict, thermal_map_json: Path = DEFAULT_THERMAL_MAP) -> dict:
    """Read the same source inputs and quarter-hour results as the regional study."""
    from .regional_480 import ALPHA, CROSSWALK, PRIORS, RAW_SURVEY, SURVEY, csv_rows
    from .thermal_recipes import CAPACITY_TABLES, MASS_CLASSES, QB_ERA_H_SIGNATURE_KW_M2_K

    provenance = bundle["meta"].get("provenance", {})
    geak_priors = [
        {"building_type": row["building_type"], "construction_period": row["construction_period"],
         "n": int(row["n"]), **{f"{kind}_p": float(row[f"{kind}_p"]) for kind in MASS_CLASSES}}
        for row in csv_rows(REPO_ROOT / GEAK_CSV)
    ]
    buildings = bundle["buildings_table"]
    sample = (
        {row["egid"]: row for row in csv_rows(REPO_ROOT / provenance["sample_csv"])}
        if provenance.get("sample_csv") else {}
    )
    areas = [row["area_m2"] for row in buildings if row.get("area_m2") is not None]
    h_over_a = [
        round(float(sample[row["egid"]]["ua_W_K"]) / float(sample[row["egid"]]["area_m2"]), 5)
        for row in buildings if row["egid"] in sample
    ]
    return {
        "geak_priors": geak_priors,
        "sia_380_1_2009": {
            kind: {"MJ_m2_K": value / 1e6, "Wh_m2_K": value / 3600}
            for kind, value in CAPACITY_TABLES["sia380_1_2009_paper"].items()
        },
        "qb_era_h_signature_kW_m2_K": QB_ERA_H_SIGNATURE_KW_M2_K,
        "thermal_sample": {
            "n": len(buildings),
            "h_over_a_W_m2_K": _histogram(h_over_a, [0, 1, 1.6, 1.9, 2.05, 2.2]) if h_over_a else None,
            "mass_class_counts": dict(Counter(row["mass_class"] for row in buildings if row.get("mass_class"))),
            "era_counts": dict(Counter(row["era"] for row in buildings if row.get("era"))),
            "area_m2": _distribution(areas),
        },
        "thermal_map": load_thermal_map(thermal_map_json, sample.values()),
        "wcc": {
            "alpha": ALPHA,
            **{key: getattr(PRIORS, key) for key in (
                "wcc_supply_ref_C", "wcc_outdoor_ref_C", "wcc_slope", "wcc_supply_min_C",
                "wcc_supply_max_C", "wcc_outdoor_cutoff_C", "feedback_reference_C",
                "proportional_band_K", "close_offset_K",
            )},
        },
        "survey_stats": _survey_stats([
            REPO_ROOT / provenance.get(key, default)
            for key, default in (("survey_csv", SURVEY), ("raw_survey_csv", RAW_SURVEY), ("crosswalk_csv", CROSSWALK))
        ]),
        "single_day_demo": _single_day_demos(bundle["weeks"]),
        "flowcharts": _method_flowcharts(),
    }


def _method_flowcharts():
    def layout(title, cells, links):
        nodes = [
            {"id": key, "x": 16 + col * 270, "y": 16 + row * 114, "w": 236, "h": 70,
             "title": label, "detail": detail}
            for key, col, row, label, *detail in cells
        ]
        return {
            "title": title,
            "width": 1078,
            "height": max(node["y"] + node["h"] for node in nodes) + 16,
            "nodes": nodes,
            "edges": [
                {"source": source, "target": target, "exit": exit_side, "entry": entry_side}
                for source, target, exit_side, entry_side in links
            ],
        }

    return {
        "thermal": layout(("建筑热参数采样与双节点模型", "Thermal parameters and the two-node model"), [
            ("stock", 0, 0, ("HERUS 建筑底表", "HERUS building stock"),
             ("area_era_m2 · 年代 · 户数", "ERA, era, dwellings"),
             ("修复每户低于 20 m² 的面积", "Repair ERA below 20 m²/dwelling")),
            ("loss", 1, 0, ("QBuildings 比热损 H/A", "QBuildings heat loss H/A"),
             ("按建造年代赋值，按 LR/HR 修正", "Assign by era, adjust for LR/HR")),
            ("mass", 1, 1, ("GEAK / CECB 2009 热容 C/A", "GEAK / CECB 2009 C/A"),
             ("按住宅类型与建造年代抽样", "Sample by housing type and era")),
            ("rc", 2, 0, ("ISO 13790 · 2R2C", "ISO 13790 · 2R2C"),
             ("空气与蓄热体双节点", "Air and thermal mass nodes"), ("拆分热容、围护损失与得热", "Split capacity, loss and gains")),
            ("loads", 3, 0, ("运行与得热", "Operation and heat gains"),
             ("48 小时均温供暖阈值", "48-hour mean heating limit"),
             ("可逆制冷 · 立面得热 · 外遮阳", "Cooling · solar gains · blinds")),
        ], [
            ("stock", "loss", "right", "left"), ("stock", "mass", "bottom", "left"),
            ("loss", "rc", "right", "left"), ("mass", "rc", "right", "bottom"),
            ("rc", "loads", "right", "left"),
        ]),
        "dr": layout(("洛桑 2050 耦合模拟流程", "Lausanne 2050 coupled DR workflow"), [
            ("weather", 1, 0, ("气象与屋顶光伏", "Weather and rooftop PV"), ("EPW · pvlib · PV50", "EPW · pvlib · PV50")),
            ("survey", 2, 0, ("985 位问卷受访者", "985 survey respondents"),
             ("参与意愿 · 容忍度 · 托管同意", "Willingness · tolerance · consent")),
            ("replay", 3, 0, ("非暖通回放池", "Non-HVAC replay pool"), ("在室 · 户内用电 · 湿家电周期", "Occupancy · meter · wet cycles")),
            ("stock", 0, 1, ("HERUS PopSynth + REAL", "HERUS PopSynth + REAL"), ("洛桑 2050 住宅存量", "Lausanne 2050 housing stock"),
             ("32,145 栋 · 151,291 户", "32,145 buildings · 151,291 homes")),
            ("sample", 1, 1, ("分层抽样", "Stratified sampling"),
             ("480 栋 · 供暖系统 · 住宅规模", "480 buildings · heating · size class"),
             ("新建或既有 · 有无屋顶光伏", "New/existing · with/without PV")),
            ("engine", 2, 1, ("热物理与家电耦合", "Thermal and appliance model"),
             ("ISO 2R2C · WCC · Carnot 热泵", "ISO 2R2C · WCC · Carnot COP"),
             ("家电移峰改变室内得热", "Wet shifts change heat gains")),
            ("arms", 3, 1, ("五类 DR 机制", "Five DR cases"),
             ("基准 · 自愿 · 同步 · 错峰 · 5h", "Baseline, voluntary, three direct"), ("每 15 分钟模拟一次", "15-minute simulation steps")),
            ("report", 3, 2, ("Horvitz–Thompson 扩样", "Horvitz–Thompson expansion"),
             ("全城总量 · wₕ = 1/πₕ", "City totals · wₕ = 1/πₕ"), ("250 m 网格估算", "250 m grid estimates")),
        ], [
            ("stock", "sample", "right", "left"), ("sample", "engine", "right", "left"),
            ("weather", "engine", "bottom", "top"), ("survey", "engine", "bottom", "top"),
            ("replay", "engine", "bottom", "top"), ("engine", "arms", "right", "left"),
            ("arms", "report", "bottom", "top"),
        ]),
        "nonhvac": layout(("洛桑 2050 非暖通模拟器架构", "Lausanne 2050 non-HVAC simulator"), [
            ("features", 0, 0, ("社会人口学特征", "Demographic features"), ("13 项输入 + 下游聚类标签", "13 inputs + derived cluster label")),
            ("gmm", 1, 0, ("GMM 家庭聚类", "GMM household clusters"), ("聚类标签传给在室与家电模型", "Inputs to occupancy and appliances")),
            ("home", 2, 0, ("小时级马尔可夫在室", "Hourly Markov occupancy"), ("本研究在回放时校正周末白日在室", "Weekend daytime correction")),
            ("stock", 3, 0, ("家电存量与使用频率", "Appliance stock and use"), ("共享洗衣房 / 固定时间分类器", "Shared or fixed-time laundry")),
            ("activity", 3, 1, ("CTVMM 活动序列", "CTVMM activity sequences"), ("按在室状态裁剪", "Clip activity by occupancy")),
            ("power", 2, 1, ("15 分钟功率合成", "15-minute power profiles"), ("照明 · 常载 · 分设备负荷", "Lighting, base and device loads")),
            ("boundary", 1, 1, ("户内表与公用洗衣房边界", "Household meter boundary"), ("户内电表湿家电周期目录", "Private-meter wet cycles")),
            ("coupling", 0, 1, ("供需求响应模拟使用", "Inputs to the DR simulation"), ("按周期移峰并反馈室内得热", "Wet cycles and sensible gains")),
        ], [
            ("features", "gmm", "right", "left"), ("gmm", "home", "right", "left"),
            ("home", "stock", "right", "left"), ("stock", "activity", "bottom", "top"),
            ("activity", "power", "left", "right"), ("power", "boundary", "left", "right"),
            ("boundary", "coupling", "left", "right"),
        ]),
    }


PORTS = {"left": (0, 0.5), "right": (1, 0.5), "top": (0.5, 0), "bottom": (0.5, 1)}


def _drawio_xml(name, graph, languages=("zh", "en")):
    mxfile = ET.Element("mxfile", host="app.diagrams.net")
    for index, lang in enumerate(languages):
        diagram = ET.SubElement(mxfile, "diagram", id=f"{name}-{lang}", name=graph["title"][index])
        _drawio_page(diagram, graph, index)
    ET.indent(mxfile)
    return ET.tostring(mxfile, encoding="utf-8", xml_declaration=True)


def _drawio_page(diagram, graph, index):
    model = ET.SubElement(diagram, "mxGraphModel", grid="1", gridSize="10", page="1",
                          pageWidth=str(graph["width"]), pageHeight=str(graph["height"]))
    root = ET.SubElement(model, "root")
    ET.SubElement(root, "mxCell", id="0")
    ET.SubElement(root, "mxCell", id="1", parent="0")
    for node in graph["nodes"]:
        title = escape(node["title"][index])
        detail = "<br>".join(escape(line[index]) for line in node["detail"])
        cell = ET.SubElement(
            root, "mxCell", id=node["id"], parent="1", vertex="1",
            value=f"<b>{title}</b><br>{detail}",
            style="rounded=0;whiteSpace=wrap;html=1;fillColor=#f8faf9;strokeColor=#899c98;"
                  "fontColor=#142628;fontSize=14;",
        )
        ET.SubElement(cell, "mxGeometry", x=str(node["x"]), y=str(node["y"]),
                      width=str(node["w"]), height=str(node["h"]), attrib={"as": "geometry"})
    for i, edge in enumerate(graph["edges"]):
        exit_x, exit_y = PORTS[edge["exit"]]
        entry_x, entry_y = PORTS[edge["entry"]]
        cell = ET.SubElement(
            root, "mxCell", id=f"edge-{i}", parent="1", edge="1",
            source=edge["source"], target=edge["target"],
            style="edgeStyle=orthogonalEdgeStyle;rounded=0;html=1;strokeColor=#657b77;endArrow=block;"
                  f"exitX={exit_x};exitY={exit_y};entryX={entry_x};entryY={entry_y};",
        )
        ET.SubElement(cell, "mxGeometry", relative="1", attrib={"as": "geometry"})


def load_map_boundaries(boundary_path: Path, communes_path: Path) -> dict:
    """Extract overlapping GeoJSON polygons, retaining ring and multipart structure."""
    result = {"lake": [], "study_communes": [], "context_communes": [], "missing_study_communes": []}
    if not boundary_path.is_file():
        return result

    from shapely.geometry import box, shape

    sectors = {}
    if communes_path.is_file():
        with communes_path.open(encoding="utf-8-sig", newline="") as source:
            sectors = {row["name"]: row["sector"] for row in csv.DictReader(source)}

    bounds = box(*STUDY_BBOX)
    geojson = json.loads(boundary_path.read_text(encoding="utf-8"))
    for feature in geojson["features"]:
        properties = feature["properties"]
        name, kind = properties["name"], properties["kind"]
        if kind != "municipality" and (kind, name) != ("lake", "Lac Léman"):
            continue
        geometry = shape(feature["geometry"])
        if geometry.geom_type not in {"Polygon", "MultiPolygon"} or not geometry.intersects(bounds):
            continue
        # Keep the source rings for each visible polygon, including interior holes.
        polygons = geometry.geoms if geometry.geom_type == "MultiPolygon" else (geometry,)
        rings = [
            [
                [[round(point[0], 4), round(point[1], 4)] for point in ring.coords]
                for ring in (polygon.exterior, *polygon.interiors)
            ]
            for polygon in polygons
            if polygon.intersects(bounds)
        ]
        if kind == "lake":
            result["lake"].extend(rings)
        elif name in sectors:
            centroid = geometry.centroid
            result["study_communes"].append({
                "name": name, "sector": sectors[name], "rings": rings,
                "centroid": [round(centroid.x, 4), round(centroid.y, 4)],
            })
        elif name not in FRIBOURG_CONTEXT and properties.get("canton", "VD") == "VD":
            result["context_communes"].append({"name": name, "rings": rings})
    result["missing_study_communes"] = sorted(sectors.keys() - {row["name"] for row in result["study_communes"]})
    return result


def load_validation_summary(study_dir: Path) -> dict | None:
    """Select the records used by V1 from the two study reports."""
    report_path = study_dir / "validation_report.json"
    ablation_path = study_dir / "baseline_ablation.json"
    if not report_path.is_file() or not ablation_path.is_file():
        return None
    report = json.loads(report_path.read_text(encoding="utf-8"))
    ablation = json.loads(ablation_path.read_text(encoding="utf-8"))
    checks = {row["check"]: row["metrics"] for row in report["checks"]}
    stock, heating, meters, appliances, hp, sion, pv, cooling = (checks[i] for i in range(1, 9))

    def select(rows, **fields):
        return next(row for row in rows if all(row[key] == value for key, value in fields.items()))

    def pick(row, *keys):
        return {key: row[key] for key in keys}

    electricity = select(meters["electricity"], year=2024, scope="clean")
    gas = select(meters["gas"], year=2024)

    apartments = {year: select(appliances["groups"], year=year, dwelling_type="MFH") for year in (2024, 2050)}
    profile_fields = ("modeled_P_over_mean_96", "reference_P_over_mean_96",
                      "modeled_kW_dw_96", "reference_kW_dw_96", "evening_17_21_pct")
    profiles = {
        str(year): {
            season: {
                **{day: pick(group["profiles"][season][day], *profile_fields)
                   for day in ("weekday", "weekend", "all")},
                "weekly_peak_mean": group["profiles"][season]["weekly_peak_mean"],
            }
            for season in ("winter_djf", "summer_jja")
        }
        for year, group in apartments.items()
    }

    protocols = {}
    displayed_scores = ("evening_recovery_peak_vs_reference_18_20", "recovery_peak_minutes_after_cut",
                        "evening_event_recovery_peak_vs_reference_daily_peak")

    def peak_shed(event, curves, source):
        reference = curves[f"{source}_reference_normalized"]
        test = curves[f"{source}_cut_normalized"]
        peak = max(event, key=reference.__getitem__)
        return 1 - test[peak] / reference[peak]

    for protocol in sion["protocols"]:
        curves = protocol["curve_96"]
        event = range(72, 72 + protocol["cut_hours"] * 4)
        summary = {
            **pick(protocol, "curve_96", "thermal_drop", "n_sion_households"),
            "scores": pick(protocol["scores"], *displayed_scores),
            "original_peak_shed": {key: peak_shed(event, curves, source)
                                   for key, source in (("modeled", "model"), ("observed", "sion"))},
        }
        if ideal := protocol.get("alpha_1_0"):
            summary["alpha_1_0"] = {
                **pick(ideal, "curve_96", "thermal_drop", "warmup_days"),
                "scores": pick(ideal["scores"], *displayed_scores),
                "original_peak_shed": peak_shed(event, ideal["curve_96"], "model"),
            }
        protocols[protocol["protocol"]] = summary

    ablation_fields = ("stage", "useful_heat_gwh", "eui_kwh_m2", "jun_aug_heat_gwh", "win_cool_mwh_e",
                       "max_15min_heat_ramp_mw_th", "winter_2h_sync_cold19_dwkh", "summer_base_hot28_dwkh")
    return {
        "scorecard": [pick(row, "check", "classes", "status") for row in report["scorecard"]],
        "stock": {
            "coverage": pick(stock["coverage"], "buildings", "existing_dwellings_GKAT1020",
                             "existing_dwellings_all_residential", "existing_gkat1020_share",
                             "audited_non_existing_buildings", "label"),
            "post_2024_heating_updates": stock["heating"]["post_2024_updates"],
            "steps": stock["weather"]["civil_year_steps"],
            "max_closure_error_MWh": stock["closure"]["max_error_MWh"],
            "communes": select(meters["electricity"], year=2024, scope="all")["domain"]["n_communes"],
        },
        "heating": {
            **pick(heating, "matched_qbuildings", "sizing", "real_2050", "cozza"),
            "vintage": [row for row in heating["distributions"] if row["grouping"] == "vintage"],
        },
        "vaud": {
            "electricity": {
                "n_communes": electricity["domain"]["n_communes"],
                "estimates": electricity["bridge"]["estimates_GWh_e"],
                "deliveries": electricity["deliveries"],
                "error_pct": electricity["absolute_GWh"]["signed_error_pct"],
                "scenario_error_pct": {row["scenario"]: row["signed_error_pct"] for row in meters["table"]
                                       if row["year"] == 2024 and row["scope"] == "clean"
                                       and row["metric"] == "2024-model electricity bridge"},
            },
            "gas": {
                "n_communes": gas["domain"]["n_communes"],
                "estimates": gas["bridge"]["estimates"],
                "deliveries": gas["deliveries_26"],
                "error_pct": gas["comparison"]["signed_error_pct"],
                "scenario_error_pct": {row["scenario"]: row["signed_error_pct"] for row in meters["table"]
                                       if row["year"] == 2024 and row["metric"] == "2024-model gas bridge"},
                "regener_gkat1020_GWh_fuel": gas["regener_gkat1020"]["GWh_fuel"],
            },
        },
        "ekz": {
            "annual_mfh": {str(year): group["annual"] for year, group in apartments.items()},
            "mfh_profiles": profiles,
            "replay": select(appliances["replay_diagnostic"], year=2024),
            "hp": {
                "groups": [pick(row, "dwelling_type", "annual", "cold_p95_kW_e_dw",
                                "cold_p95_kW_e_dw_meter_equal") for row in hp["groups"]],
                **pick(hp, "temperature_bins", "scop"),
            },
        },
        "sion": {"protocols": protocols, "cooldown": sion["cooldown"]},
        "ablation": [pick(stage, *ablation_fields) for stage in ablation["stages"]],
        "pv": {
            **pick(pv, "hindcast", "production_PV50", "comparisons", "walch"),
            "vaud": pv["vaud_all_sectors"]["2024"],
            "orientations": stock["orientation_yield"]["kWh_per_kWp"],
        },
        "cooling": pick(cooling, "passive", "full_reversible_HP", "legacy_A0"),
    }


def load_baseline_2024(study_dir: Path) -> dict | None:
    """Translate the historical-weather closure to the dashboard's private-meter boundary."""
    report_path = study_dir / "validation_report.json"
    if not report_path.is_file():
        return None
    report = json.loads(report_path.read_text(encoding="utf-8"))
    closure = next(row["metrics"]["closure"] for row in report["checks"] if row["check"] == 1)

    def totals(row):
        heating = row["hp"] + row["resistance"]
        return {
            "non_hvac_mwh_e": row["private"],
            "hp_heating_mwh_e": row["hp"],
            "resistance_heating_mwh_e": row["resistance"],
            "electric_heating_mwh_e": heating,
            "hp_cooling_mwh_e": row["cool"],
            "total_electric_mwh_e": row["private"] + heating + row["cool"],
            "dh_mwh_th": row["DistrictHeating"],
            "other_mwh_th": row["Gas"] + row["Oil"] + row["Wood"],
            "pv_generation_mwh": row["pv"],
            "pv_self_consumed_mwh": row["self_consumed"],
        }

    annual = totals(closure["annual_MWh"])
    annual["pv_private_self_consumption"] = (
        annual["pv_self_consumed_mwh"] / annual["pv_generation_mwh"]
        if annual["pv_generation_mwh"] else None
    )
    return {
        "year": 2024,
        "monthly": {str(month): totals(closure["monthly_MWh"][str(month)]) for month in range(1, 13)},
        "annual": annual,
    }


def _fold_diurnal(values: list) -> list:
    """Average each 15-minute slot across the evaluation days."""
    diurnal = []
    for slot in range(96):
        observed = [value for value in values[slot::96] if value is not None]
        diurnal.append(mean(observed) if observed else None)
    return diurnal


def _baseline_wet_kwh_week(week: dict) -> float | None:
    """Integrate baseline wet power (MW) over the seven evaluation days."""
    wet_mw = week["arms"]["baseline"].get("timeseries_15min", {}).get("wet_mw")
    return 250.0 * sum(wet_mw[:672]) if wet_mw is not None else None


def _overview_summary(bundle: dict) -> dict:
    diurnal_fields = (
        "wet_mw", "hp_elec_mw", "cool_elec_mw", "pv_50_mw",
        "mean_t_air_hp", "mean_t_air_dh", "mean_t_air_other", "t_out_C",
    )
    spatial_fields = (
        "grid_x", "grid_y", "lat", "lon", "n_buildings", "winter_peak_shed_kw",
        "summer_peak_shed_kw", "wet_shifted_kwh_week", "winter_cold_staggered_kh_per_dw",
        "summer_overheat_28_staggered_kh_per_dw", "pv_50_annual_mwh",
    )
    weeks = {}
    for season, week in bundle["weeks"].items():
        arms = {}
        for arm, details in week["arms"].items():
            arms[arm] = {"kpis": details.get("kpis", {})}
            if arm in ("baseline", "direct_2h_staggered"):
                series = details.get("timeseries_15min", {})
                arms[arm]["diurnal_96"] = {
                    field: _fold_diurnal(series.get(field, [])) for field in diurnal_fields
                }
        weeks[season] = {
            "dr_potential": week.get("dr_potential", {}),
            "baseline_wet_kwh_week": _baseline_wet_kwh_week(week),
            "arms": arms,
        }
    annual = bundle["annual_baseline"]
    return {
        "meta": bundle["meta"],
        "annual_baseline": {"monthly": annual["monthly"], "total": annual["total"]},
        "weeks": weeks,
        "location_equity": bundle.get("location_equity", []),
        "spatial_grids": [
            {field: grid.get(field) for field in spatial_fields} for grid in bundle["spatial_grids"]
        ],
    }


def _write_json(path: Path, payload: dict, *, public=False) -> None:
    data = json.dumps(payload, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if public:
        # Keep arm keys consistent with the exported controls and script, including inspectors.
        data = data.replace(b'"direct_2h_staggered"', b'"staggered"')
    if not path.is_file() or path.read_bytes() != data:
        path.write_bytes(data)


def _scenario_detail(bundle: dict, insp_dir: Path, *, public=False) -> dict:
    insp_dir.mkdir(parents=True, exist_ok=True)
    primary = bundle.get("inspector_buildings", {})
    supplemental = bundle.get("inspector_buildings_supplemental", {})
    all_inspectors = {**primary, **supplemental}
    buildings_by_egid = {row["egid"]: row for row in bundle.get("buildings_table", [])}

    inspector_index = []
    stale_files = set(insp_dir.glob("*.json"))
    for egid, record in all_inspectors.items():
        bmeta = buildings_by_egid.get(egid, {})
        payload = {
            "egid": egid,
            "tier": "primary" if egid in primary else "supplemental",
            "selection": record.get("selection", []),
            "meta": bmeta,
            "weeks": record.get("weeks", {}),
        }
        out_file = insp_dir / f"{egid}.json"
        stale_files.discard(out_file)
        _write_json(out_file, payload, public=public)
        inspector_index.append(
            {
                "egid": egid,
                "tier": payload["tier"],
                "selection": payload["selection"],
                "heatingSystem": record.get("heatingSystem", bmeta.get("heatingSystem")),
                "raw_heating_system": record.get("raw_heating_system", bmeta.get("raw_heating_system")),
                "dwelling_class": record.get("dwelling_class", bmeta.get("dwelling_class")),
                "is_new_build": record.get("is_new_build", bmeta.get("is_new_build")),
                "pvAdopted": record.get("pvAdopted", bmeta.get("pvAdopted")),
                "grid_x": record.get("grid_x", bmeta.get("grid_x")),
                "grid_y": record.get("grid_y", bmeta.get("grid_y")),
                "era": bmeta.get("era"),
                "mass_class": bmeta.get("mass_class"),
                "emitter_kind": bmeta.get("emitter_kind"),
                "dwellings": bmeta.get("dwellings"),
            }
        )

    for path in stale_files:
        path.unlink()

    return {
        **{field: bundle[field] for field in (
            "meta", "annual_baseline", "sensitivities", "equity",
            "spatial_grids", "buildings_table",
        )},
        "weeks": {
            season: {**week, "baseline_wet_kwh_week": _baseline_wet_kwh_week(week)}
            for season, week in bundle["weeks"].items()
        },
        "location_equity": bundle.get("location_equity", []),
        "inspector_index": inspector_index,
    }


def build_dashboard(
    data_path: Path,
    output_dir: Path,
    boundary_geojson: Path = DEFAULT_BOUNDARY,
    communes_csv: Path = DEFAULT_COMMUNES,
    thermal_map_json: Path = DEFAULT_THERMAL_MAP,
    scenario2_json: Path | None = None,
) -> dict[str, int]:
    """Split dashboard_data.json for fast lazy loading and copy static UI assets."""
    if not data_path.exists():
        raise FileNotFoundError(f"dashboard data not found: {data_path}")
    bundle = json.loads(data_path.read_text(encoding="utf-8"))
    map_boundaries = load_map_boundaries(boundary_geojson, communes_csv)
    method_reference = load_method_reference(bundle, thermal_map_json)
    validation_summary = load_validation_summary(data_path.parent)
    baseline_2024 = load_baseline_2024(data_path.parent)

    scenario2_source = scenario2_json or data_path.parent / "scenario_2pct_wfh" / "dashboard_data.json"
    scenario2 = None
    if scenario2_json is not None or scenario2_source.is_file():
        scenario2 = json.loads(scenario2_source.read_text(encoding="utf-8"))

    data_dir = output_dir / "data"
    core = _scenario_detail(bundle, data_dir / "inspectors")
    core.update(
        map_boundaries=map_boundaries,
        method_reference=method_reference,
        validation_summary=validation_summary,
        baseline_2024=baseline_2024,
    )
    scenario2_path = data_dir / "scenario_2pct_wfh.json"
    scenario2_inspector_dir = data_dir / "inspectors_2pct_wfh"
    scenario2_detail = None
    if scenario2 is not None:
        scenario2_detail = _scenario_detail(scenario2, scenario2_inspector_dir)
        _write_json(scenario2_path, scenario2_detail)
        core["overview_compare"] = {
            **_overview_summary(scenario2),
            "scenario2_url": scenario2_path.relative_to(output_dir).as_posix(),
            "scenario2_inspectors_dir": scenario2_inspector_dir.relative_to(output_dir).as_posix(),
        }
    else:
        scenario2_path.unlink(missing_ok=True)
        if scenario2_inspector_dir.is_dir():
            shutil.rmtree(scenario2_inspector_dir)
    core_path = data_dir / "core.json"
    _write_json(core_path, core)

    for asset_name in ("index.html", "styles.css", "app.js"):
        src = ASSETS_DIR / asset_name
        if not src.exists():
            raise FileNotFoundError(f"missing dashboard asset: {src}")
        shutil.copy2(src, output_dir / asset_name)

    source_diagrams = data_path.parent / "diagrams"
    dashboard_diagrams = output_dir / "diagrams"
    source_diagrams.mkdir(parents=True, exist_ok=True)
    dashboard_diagrams.mkdir(exist_ok=True)
    for name, filename in DIAGRAM_FILES.items():
        source = source_diagrams / filename
        source.write_bytes(_drawio_xml(name, method_reference["flowcharts"][name]))
        destination = dashboard_diagrams / filename
        if source.resolve() != destination.resolve():
            shutil.copy2(source, destination)

    return {
        "core_bytes": core_path.stat().st_size,
        "validation_bytes": len(json.dumps(validation_summary, ensure_ascii=False, separators=(",", ":")).encode())
        if validation_summary is not None else 0,
        "inspector_count": len(core["inspector_index"]),
        "scenario2_bytes": scenario2_path.stat().st_size if scenario2_detail is not None else 0,
        "scenario2_inspector_count": len(scenario2_detail["inspector_index"]) if scenario2_detail is not None else 0,
        "grid_count": len(core["spatial_grids"]),
        "building_count": len(core["buildings_table"]),
    }


# Union of the fields used by the overview and the twelve-layer spatial map.
SPATIAL_OUTCOMES = (
    "winter_peak_shed_kw", "summer_peak_shed_kw", "winter_hp_shed_5h_kw",
    "wet_evening_shed_kw", "wet_shifted_kwh_week", "winter_cold_kh_per_dw",
    "winter_cold_staggered_kh_per_dw", "summer_overheat_28_kh_per_dw",
    "summer_overheat_28_staggered_kh_per_dw", "pv_50_annual_mwh",
)
STAGGERED = "direct_2h_staggered"
OVERVIEW_ARMS = ("baseline", "voluntary_dual", STAGGERED)


def _pick(row, *fields):
    return {k: row[k] for k in fields if k in row}


def _overview_energy(row, *, annual=False):
    values = _pick(row, "non_hvac_mwh_e", "hp_heating_mwh_e", "hp_cooling_mwh_e",
                   "total_electric_mwh_e", "dh_mwh_th", "other_mwh_th")
    values["pv_50"] = _pick(row["pv_50"], "generation_mwh")
    if annual:
        values["pv_50"].update(_pick(row["pv_50"], "private_self_consumption", "regional_self_consumption",
                                     "regional_absorption_mwh", "regional_self_sufficiency"))
    return values


def _portal_arm(arm, data):
    kpis = data["kpis"]
    result = {"kpis": {
        "pv_50": _pick(kpis["pv_50"], "private_self_consumption", "regional_self_consumption", "delta_E_reg_mwh"),
        "comfort": {"all": _pick(kpis["comfort"]["all"], "occupied_cold_dwelling_K_h_per_dwelling_day",
                                 "occupied_hot_28_dwelling_K_h_per_dwelling_day")},
        "willingness_violations": _pick(kpis["willingness_violations"], "share_any_violation"),
        "appliances": _pick(kpis["appliances"], "wet_kwh_shifted", "chore_delay_total_task_h", "chore_delay_median_h"),
    }}
    if arm in ("baseline", STAGGERED):
        fields = ("wet_mw", "hp_elec_mw", "cool_elec_mw", "mean_t_air_hp",
                  "t_out_C" if arm == "baseline" else "mean_t_air_dh")
        # Only presentation profiles are rounded. Preserve the underlying 15-minute series in detail.
        result["diurnal_96"] = {
            k: [round(x, 4) if x is not None else None for x in _fold_diurnal(data["timeseries_15min"][k])]
            for k in fields
        }
    return result


def _portal_summary(bundle):
    meta = bundle["meta"]
    header = _pick(meta, "scenario", "occupancy_scenario", "target_cluster0_share", "achieved_cluster0_share",
                   "realized_weekday_daytime_presence_09_17", "sample_buildings", "sample_dwellings",
                   "population_buildings", "population_dwellings", "weighted_buildings", "weighted_dwellings")
    header["provenance"] = _pick(meta["provenance"], "weather_label", "sampling_design", "sample_csv")
    annual = bundle["annual_baseline"]
    weeks = {
        season: dict(baseline_wet_kwh_week=_baseline_wet_kwh_week(week), dr_potential=week["dr_potential"],
                     arms={arm: _portal_arm(arm, week["arms"][arm]) for arm in OVERVIEW_ARMS})
        for season, week in bundle["weeks"].items()
    }
    locations = []
    for row in bundle.get("location_equity", []):
        item = _pick(row, "location_tier", "class", "pop_buildings", "pop_dwellings", "pop_hp_buildings",
                     "pop_pv_buildings", "n_sampled_buildings", "n_sampled_dwellings", "weighted_dwellings")
        item["weeks"] = {
            season: {STAGGERED: _pick(arms[STAGGERED], "occupied_cold_dwelling_K_h",
                                      "occupied_hot_28_dwelling_K_h", "willingness_violation_dwellings")}
            for season, arms in row["weeks"].items()
        }
        locations.append(item)
    return dict(meta=header, weeks=weeks, location_equity=locations, annual_baseline={
        "total": _overview_energy(annual["total"], annual=True),
        "monthly": {month: _overview_energy(row) for month, row in annual["monthly"].items()},
    })


def _portal_frame(population, sample_path):
    """Build exact counts and identify empty analysis strata independently of simulated outcomes."""
    from .regional_480 import csv_rows, stratum
    from .regional_portal_metrics import stock_counts

    sample = csv_rows(sample_path)
    ids = {row["egid"] for row in sample}
    supported = {stratum(row) for row in population if row["egid"] in ids}
    groups = defaultdict(list)
    for row in population:
        groups[row["grid_x"], row["grid_y"]].append(row)
    growth, stock = {}, {}
    for key, rows in groups.items():
        counts = stock_counts(rows)
        growth[key] = dict(_pick(counts, "n_buildings", "n_dwellings", "new_n"),
                           sampled_egids=sorted(r["egid"] for r in rows if r["egid"] in ids))
        stock[key] = dict(_pick(counts, "hp_n", "pv_n", "dh_n", "renovated_n", "lr_n", "hr_n"),
                          fallback_n=sum(stratum(r) not in supported for r in rows))
    if len(ids) != len(sample) or sum(len(r["sampled_egids"]) for r in growth.values()) != len(sample):
        raise ValueError(f"duplicate or unknown sample EGID in {sample_path}")
    return stock_counts(population), growth, stock


def _portal_outcomes(key, grids, growth, geo):
    results = {}
    for grid in grids:
        coord = grid["grid_x"], grid["grid_y"]
        if coord in results or coord not in growth:
            raise ValueError(f"{key}: duplicate or unexpected grid {coord}")
        if grid.get("n_without_stratum_estimate", 0) or any(grid.get(k) is None for k in SPATIAL_OUTCOMES):
            raise ValueError(f"{key}: unresolved spatial estimates at {coord}")
        expected = growth[coord]
        if any(expected[k] != grid[k] for k in ("n_buildings", "n_dwellings", "sampled_egids")):
            raise ValueError(f"{key}: grid stock or sampled EGIDs disagree at {coord}")
        geometry = _pick(grid, "grid_x", "grid_y", "lat", "lon")
        if geo.setdefault(coord, geometry) != geometry:
            raise ValueError(f"{key}: inconsistent geometry at {coord}")
        results[coord] = _pick(grid, *SPATIAL_OUTCOMES)
    if growth.keys() != results.keys():
        raise ValueError(f"{key}: incomplete spatial coverage")
    return results


def _spatial_columns(geo, growth, stock, outcomes):
    coords = sorted(geo)

    def columns(rows):
        return {field: [rows[c][field] if c in rows else None for c in coords]
                for field in next(iter(rows.values()))}

    return dict(schema_version=2, geo=columns(geo),
                growth={k: columns(v) for k, v in growth.items()},
                stock={k: columns(v) for k, v in stock.items()},
                outcomes={k: columns(v) for k, v in outcomes.items()})


def _portal_methods(bundle, output_dir, thermal_map_json, *, public=False):
    reference = load_method_reference(bundle, thermal_map_json)
    diagrams = output_dir / "diagrams"
    diagrams.mkdir(exist_ok=True)
    if public:
        from .public_portal import project_methods

        reference = project_methods(reference)
        graph = reference["flowcharts"]["dr"]
        (diagrams / DIAGRAM_FILES["dr"]).write_bytes(_drawio_xml("dr", graph, ("en",)))
        _write_json(output_dir / "data/methods.json", {"method_reference": reference}, public=True)
        return
    for name, filename in DIAGRAM_FILES.items():
        (diagrams / filename).write_bytes(_drawio_xml(name, reference["flowcharts"][name]))
    _write_json(output_dir / "data/methods.json", {
        "method_reference": reference, "meta": bundle["meta"],
        "sensitivities": {"alpha_winter": bundle["sensitivities"]["alpha_winter"]},
    })


def build_portal(study_dir: Path, output_dir: Path, *, public=False, scenario_ids=None,
                 boundary_geojson: Path = DEFAULT_BOUNDARY, communes_csv: Path = DEFAULT_COMMUNES,
                 thermal_map_json: Path = DEFAULT_THERMAL_MAP, herus_root: Path = Path("HERUS_ABM_data")) -> dict:
    """Package schema v2, retaining only compact summaries and keyed arrays between bundles."""
    from . import public_portal

    study_dir, output_dir = Path(study_dir), Path(output_dir)
    destination = (public_portal.destination(output_dir, study_dir, Path(herus_root))
                   if public else nullcontext(output_dir))
    with destination as target:
        return _package_portal(study_dir, target, scenario_ids, boundary_geojson, communes_csv,
                               thermal_map_json, herus_root, public=public)


def _package_portal(study_dir, output_dir, scenario_ids, boundary_geojson, communes_csv,
                    thermal_map_json, herus_root, *, public):
    from . import public_portal
    from .herus_sampler import load_herus_population
    from .regional_portal_metrics import METRIC_DEFINITIONS, PRIMARY_ENERGY_PROFILE, WATER, quadrant_kpis
    from .regional_scenarios import BUNDLE, LEGACY_PAIR, S1, S2, SCENARIO_ORDER, SCENARIO_SPECS

    ids = list(SCENARIO_ORDER if scenario_ids is None else scenario_ids)
    if not ids or len(set(ids)) != len(ids) or set(ids).difference(SCENARIO_ORDER):
        raise ValueError("expected distinct registered scenario IDs")
    if (output_dir.resolve() == study_dir.resolve()
            or output_dir.resolve().is_relative_to((study_dir / SCENARIO_SPECS[S2].directory).resolve())):
        raise ValueError("refusing frozen portal destination")
    sources = {key: study_dir / SCENARIO_SPECS[key].directory / BUNDLE for key in dict.fromkeys([*ids, S1])}
    for path in sources.values():
        if not path.is_file():
            raise FileNotFoundError(f"missing scenario bundle: {path}")
    data = output_dir / "data"
    (data / "scenarios").mkdir(parents=True, exist_ok=True)
    core = dict(schema_version=2, default_id=S1 if S1 in ids else ids[0], legacy_pair=list(LEGACY_PAIR),
                scenario_order=ids, scenarios={}, baseline_2024=load_baseline_2024(study_dir),
                map_boundaries=load_map_boundaries(boundary_geojson, communes_csv),
                primary_energy_profile=PRIMARY_ENERGY_PROFILE, water=WATER, metric_definitions=METRIC_DEFINITIONS,
                spatial_url="data/spatial_overview.json", methods_url="data/methods.json",
                validation_url="data/validation.json")
    geo, growth, stocks, totals, outcomes = {}, {}, {}, {}, {}
    inspector_count = 0
    for key, path in sources.items():
        spec = SCENARIO_SPECS[key]
        if key in ids and spec.stock_key not in stocks:
            population = load_herus_population(herus_root, growth=spec.growth, scenario=spec.technology.upper())
            counts, frame, cells = _portal_frame(population, spec.sample_path(study_dir))
            del population
            if growth.setdefault(spec.growth, frame) != frame:
                raise ValueError(f"inconsistent stock geometry or sample within {spec.growth}")
            totals[spec.stock_key], stocks[spec.stock_key] = counts, cells
        bundle = json.loads(path.read_bytes())
        if key == S1:
            _portal_methods(bundle, output_dir, thermal_map_json, public=public)
        if key in ids:
            outcomes[key] = _portal_outcomes(key, bundle["spatial_grids"], growth[spec.growth], geo)
            stock = totals[spec.stock_key]
            entry = dict(spec.labels(), stock=stock, kpis=quadrant_kpis(bundle, spec.sample_path(study_dir), stock),
                         summary=_portal_summary(bundle), detail_url=f"data/scenarios/{key}.json",
                         inspectors_dir=f"data/inspectors_{key}")
            core["scenarios"][key] = entry
            detail = _scenario_detail(bundle, output_dir / entry["inspectors_dir"], public=public)
            # The spatial tab needs membership without downloading multi-MB detail files.
            entry["inspector_egids"] = [item["egid"] for item in detail["inspector_index"]]
            del detail["spatial_grids"]
            inspector_count += len(detail["inspector_index"])
            if public:
                # Only the inspector's timestep is needed from the run metadata.
                detail["meta"] = _pick(detail["meta"], "time_step_minutes")
                del detail["sensitivities"]
            _write_json(output_dir / entry["detail_url"], detail, public=public)
            del detail
        del bundle
    _write_json(data / "spatial_overview.json", _spatial_columns(geo, growth, stocks, outcomes))
    validation = load_validation_summary(study_dir)
    if public:
        public_portal.project_core(core)
        validation = public_portal.project_validation(validation)
        public_portal.write_assets(ASSETS_DIR, output_dir)
    else:
        for name in ("index.html", "styles.css", "app.js"):
            shutil.copy2(ASSETS_DIR / name, output_dir / name)
    _write_json(data / "validation.json", validation, public=public)
    _write_json(data / "core.json", core, public=public)
    return dict(core_bytes=(data / "core.json").stat().st_size,
                spatial_bytes=(data / "spatial_overview.json").stat().st_size,
                grid_count=len(geo), inspector_count=inspector_count, scenario_count=len(ids))


def serve_dashboard(directory: Path, host: str, port: int) -> None:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(directory))
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer((host, port), handler) as httpd:
        print(f"Serving Lausanne 2050 dashboard at http://{host}:{port}/ (dir={directory})", flush=True)
        httpd.serve_forever()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--portal", action="store_true", help="package the schema-v2 eight-scenario portal")
    parser.add_argument("--public", action="store_true", help="export the English-only public portal (requires --portal)")
    parser.add_argument("--study-dir", type=Path, default=DEFAULT_INPUT.parent)
    parser.add_argument("--input-json", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--scenario2-json", type=Path, help="second scenario bundle (defaults to scenario_2pct_wfh/dashboard_data.json beside the primary input)")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--boundary-geojson", type=Path, default=DEFAULT_BOUNDARY)
    parser.add_argument("--communes-csv", type=Path, default=DEFAULT_COMMUNES)
    parser.add_argument("--thermal-map-json", type=Path, default=DEFAULT_THERMAL_MAP)
    parser.add_argument("--serve", action="store_true", help="start a local HTTP server after building")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8890)
    args = parser.parse_args(argv)

    if args.public and not args.portal:
        parser.error("--public requires --portal")
    if args.portal:
        output = args.output_dir or args.study_dir / ("portal_public" if args.public else "portal")
        stats = build_portal(args.study_dir, output, public=args.public, boundary_geojson=args.boundary_geojson,
                             communes_csv=args.communes_csv, thermal_map_json=args.thermal_map_json)
        print(f"Built portal in {output}: {stats}", flush=True)
        if args.serve:
            serve_dashboard(output, args.host, args.port)
        return

    args.output_dir = args.output_dir or DEFAULT_OUTPUT
    stats = build_dashboard(args.input_json, args.output_dir, args.boundary_geojson, args.communes_csv,
                            args.thermal_map_json, args.scenario2_json)
    print(
        f"Built dashboard in {args.output_dir}: core.json={stats['core_bytes'] / 1e6:.2f} MB "
        f"(validation summary {stats['validation_bytes'] / 1000:.1f} kB), "
        f"{stats['building_count']} buildings, {stats['grid_count']} spatial grids, "
        f"{stats['inspector_count']} deep inspectors."
        + (f" Scenario 2 detail: {stats['scenario2_bytes']:,} bytes, "
           f"{stats['scenario2_inspector_count']} deep inspectors." if stats["scenario2_bytes"] else ""),
        flush=True,
    )
    if args.serve:
        serve_dashboard(args.output_dir, args.host, args.port)


if __name__ == "__main__":
    main()
