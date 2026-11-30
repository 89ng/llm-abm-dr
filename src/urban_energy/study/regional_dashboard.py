"""Build and optionally serve the four-layer Lausanne 2050 interactive dashboard."""
from __future__ import annotations

import argparse
import csv
import functools
import http.server
import json
import shutil
import socketserver
from pathlib import Path

ASSETS_DIR = Path(__file__).resolve().parent / "dashboard_assets"
DEFAULT_INPUT = Path("outputs/lausanne_480_study_2026-11-29/dashboard_data.json")
DEFAULT_OUTPUT = Path("outputs/lausanne_480_study_2026-11-29/dashboard")
DEFAULT_BOUNDARY = Path("outputs/thermal_parameter_map_2026-10-22/boundary.geojson")
DEFAULT_COMMUNES = Path("PopSynth-main/PopSynth-main/validation/results/A_D_counts_by_municipality.csv")
STUDY_BBOX = (6.49, 46.48, 6.81, 46.64)
# The source has no canton field. These are the Fribourg communes in the study bbox.
FRIBOURG_CONTEXT = {"Auboranges", "Ecublens (FR)", "Montet (Glâne)", "Rue"}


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
    }
    core_path = data_dir / "core.json"
    core_text = json.dumps(core, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
    core_path.write_text(core_text, encoding="utf-8")

    for asset_name in ("index.html", "styles.css", "app.js"):
        src = ASSETS_DIR / asset_name
        if not src.exists():
            raise FileNotFoundError(f"missing dashboard asset: {src}")
        shutil.copy2(src, output_dir / asset_name)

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
