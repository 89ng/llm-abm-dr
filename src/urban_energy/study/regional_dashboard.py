"""Build and optionally serve the Lausanne 2050 interactive dashboard."""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter
import csv
import functools
from html import escape
import http.server
import json
import shutil
import socketserver
from pathlib import Path
from statistics import mean, quantiles
from xml.etree import ElementTree as ET

ASSETS_DIR = Path(__file__).resolve().parent / "dashboard_assets"
DEFAULT_INPUT = Path("outputs/lausanne_480_study_2026-11-29/dashboard_data.json")
DEFAULT_OUTPUT = Path("outputs/lausanne_480_study_2026-11-29/dashboard")
DEFAULT_BOUNDARY = Path("outputs/thermal_parameter_map_2026-10-22/boundary.geojson")
DEFAULT_COMMUNES = Path("PopSynth-main/PopSynth-main/validation/results/A_D_counts_by_municipality.csv")
STUDY_BBOX = (6.49, 46.48, 6.81, 46.64)
# The source has no canton field. These are the Fribourg communes in the study bbox.
FRIBOURG_CONTEXT = {"Auboranges", "Ecublens (FR)", "Montet (Glâne)", "Rue"}
REPO_ROOT = Path(__file__).resolve().parents[3]
GEAK_CSV = Path("data/reference/thermal/Pongelli_2023_construction_priors.csv")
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


def load_method_reference(bundle: dict) -> dict:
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
        "thermal": layout("建筑热参数采样与双节点模型", [
            ("stock", 0, 0, "HERUS 建筑底表", "area_era_m2 · 年代 · 户数", "缺失面积按住宅类型估算"),
            ("loss", 1, 0, "QBuildings 比热损 H/A", "按建造年代赋值"),
            ("mass", 1, 1, "GEAK / CECB 2009 热容 C/A", "按住宅类型与建造年代抽样"),
            ("rc", 2, 0, "ISO 13790 · 2R2C", "空气与蓄热体双节点", "拆分热容、围护损失与得热"),
            ("loads", 3, 0, "运行与得热", "供暖 · 热泵可逆制冷", "立面太阳得热 · 外遮阳"),
        ], [
            ("stock", "loss", "right", "left"), ("stock", "mass", "bottom", "left"),
            ("loss", "rc", "right", "left"), ("mass", "rc", "right", "bottom"),
            ("rc", "loads", "right", "left"),
        ]),
        "dr": layout("Lausanne 2050 · Coupled DR workflow", [
            ("weather", 1, 0, "气象与屋顶光伏", "EPW · pvlib · PV50"),
            ("survey", 2, 0, "985 户问卷", "采样意愿、容忍度与家电托管"),
            ("replay", 3, 0, "非暖通回放池", "在室 · 私表电力 · 湿家电周期"),
            ("stock", 0, 1, "HERUS PopSynth + REAL", "洛桑 2050 住宅存量"),
            ("sample", 1, 1, "480 栋分层抽样", "纳入概率 πₕ · HT 权重 wₕ"),
            ("engine", 2, 1, "热物理与家电耦合", "ISO 2R2C · WCC · Carnot 热泵", "湿家电调度 · 移峰显热反馈"),
            ("arms", 3, 1, "五类 DR 机制", "基准 · 自愿 · 同步 · 错峰 · 5h", "逐 15 分钟重放"),
            ("report", 3, 2, "Horvitz–Thompson 扩样", "全城 / 250 m 网格", "总览 · 空间 · 时序公平性 · 单栋"),
        ], [
            ("stock", "sample", "right", "left"), ("sample", "engine", "right", "left"),
            ("weather", "engine", "bottom", "top"), ("survey", "engine", "bottom", "top"),
            ("replay", "engine", "bottom", "top"), ("engine", "arms", "right", "left"),
            ("arms", "report", "bottom", "top"),
        ]),
        "nonhvac": layout("Lausanne 2050 · Non-HVAC simulator architecture", [
            ("features", 0, 0, "社会人口学特征", "13 项输入 + 下游聚类标签"),
            ("gmm", 1, 0, "GMM 家庭聚类", "聚类标签传给在室与家电模型"),
            ("home", 2, 0, "小时级马尔可夫在室", "本研究在回放时校正周末白日在室"),
            ("stock", 3, 0, "家电存量与使用频率", "共享洗衣房 / 固定时间分类器"),
            ("activity", 3, 1, "CTVMM 活动序列", "按在室状态裁剪"),
            ("power", 2, 1, "15 分钟功率合成", "照明 · 常载 · 分设备负荷"),
            ("boundary", 1, 1, "公私表分离", "私表湿家电周期目录"),
            ("coupling", 0, 1, "湿家电完整周期移峰", "0.5 × ΔP_wet 显热反馈至 2R2C"),
        ], [
            ("features", "gmm", "right", "left"), ("gmm", "home", "right", "left"),
            ("home", "stock", "right", "left"), ("stock", "activity", "bottom", "top"),
            ("activity", "power", "left", "right"), ("power", "boundary", "left", "right"),
            ("boundary", "coupling", "left", "right"),
        ]),
    }


PORTS = {"left": (0, 0.5), "right": (1, 0.5), "top": (0.5, 0), "bottom": (0.5, 1)}


def _drawio_xml(name, graph):
    mxfile = ET.Element("mxfile", host="app.diagrams.net")
    diagram = ET.SubElement(mxfile, "diagram", id=name, name=graph["title"])
    model = ET.SubElement(diagram, "mxGraphModel", grid="1", gridSize="10", page="1",
                          pageWidth=str(graph["width"]), pageHeight=str(graph["height"]))
    root = ET.SubElement(model, "root")
    ET.SubElement(root, "mxCell", id="0")
    ET.SubElement(root, "mxCell", id="1", parent="0")
    for node in graph["nodes"]:
        title = escape(node["title"])
        detail = "<br>".join(escape(line) for line in node["detail"])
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
    ET.indent(mxfile)
    return ET.tostring(mxfile, encoding="utf-8", xml_declaration=True)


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


def build_dashboard(
    data_path: Path,
    output_dir: Path,
    boundary_geojson: Path = DEFAULT_BOUNDARY,
    communes_csv: Path = DEFAULT_COMMUNES,
) -> dict[str, int]:
    """Split dashboard_data.json for fast lazy loading and copy static UI assets."""
    if not data_path.exists():
        raise FileNotFoundError(f"dashboard data not found: {data_path}")
    bundle = json.loads(data_path.read_text(encoding="utf-8"))
    map_boundaries = load_map_boundaries(boundary_geojson, communes_csv)
    method_reference = load_method_reference(bundle)

    output_dir.mkdir(parents=True, exist_ok=True)
    data_dir = output_dir / "data"
    insp_dir = data_dir / "inspectors"
    if insp_dir.exists():
        shutil.rmtree(insp_dir)
    insp_dir.mkdir(parents=True, exist_ok=True)

    primary = bundle.get("inspector_buildings", {})
    supplemental = bundle.get("inspector_buildings_supplemental", {})
    all_inspectors = {**primary, **supplemental}
    buildings_by_egid = {row["egid"]: row for row in bundle.get("buildings_table", [])}

    inspector_index = []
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
        out_file.write_text(
            json.dumps(payload, allow_nan=False, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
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

    core = {
        "meta": bundle["meta"],
        "annual_baseline": bundle["annual_baseline"],
        "weeks": bundle["weeks"],
        "sensitivities": bundle["sensitivities"],
        "equity": bundle["equity"],
        "spatial_grids": bundle["spatial_grids"],
        "map_boundaries": map_boundaries,
        "buildings_table": bundle["buildings_table"],
        "inspector_index": inspector_index,
        "method_reference": method_reference,
    }
    core_path = data_dir / "core.json"
    core_text = json.dumps(core, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
    core_path.write_text(core_text, encoding="utf-8")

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
        "inspector_count": len(inspector_index),
        "grid_count": len(core["spatial_grids"]),
        "building_count": len(core["buildings_table"]),
    }


def serve_dashboard(directory: Path, host: str, port: int) -> None:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(directory))
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer((host, port), handler) as httpd:
        print(f"Serving Lausanne 2050 dashboard at http://{host}:{port}/ (dir={directory})", flush=True)
        httpd.serve_forever()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-json", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--boundary-geojson", type=Path, default=DEFAULT_BOUNDARY)
    parser.add_argument("--communes-csv", type=Path, default=DEFAULT_COMMUNES)
    parser.add_argument("--serve", action="store_true", help="start a local HTTP server after building")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8890)
    args = parser.parse_args(argv)

    stats = build_dashboard(args.input_json, args.output_dir, args.boundary_geojson, args.communes_csv)
    print(
        f"Built dashboard in {args.output_dir}: core.json={stats['core_bytes'] / 1e6:.2f} MB, "
        f"{stats['building_count']} buildings, {stats['grid_count']} spatial grids, "
        f"{stats['inspector_count']} deep inspectors.",
        flush=True,
    )
    if args.serve:
        serve_dashboard(args.output_dir, args.host, args.port)


if __name__ == "__main__":
    main()
