import os
import json
import math
import random
import re
import warnings
from typing import Optional, Tuple, Dict, Any, List

import pandas as pd
import numpy as np
import geopandas as gpd
from shapely.geometry import Point, Polygon, box, mapping, shape
from shapely.ops import unary_union
from pyproj import Transformer, CRS

# Third-party geospatial/osm tools
try:
    import osmnx as ox
except Exception:
    ox = None

try:
    from pyrosm import OSM
except Exception:
    OSM = None

try:
    import pgeocode
except Exception:
    pgeocode = None

try:
    import folium
    from folium.plugins import MarkerCluster
except Exception:
    folium = None
    MarkerCluster = None

# ----------------------------
# Paths (relative to project root)
# ----------------------------
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
SURVEY_CSV = os.path.join(PROJECT_ROOT, "data_survey_for_llm.csv")
OSM_PBF = os.path.join(PROJECT_ROOT, "Lausanne_OSM", "lausanne.pb")
QBUILDINGS_CSV = os.path.join(PROJECT_ROOT, "Buildings Public Data", "Qbuildings", "Qbuildings_lausanne_region.csv")
QBUILDINGS_SURVEY_CSV = os.path.join(PROJECT_ROOT, "Buildings Public Data", "Qbuildings", "Qbuildings_survey_plz_region.csv")
OUTPUT_DIR = os.path.join(PROJECT_ROOT, "outputs")
PLOTS_DIR = os.path.join(OUTPUT_DIR, "plots")
LAUSANNE_GIS_DIR = os.path.join(PROJECT_ROOT, "Lausanne GIS", "Lausanne GIS")
LAKES_SHP = os.path.join(LAUSANNE_GIS_DIR, "TLM_Lakes_LV95.shp")
CH_MAPS_GEO_DIR = os.path.join(PROJECT_ROOT, "ch-maps-master", "geo")
CH_PLZ_GEOJSON = os.path.join(CH_MAPS_GEO_DIR, "ch-plz.geojson")
CH_LAKES_GEOJSON = os.path.join(CH_MAPS_GEO_DIR, "ch-lakes.geojson")

# ----------------------------
# Config
# ----------------------------
RANDOM_SEED = 42
np.random.seed(RANDOM_SEED)
random.seed(RANDOM_SEED)

# Sampling/metrics
POSTAL_APPROX_RADIUS_M = 1500.0  # ~1.5 km radius circle surrogate for PLZ area
AMENITY_RADIUS_M = 1000.0         # proximity radius for counts
MAX_BUILDING_REUSE = 4           # max agents per building when pools are smaller than agents
QB_MATCH_PREFILTER_LIMIT = 5000
QB_MATCH_CANDIDATE_LIMIT = 800
QB_MATCH_USED_PENALTY = 0.35

# CRS
CRS_WGS84 = "EPSG:4326"
CRS_CH_LV95 = "EPSG:2056"

# ----------------------------
# Utilities
# ----------------------------

def ensure_dirs():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    os.makedirs(PLOTS_DIR, exist_ok=True)


def parse_home_coord(s: Optional[str]) -> Optional[Tuple[float, float]]:
    if not isinstance(s, str):
        return None
    s = s.strip().strip('"').strip("'")
    if "," not in s:
        return None
    try:
        lat_str, lon_str = [t.strip() for t in s.split(",", 1)]
        lat = float(lat_str)
        lon = float(lon_str)
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return None
        return lat, lon
    except Exception:
        return None


def get_city_boundary() -> gpd.GeoDataFrame:
    """Obtain Lausanne boundary polygon in WGS84.
    Tries osmnx; falls back to a fixed bbox if offline.
    """
    geom = None
    if ox is not None:
        try:
            g = ox.geocode_to_gdf("Lausanne, Vaud, Switzerland")
            if not g.empty:
                geom = g.to_crs(CRS_WGS84).geometry.iloc[0]
        except Exception:
            geom = None
    if geom is None:
        # Fallback rough bbox around Lausanne
        # Center approx: (46.5197, 6.6323); ~8km x ~8km box
        minx, miny, maxx, maxy = 6.55, 46.48, 6.72, 46.56
        geom = box(minx, miny, maxx, maxy)
    return gpd.GeoDataFrame(index=[0], geometry=[geom], crs=CRS_WGS84)


def get_osm_aoi_polygons(boundary_gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Extract AOI-like polygons from OSM using pyrosm if available; otherwise minimal fallback via osmnx.
    AOIs assembled from landuse + leisure polygons.
    Returns GeoDataFrame in WGS84.
    """
    boundary_poly = boundary_gdf.geometry.iloc[0]
    aoi_gdf = None

    if OSM is not None and os.path.isfile(OSM_PBF):
        try:
            osm = OSM(OSM_PBF)
            # Custom filter: keep all landuse and leisure polygons
            custom_filter = {
                "landuse": True,
                "leisure": True,
            }
            aoi = osm.get_data_by_custom_criteria(
                custom_filter=custom_filter,
                filter_type="keep",
                keep_nodes=False,
                keep_ways=True,
                keep_relations=True,
                boundary=boundary_poly
            )
            if aoi is not None and not aoi.empty:
                aoi_gdf = aoi
        except Exception:
            aoi_gdf = None

    if aoi_gdf is None and ox is not None:
        try:
            tags = {"landuse": True, "leisure": True}
            aoi_gdf = ox.features_from_polygon(boundary_poly, tags)
        except Exception:
            aoi_gdf = None

    if aoi_gdf is None:
        # Fallback: use boundary itself as AOI to not block processing
        aoi_gdf = boundary_gdf.copy()
        aoi_gdf["aoi_source"] = "boundary_fallback"
        aoi_gdf["aoi_id"] = list(range(1, len(aoi_gdf) + 1))
        return aoi_gdf.to_crs(CRS_WGS84)

    # Keep only polygons/multipolygons
    aoi_gdf = aoi_gdf.set_crs(CRS_WGS84, allow_override=True)
    aoi_gdf = aoi_gdf[aoi_gdf.geometry.notnull()].copy()
    aoi_gdf = aoi_gdf[aoi_gdf.geometry.geom_type.isin(["Polygon", "MultiPolygon"])].copy()
    aoi_gdf = gpd.overlay(aoi_gdf, boundary_gdf, how="intersection")
    aoi_gdf = aoi_gdf.reset_index(drop=True)
    aoi_gdf["aoi_id"] = aoi_gdf.index.astype(int) + 1
    aoi_gdf["aoi_source"] = "osm_landuse_leisure"
    return aoi_gdf


def get_osm_pois(boundary_gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Extract POIs using pyrosm.
    Returns point GeoDataFrame in WGS84 with key tag columns.
    """
    boundary_poly = boundary_gdf.geometry.iloc[0]
    if OSM is None or not os.path.isfile(OSM_PBF):
        return gpd.GeoDataFrame(geometry=[], crs=CRS_WGS84)

    pois = None
    try:
        osm = OSM(OSM_PBF)
        custom_filter = {
            "amenity": True,
            "shop": True,
            "leisure": True,
            "public_transport": True,
            "railway": True,
            "highway": ["bus_stop"]
        }
        pois = osm.get_pois(custom_filter=custom_filter, boundary=boundary_poly)
    except Exception:
        pois = None

    if pois is None or pois.empty:
        return gpd.GeoDataFrame(geometry=[], crs=CRS_WGS84)

    # Ensure WGS84 and keep points; for polygons, use centroid as POI point
    pois = pois.set_crs(CRS_WGS84, allow_override=True)
    pois = pois[pois.geometry.notnull()].copy()
    pts = pois[pois.geometry.geom_type == "Point"].copy()
    polys = pois[pois.geometry.geom_type.isin(["Polygon", "MultiPolygon"])].copy()
    if not polys.empty:
        polys["geometry"] = polys.geometry.centroid
        pts = pd.concat([pts, polys], ignore_index=True)

    keep_cols = [c for c in [
        "name", "amenity", "shop", "leisure", "public_transport", "railway", "highway"
    ] if c in pts.columns]

    pts = pts[keep_cols + ["geometry"]].copy()
    return pts


def get_osm_buildings(boundary_gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Extract OSM building footprints (polygons) within boundary, in WGS84.
    Prefer pyrosm on local PBF; fallback to osmnx Overpass if needed.
    """
    boundary_poly = boundary_gdf.geometry.iloc[0]
    bld = None
    if OSM is not None and os.path.isfile(OSM_PBF):
        try:
            osm = OSM(OSM_PBF)
            bld = osm.get_buildings(boundary=boundary_poly)
        except Exception:
            bld = None
    if (bld is None or bld.empty) and ox is not None:
        try:
            bld = ox.features_from_polygon(boundary_poly, {"building": True})
        except Exception:
            bld = None
    if bld is None or bld.empty:
        return gpd.GeoDataFrame(geometry=[], crs=CRS_WGS84)
    bld = bld.set_crs(CRS_WGS84, allow_override=True)
    bld = bld[bld.geometry.notnull()].copy()
    bld = bld[bld.geometry.geom_type.isin(["Polygon", "MultiPolygon"])].copy()
    try:
        bld = gpd.overlay(bld, boundary_gdf, how="intersection")
    except Exception:
        pass
    bld = bld.reset_index(drop=True)
    return bld


def get_lakes_gdf_ll(city_boundary_ll: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Load lakes shapefile in LV95 and return clipped to city in WGS84. Returns empty GDF if not found."""
    if not os.path.isfile(LAKES_SHP):
        return gpd.GeoDataFrame(geometry=[], crs=CRS_WGS84)
    try:
        lakes = gpd.read_file(LAKES_SHP)
        if lakes.crs is None or str(lakes.crs).lower() == "none":
            lakes.set_crs(CRS_CH_LV95, inplace=True, allow_override=True)
        lakes = lakes.to_crs(CRS_WGS84)
        lakes = lakes[lakes.geometry.notnull()].copy()
        lakes = lakes[lakes.geometry.geom_type.isin(["Polygon", "MultiPolygon"])].copy()
        # clip to city
        try:
            lakes = gpd.overlay(lakes, city_boundary_ll, how="intersection")
        except Exception:
            pass
        lakes = lakes.reset_index(drop=True)
        return lakes
    except Exception:
        return gpd.GeoDataFrame(geometry=[], crs=CRS_WGS84)


def get_ch_plz_gdf_ll() -> gpd.GeoDataFrame:
    if not os.path.isfile(CH_PLZ_GEOJSON):
        return gpd.GeoDataFrame(geometry=[], crs=CRS_WGS84)
    # Prefer explicit JSON parsing because PLZ is often stored in top-level feature.id (not in properties)
    try:
        with open(CH_PLZ_GEOJSON, "r", encoding="utf-8") as f:
            data = json.load(f)
        feats = []
        for ft in data.get("features", []):
            pc = ft.get("id", None)
            if pc is None:
                # fallback: try common property names if provided
                props = ft.get("properties", {}) or {}
                for k in ["plz", "PLZ", "postal_code", "POSTLEITZAHL"]:
                    if k in props:
                        pc = props.get(k)
                        break
            if pc is None:
                continue
            pc_str = str(pc).strip().replace(".0", "").zfill(4)
            geom = ft.get("geometry")
            if geom is None:
                continue
            feats.append({"type": "Feature", "properties": {"postal_code": pc_str}, "geometry": geom})
        if not feats:
            return gpd.GeoDataFrame(geometry=[], crs=CRS_WGS84)
        gdf = gpd.GeoDataFrame.from_features(feats, crs=CRS_WGS84)
        gdf = gdf[gdf.geometry.notnull()].copy()
        gdf = gdf[gdf.geometry.geom_type.isin(["Polygon", "MultiPolygon"])].copy()
        gdf = gdf[["postal_code", "geometry"]].reset_index(drop=True)
        return gdf
    except Exception:
        # last resort: let geopandas try
        try:
            gdf = gpd.read_file(CH_PLZ_GEOJSON)
            if gdf.crs is None or str(gdf.crs).lower() == "none":
                gdf = gdf.set_crs(CRS_WGS84, allow_override=True)
            gdf = gdf.to_crs(CRS_WGS84)
            gdf = gdf[gdf.geometry.notnull()].copy()
            code_col = None
            for c in ["id", "plz", "PLZ", "postal_code", "POSTLEITZAHL"]:
                if c in gdf.columns:
                    code_col = c
                    break
            if code_col is None:
                return gpd.GeoDataFrame(geometry=[], crs=CRS_WGS84)
            gdf["postal_code"] = gdf[code_col].astype(str).str.replace(".0", "", regex=False).str.zfill(4)
            gdf = gdf[["postal_code", "geometry"]].copy()
            return gdf.reset_index(drop=True)
        except Exception:
            return gpd.GeoDataFrame(geometry=[], crs=CRS_WGS84)


def get_ch_lakes_gdf_ll(boundary_ll: Optional[gpd.GeoDataFrame] = None) -> gpd.GeoDataFrame:
    if not os.path.isfile(CH_LAKES_GEOJSON):
        return gpd.GeoDataFrame(geometry=[], crs=CRS_WGS84)
    try:
        lakes = gpd.read_file(CH_LAKES_GEOJSON)
        if lakes.crs is None or str(lakes.crs).lower() == "none":
            lakes = lakes.set_crs(CRS_WGS84, allow_override=True)
        lakes = lakes.to_crs(CRS_WGS84)
        lakes = lakes[lakes.geometry.notnull()].copy()
        lakes = lakes[lakes.geometry.geom_type.isin(["Polygon", "MultiPolygon"])].copy()
        if boundary_ll is not None and not boundary_ll.empty:
            try:
                lakes = gpd.overlay(lakes, boundary_ll[["geometry"]], how="intersection")
            except Exception:
                pass
        return lakes.reset_index(drop=True)
    except Exception:
        return gpd.GeoDataFrame(geometry=[], crs=CRS_WGS84)


def classify_poi_category(row: pd.Series) -> str:
    # Simple category grouping
    amenity = (row.get("amenity") or "").lower()
    shop = (row.get("shop") or "").lower()
    leisure = (row.get("leisure") or "").lower()
    public_transport = (row.get("public_transport") or "").lower()
    railway = (row.get("railway") or "").lower()
    highway = (row.get("highway") or "").lower()

    if shop in {"supermarket", "convenience", "greengrocer", "butcher"}:
        return "grocery"
    if amenity in {"restaurant", "cafe", "bar", "fast_food"}:
        return "food_drink"
    if amenity in {"school", "kindergarten", "college", "university", "library"}:
        return "education"
    if amenity in {"hospital", "clinic", "doctors", "pharmacy"}:
        return "health"
    if leisure in {"park", "playground", "sports_centre", "pitch", "swimming_pool", "fitness_centre"}:
        return "leisure"
    if public_transport or highway == "bus_stop" or railway in {"tram_stop", "station", "halt"}:
        return "transit"
    if amenity:
        return f"amenity:{amenity}"
    if shop:
        return f"shop:{shop}"
    if leisure:
        return f"leisure:{leisure}"
    if public_transport or railway:
        return "transit"
    return "other"


def postal_polygon_for_code(postal_code: Any, nomi) -> Optional[gpd.GeoDataFrame]:
    """Approximate postal area polygon using pgeocode centroid buffered in meters, clipped to Lausanne boundary.
    Returns GeoDataFrame in WGS84.
    """
    try:
        r = nomi.query_postal_code(str(postal_code))
    except Exception:
        return None
    if r is None or (isinstance(r, pd.Series) and pd.isna(r.get("latitude"))):
        return None
    lat = float(r["latitude"]) if not pd.isna(r.get("latitude")) else None
    lon = float(r["longitude"]) if not pd.isna(r.get("longitude")) else None
    if lat is None or lon is None:
        return None

    # Build buffer circle in LV95 then back to WGS84
    transformer_fwd = Transformer.from_crs(CRS_WGS84, CRS_CH_LV95, always_xy=True)
    transformer_inv = Transformer.from_crs(CRS_CH_LV95, CRS_WGS84, always_xy=True)

    x, y = transformer_fwd.transform(lon, lat)
    circle = Point(x, y).buffer(POSTAL_APPROX_RADIUS_M)

    # Back to WGS84
    def _project_geom_to_wgs84(geom):
        # sample exterior coords
        if geom.is_empty:
            return geom
        if geom.geom_type == "Polygon":
            exterior = geom.exterior.coords[:]
            ext_ll = [transformer_inv.transform(xx, yy) for (xx, yy) in exterior]
            return Polygon(ext_ll)
        return geom

    poly_ll = _project_geom_to_wgs84(circle)
    g = gpd.GeoDataFrame({"postal_code": [str(postal_code)]}, geometry=[poly_ll], crs=CRS_WGS84)
    return g


def assign_location(row: pd.Series, postal_polys: Dict[str, Polygon], aoi_union_ll: Optional[Polygon], city_poly_ll: Polygon, avoid_union_ll: Optional[Polygon]) -> Tuple[float, float, str]:
    """Return (lat, lon, method) where method in {clicked, sampled_zip, fallback_city}.
    If AOI union is provided, sample within postal_poly ∩ AOI; else within postal_poly.
    """
    home = parse_home_coord(row.get("Home"))
    if home is not None:
        return home[0], home[1], "clicked"

    pc = str(row.get("postal_code")) if not pd.isna(row.get("postal_code")) else None
    if pc is not None:
        pc = pc.strip().replace(".0", "").zfill(4)
    poly = postal_polys.get(pc) if pc else None

    target_poly = None
    if poly is not None:
        target_poly = poly
        if aoi_union_ll is not None:
            try:
                inter = poly.intersection(aoi_union_ll)
                if not inter.is_empty:
                    target_poly = inter
            except Exception:
                pass
        # subtract avoid (e.g., lakes)
        if avoid_union_ll is not None:
            try:
                diff = target_poly.difference(avoid_union_ll)
                if not diff.is_empty:
                    target_poly = diff
            except Exception:
                pass

    if target_poly is None or target_poly.is_empty:
        # fallback to city boundary
        target_poly = city_poly_ll
        # subtract avoid on fallback
        if avoid_union_ll is not None:
            try:
                diff = target_poly.difference(avoid_union_ll)
                if not diff.is_empty:
                    target_poly = diff
            except Exception:
                pass
        method = "fallback_city"
    else:
        method = "sampled_zip"

    # Sample point inside polygon
    minx, miny, maxx, maxy = target_poly.bounds
    for _ in range(2000):
        rx = random.uniform(minx, maxx)
        ry = random.uniform(miny, maxy)
        p = Point(rx, ry)
        if target_poly.contains(p):
            return p.y, p.x, method
    # last resort: centroid
    c = target_poly.representative_point()
    return c.y, c.x, method


def build_agents(survey_df: pd.DataFrame,
                 aoi_gdf_ll: gpd.GeoDataFrame,
                 pois_ll: gpd.GeoDataFrame,
                 osm_buildings_ll: gpd.GeoDataFrame,
                 qbuild_df: pd.DataFrame,
                 city_boundary_ll: gpd.GeoDataFrame,
                 lakes_union_ll: Optional[Polygon],
                 postal_polys: Dict[str, Polygon]) -> List[Dict[str, Any]]:
    # Prepare spatial data
    aoi_ll = aoi_gdf_ll[["aoi_id", "geometry"]].copy()
    aoi_ll = aoi_ll.set_crs(CRS_WGS84, allow_override=True)

    # AOI union for sampling
    aoi_union_ll = None
    try:
        aoi_union_ll = unary_union(aoi_ll.geometry.values.tolist()) if not aoi_ll.empty else None
    except Exception:
        aoi_union_ll = None

    # City polygon
    city_poly_ll = city_boundary_ll.geometry.iloc[0]

    # POIs category and projection for metrics
    if not pois_ll.empty:
        pois_ll = pois_ll.copy()
        pois_ll["category"] = pois_ll.apply(classify_poi_category, axis=1)
    # Project to LV95 for distances
    to_lv95 = Transformer.from_crs(CRS_WGS84, CRS_CH_LV95, always_xy=True)
    to_wgs84 = Transformer.from_crs(CRS_CH_LV95, CRS_WGS84, always_xy=True)
    aoi_lv95 = aoi_ll.to_crs(CRS_CH_LV95) if not aoi_ll.empty else aoi_ll

    # Qbuildings geodataframe in LV95
    qb_usecols = [
        "egid", "x", "y", "period", "class", "area_era_m2",
        "system_heating", "source_heating", "source_hotwater", "system_hotwater",
        "energy_heating_2024_kWh_y", "energy_hotwater_2024_kWh_y",
        "energy_heating_signature_kWh_y", "energy_cooling_signature_kWh_y", "energy_hotwater_signature_kWh_y",
        "power_heating_signature_kW", "power_cooling_signature_kW", "power_hotwater_signature_W",
        "thermal_specific_capacity_Wh_m2_K", "thermal_transmittance_signature_kW_m2_K",
        "solar_gain_factor_signature_m2", "total_annual_irr_kWh_y", "roof_annual_irr_kWh_y", "facade_annual_irr_kWh_y",
        "temperature_threshold_heating_C", "temperature_threshold_cooling_C", "temperature_interior_C",
        "id_city",
    ]
    qb_usecols_present = [c for c in qb_usecols if c in qbuild_df.columns]
    qb = qbuild_df[qb_usecols_present].dropna(subset=["x", "y"]).copy()
    qb_gdf = gpd.GeoDataFrame(qb, geometry=gpd.points_from_xy(qb["x"], qb["y"]), crs=CRS_CH_LV95)

    # Precompute Qbuildings-by-postal for sampling to existing buildings
    qb_ll = qb_gdf.to_crs(CRS_WGS84) if not qb_gdf.empty else qb_gdf
    qb_by_pc: Dict[str, List[Dict[str, Any]]] = {}
    used_qb_counts: Dict[str, int] = {}
    if qb_ll is not None and not qb_ll.empty and len(postal_polys) > 0:
        for pc, poly in postal_polys.items():
            try:
                inside = qb_ll.geometry.within(poly)
                cand = qb_ll[inside].copy()
                if cand.empty:
                    continue
                # Prefer residential classes if present
                if "class" in cand.columns:
                    cand_res = cand[cand["class"].astype(str).str.lower().str.contains("resid")]
                    if not cand_res.empty:
                        cand = cand_res
                qb_by_pc[pc] = [
                    {
                        "idx": int(i),
                        "lon": float(cand.geometry.loc[i].x),
                        "lat": float(cand.geometry.loc[i].y),
                        "bid": str(cand.loc[i, "egid"]) if "egid" in cand.columns else str(i),
                    }
                    for i in cand.index
                ]
            except Exception:
                continue

    # Precompute OSM residential buildings-by-postal (fallback pool)
    osm_by_pc: Dict[str, List[Dict[str, Any]]] = {}
    used_osm_counts: Dict[str, int] = {}
    if osm_buildings_ll is not None and not osm_buildings_ll.empty and len(postal_polys) > 0:
        # Prefer residential building types if tagged
        b = osm_buildings_ll.copy()
        if "building" in b.columns:
            res_mask = b["building"].astype(str).str.lower().isin([
                "apartments", "residential", "house", "detached", "semidetached_house", "terrace", "dormitory"
            ])
            if res_mask.any():
                b = b[res_mask]
        # Convert to centroids
        b = b[b.geometry.notnull()].copy()
        b["geometry"] = b.geometry.centroid
        for pc, poly in postal_polys.items():
            try:
                inside = b.geometry.within(poly)
                cand = b[inside].copy()
                if cand.empty:
                    continue
                # choose ID column
                id_col = "id" if "id" in cand.columns else ("osm_id" if "osm_id" in cand.columns else None)
                osm_by_pc[pc] = [
                    {
                        "lon": float(cand.geometry.loc[i].x),
                        "lat": float(cand.geometry.loc[i].y),
                        "bid": str(cand.loc[i, id_col]) if id_col else str(i),
                    }
                    for i in cand.index
                ]
            except Exception:
                continue

    agents: List[Dict[str, Any]] = []

    def _safe_json_val(v: Any) -> Any:
        try:
            if v is None:
                return None
            if pd.isna(v):
                return None
        except Exception:
            pass
        if isinstance(v, (np.integer,)):
            return int(v)
        if isinstance(v, (np.floating,)):
            return float(v)
        if isinstance(v, (np.bool_,)):
            return bool(v)
        return v

    def _norm_text(v: Any) -> Optional[str]:
        if v is None:
            return None
        try:
            if pd.isna(v):
                return None
        except Exception:
            pass
        s = str(v).strip().lower()
        if s in {"", "none", "nan"}:
            return None
        s = s.replace("’", "'")
        s = re.sub(r"\s+", " ", s)
        return s

    def _parse_year_range(v: Any) -> Optional[Tuple[int, int]]:
        s = _norm_text(v)
        if not s:
            return None
        m = re.search(r"(\d{4})\s*[-–]\s*(\d{4})", s)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            return (min(a, b), max(a, b))
        m = re.search(r"(\d{4})", s)
        if "pre" in s and m:
            y = int(m.group(1))
            return (0, y - 1)
        if "after" in s and m:
            y = int(m.group(1))
            return (y + 1, 2500)
        if s.startswith("<") and m:
            y = int(m.group(1))
            return (0, y - 1)
        if m and ("–" not in s and "-" not in s):
            y = int(m.group(1))
            return (y, y)
        return None

    def _survey_age_to_range(v: Any) -> Optional[Tuple[int, int]]:
        s = _norm_text(v)
        if not s:
            return None
        if "i don't know" in s or "dont know" in s or "no answer" in s:
            return None
        if "pre" in s:
            return (0, 1979)
        if "1980" in s and "2000" in s:
            return (1980, 2000)
        if "2001" in s and "2010" in s:
            return (2001, 2010)
        if "after" in s and "2010" in s:
            return (2011, 2500)
        return _parse_year_range(s)

    def _canon_energy_source(v: Any) -> Optional[str]:
        s = _norm_text(v)
        if not s:
            return None
        if "don't know" in s or "dont know" in s or "no answer" in s:
            return None
        if "district" in s or "dhn" in s:
            return "district"
        if "oil" in s or "heating oil" in s:
            return "oil"
        if "gas" in s:
            return "gas"
        if "heat pump" in s or "heat pumps" in s:
            return "heat_pump"
        if "solar" in s:
            return "solar"
        if "electric" in s:
            return "electricity"
        if "wood" in s or "pellet" in s:
            return "biomass"
        if "other" in s:
            return "other"
        return s

    def _canon_heating_system(v: Any) -> Optional[str]:
        s = _norm_text(v)
        if not s:
            return None
        if "don't know" in s or "dont know" in s or "no answer" in s:
            return None
        if "boiler" in s:
            return "boiler"
        if "heat pump" in s:
            return "heat_pump"
        if "electric heating" in s:
            return "electric_heating"
        if "stove" in s:
            return "stove"
        if "heat exchanger" in s or "district" in s or "dhn" in s:
            return "district_hex"
        if "solar thermal" in s:
            return "solar_thermal"
        if "other" in s:
            return "other"
        return s

    def _canon_house_type(v: Any) -> Optional[str]:
        s = _norm_text(v)
        if not s:
            return None
        if "apartment" in s:
            return "apartment"
        if "detached" in s:
            return "detached"
        if "semi" in s:
            return "semi_detached"
        if "terrace" in s:
            return "terraced"
        if "house" in s:
            return "house"
        if "other" in s:
            return "other"
        return s

    def _range_overlap_score(a: Tuple[int, int], b: Tuple[int, int]) -> float:
        a0, a1 = a
        b0, b1 = b
        inter0, inter1 = max(a0, b0), min(a1, b1)
        if inter1 < inter0:
            mid_a = 0.5 * (a0 + a1)
            mid_b = 0.5 * (b0 + b1)
            d = abs(mid_a - mid_b)
            return max(0.0, 1.0 - d / 60.0)
        inter = inter1 - inter0 + 1
        union = (max(a1, b1) - min(a0, b0) + 1)
        if union <= 0:
            return 0.0
        return float(inter) / float(union)

    def _area_similarity_score(a: Any, b: Any) -> float:
        try:
            if a is None or b is None or pd.isna(a) or pd.isna(b):
                return 0.0
        except Exception:
            return 0.0
        try:
            av = float(a)
            bv = float(b)
        except Exception:
            return 0.0
        if av <= 0 or bv <= 0:
            return 0.0
        r = max(av, bv) / min(av, bv)
        if r <= 1.25:
            return 1.0
        if r <= 1.8:
            return 0.7
        if r <= 2.8:
            return 0.4
        return 0.0

    def _score_qbuilding_match(agent_row: pd.Series, qb_row: pd.Series) -> float:
        score = 0.0

        a_age = _survey_age_to_range(agent_row.get("building_age_band"))
        b_age = _parse_year_range(qb_row.get("period"))
        if a_age and b_age:
            score += 3.0 * _range_overlap_score(a_age, b_age)

        score += 2.0 * _area_similarity_score(agent_row.get("floor_area_m2"), qb_row.get("area_era_m2"))

        a_src_h = _canon_energy_source(agent_row.get("energy_source_space_heating"))
        b_src_h = _canon_energy_source(qb_row.get("source_heating"))
        b_sys_h = _canon_heating_system(qb_row.get("system_heating"))
        if a_src_h and (a_src_h == b_src_h):
            score += 6.0
        elif a_src_h and a_src_h == "solar" and (b_sys_h == "solar_thermal"):
            score += 4.0
        elif a_src_h and a_src_h == "district" and b_src_h == "district":
            score += 6.0

        a_sys_h = _canon_heating_system(agent_row.get("space_heating_system"))
        if a_sys_h and b_sys_h and a_sys_h == b_sys_h:
            score += 3.0

        a_src_w = _canon_energy_source(agent_row.get("energy_source_hot_water"))
        b_src_w = _canon_energy_source(qb_row.get("source_hotwater"))
        if a_src_w and b_src_w and a_src_w == b_src_w:
            score += 2.0

        ht = _canon_house_type(agent_row.get("house_type"))
        try:
            qb_area = float(qb_row.get("area_era_m2")) if not pd.isna(qb_row.get("area_era_m2")) else None
        except Exception:
            qb_area = None
        sys_txt = _norm_text(qb_row.get("system_heating"))
        if ht and qb_area is not None:
            if ht == "apartment":
                if qb_area >= 300.0:
                    score += 0.8
                if sys_txt and "multiple" in sys_txt:
                    score += 0.4
            elif ht in {"detached", "house", "semi_detached", "terraced"}:
                if qb_area <= 350.0:
                    score += 0.6

        try:
            rooms = float(agent_row.get("rooms")) if not pd.isna(agent_row.get("rooms")) else None
        except Exception:
            rooms = None
        if rooms is not None and qb_area is not None and rooms > 0:
            exp_rooms = qb_area / 30.0
            if abs(exp_rooms - rooms) <= 1.5:
                score += 0.6

        return score

    def _pick_best_qbuilding(pool: List[Dict[str, Any]], agent_row: pd.Series, used_counts: Dict[str, int], max_reuse: int) -> Optional[Dict[str, Any]]:
        if not pool:
            return None
        avail = [p for p in pool if used_counts.get(p["bid"], 0) < max_reuse]
        if not avail:
            avail = list(pool)
        avail_sorted = sorted(avail, key=lambda d: used_counts.get(d["bid"], 0))
        pre = avail_sorted[:min(len(avail_sorted), QB_MATCH_PREFILTER_LIMIT)]
        if len(pre) > QB_MATCH_CANDIDATE_LIMIT:
            pre = random.sample(pre, QB_MATCH_CANDIDATE_LIMIT)

        best = None
        best_score = -1e18
        for cand in pre:
            try:
                qb_row = qb_gdf.loc[cand["idx"]]
            except Exception:
                continue
            s = _score_qbuilding_match(agent_row, qb_row)
            cnt = used_counts.get(cand["bid"], 0)
            s_adj = s - QB_MATCH_USED_PENALTY * float(cnt)
            if s_adj > best_score:
                best_score = s_adj
                best = cand
        if best is None:
            return None
        used_counts[best["bid"]] = used_counts.get(best["bid"], 0) + 1
        return best

    # Prepare AOI spatial index
    aoi_ll = aoi_ll.reset_index(drop=True)
    if not aoi_ll.empty:
        aoi_sindex = aoi_ll.sindex
    else:
        aoi_sindex = None

    # Prepare POIs in LV95 for distance queries
    if not pois_ll.empty:
        pois_ll = pois_ll.reset_index(drop=True)
        # Reproject to LV95
        def _to_lv95_point(pt: Point) -> Point:
            x, y = to_lv95.transform(pt.x, pt.y)
            return Point(x, y)
        pois_lv95 = pois_ll.copy()
        pois_lv95["geometry"] = pois_lv95.geometry.apply(_to_lv95_point)
        pois_lv95 = pois_lv95.set_crs(CRS_CH_LV95, allow_override=True)
    else:
        pois_lv95 = gpd.GeoDataFrame(geometry=[], crs=CRS_CH_LV95)

    # Build agent records
    # Helper to pick building with limited reuse
    def _pick_from_pool(pool: List[Dict[str, Any]], used_counts: Dict[str, int], max_reuse: int) -> Optional[Dict[str, Any]]:
        if not pool:
            return None
        # sort by current usage count (ascending) to distribute load
        sorted_pool = sorted(pool, key=lambda d: used_counts.get(d["bid"], 0))
        for cand in sorted_pool:
            cnt = used_counts.get(cand["bid"], 0)
            if cnt < max_reuse:
                used_counts[cand["bid"]] = cnt + 1
                return cand
        return None

    for _, row in survey_df.iterrows():
        lat, lon, method = assign_location(row, postal_polys, aoi_union_ll, city_poly_ll, lakes_union_ll)
        forced_qb_idx = None
        pc_row = str(row.get("postal_code")).strip() if not pd.isna(row.get("postal_code")) else None
        if pc_row:
            pc_row = pc_row.replace(".0", "").zfill(4)
        if method != "clicked" and pc_row:
            # Try Qbuildings pool first
            qb_pool = qb_by_pc.get(pc_row, [])
            pick_q = _pick_best_qbuilding(qb_pool, row, used_qb_counts, MAX_BUILDING_REUSE)
            if pick_q is not None:
                lat, lon = pick_q["lat"], pick_q["lon"]
                forced_qb_idx = pick_q.get("idx")
                method = "sampled_building_zip"
            else:
                # Try OSM buildings pool
                osm_pool = osm_by_pc.get(pc_row, [])
                pick_o = _pick_from_pool(osm_pool, used_osm_counts, MAX_BUILDING_REUSE)
                if pick_o is not None:
                    lat, lon = pick_o["lat"], pick_o["lon"]
                    method = "sampled_osm_building_zip"
        agent_point_ll = Point(lon, lat)

        # Project agent point to LV95 once (reused in AOI, POIs, and Qbuildings matching)
        x_lv95, y_lv95 = to_lv95.transform(lon, lat)
        agent_point_lv95 = Point(x_lv95, y_lv95)

        # AOI assignment (point-in-polygon; fallback to nearest within 250m)
        aoi_id_val = None
        aoi_assign_note = None
        if aoi_sindex is not None:
            try:
                cand_idx = list(aoi_sindex.intersection(agent_point_ll.bounds))
                for idx in cand_idx:
                    if aoi_ll.geometry.iloc[idx].contains(agent_point_ll):
                        aoi_id_val = int(aoi_ll.aoi_id.iloc[idx])
                        aoi_assign_note = "contains"
                        break
            except Exception:
                aoi_id_val = None
        if aoi_id_val is None and not aoi_lv95.empty:
            try:
                agent_gdf_lv95_tmp = gpd.GeoDataFrame(index=[0], geometry=[agent_point_lv95], crs=CRS_CH_LV95)
                jn = gpd.sjoin_nearest(agent_gdf_lv95_tmp, aoi_lv95[["aoi_id", "geometry"]], how="left", distance_col="dist_m")
                if not jn.empty and not pd.isna(jn.iloc[0].get("aoi_id")):
                    distm = float(jn.iloc[0].get("dist_m", np.nan))
                    if not np.isnan(distm) and distm <= 250.0:
                        aoi_id_val = int(jn.iloc[0]["aoi_id"])
                        aoi_assign_note = "nearest_<=250m"
            except Exception:
                pass

        # Nearest Qbuilding in LV95
        agent_gdf_lv95 = gpd.GeoDataFrame(index=[0], geometry=[agent_point_lv95], crs=CRS_CH_LV95)
        nearest_idx = None
        if forced_qb_idx is not None:
            nearest_idx = forced_qb_idx
        else:
            try:
                joined = gpd.sjoin_nearest(agent_gdf_lv95, qb_gdf[["egid", "geometry"]], how="left", distance_col="dist_m")
                if not joined.empty and not pd.isna(joined.iloc[0].get("egid")):
                    # Find the matched index in qb_gdf
                    nearest_idx = qb_gdf[qb_gdf.egid == joined.iloc[0]["egid"]].index[0]
            except Exception:
                nearest_idx = None

        qb_entry: Optional[Dict[str, Any]] = None
        if nearest_idx is not None:
            row_qb = qb_gdf.loc[nearest_idx]
            qb_entry = {
                "egid": str(row_qb.egid) if not pd.isna(row_qb.egid) else None,
                "x": float(row_qb.geometry.x),
                "y": float(row_qb.geometry.y),
                "period": row_qb.period if not pd.isna(row_qb.period) else None,
                "class": row_qb["class"] if not pd.isna(row_qb["class"]) else None,
                "area_era_m2": float(row_qb.area_era_m2) if not pd.isna(row_qb.area_era_m2) else None,
                "system_heating": row_qb.system_heating if not pd.isna(row_qb.system_heating) else None,
                "source_heating": row_qb.source_heating if not pd.isna(row_qb.source_heating) else None,
                "energy_heating_2024_kWh_y": float(row_qb.energy_heating_2024_kWh_y) if not pd.isna(row_qb.energy_heating_2024_kWh_y) else None,
                "energy_hotwater_2024_kWh_y": float(row_qb.energy_hotwater_2024_kWh_y) if not pd.isna(row_qb.energy_hotwater_2024_kWh_y) else None,
                "source_hotwater": row_qb.source_hotwater if ("source_hotwater" in row_qb.index and not pd.isna(row_qb.source_hotwater)) else None,
                "system_hotwater": row_qb.system_hotwater if ("system_hotwater" in row_qb.index and not pd.isna(row_qb.system_hotwater)) else None,
                "energy_heating_signature_kWh_y": float(row_qb.energy_heating_signature_kWh_y) if ("energy_heating_signature_kWh_y" in row_qb.index and not pd.isna(row_qb.energy_heating_signature_kWh_y)) else None,
                "energy_cooling_signature_kWh_y": float(row_qb.energy_cooling_signature_kWh_y) if ("energy_cooling_signature_kWh_y" in row_qb.index and not pd.isna(row_qb.energy_cooling_signature_kWh_y)) else None,
                "energy_hotwater_signature_kWh_y": float(row_qb.energy_hotwater_signature_kWh_y) if ("energy_hotwater_signature_kWh_y" in row_qb.index and not pd.isna(row_qb.energy_hotwater_signature_kWh_y)) else None,
                "power_heating_signature_kW": float(row_qb.power_heating_signature_kW) if ("power_heating_signature_kW" in row_qb.index and not pd.isna(row_qb.power_heating_signature_kW)) else None,
                "power_cooling_signature_kW": float(row_qb.power_cooling_signature_kW) if ("power_cooling_signature_kW" in row_qb.index and not pd.isna(row_qb.power_cooling_signature_kW)) else None,
                "power_hotwater_signature_W": float(row_qb.power_hotwater_signature_W) if ("power_hotwater_signature_W" in row_qb.index and not pd.isna(row_qb.power_hotwater_signature_W)) else None,
                "thermal_specific_capacity_Wh_m2_K": float(row_qb.thermal_specific_capacity_Wh_m2_K) if ("thermal_specific_capacity_Wh_m2_K" in row_qb.index and not pd.isna(row_qb.thermal_specific_capacity_Wh_m2_K)) else None,
                "thermal_transmittance_signature_kW_m2_K": float(row_qb.thermal_transmittance_signature_kW_m2_K) if ("thermal_transmittance_signature_kW_m2_K" in row_qb.index and not pd.isna(row_qb.thermal_transmittance_signature_kW_m2_K)) else None,
                "solar_gain_factor_signature_m2": float(row_qb.solar_gain_factor_signature_m2) if ("solar_gain_factor_signature_m2" in row_qb.index and not pd.isna(row_qb.solar_gain_factor_signature_m2)) else None,
                "total_annual_irr_kWh_y": float(row_qb.total_annual_irr_kWh_y) if ("total_annual_irr_kWh_y" in row_qb.index and not pd.isna(row_qb.total_annual_irr_kWh_y)) else None,
                "roof_annual_irr_kWh_y": float(row_qb.roof_annual_irr_kWh_y) if ("roof_annual_irr_kWh_y" in row_qb.index and not pd.isna(row_qb.roof_annual_irr_kWh_y)) else None,
                "facade_annual_irr_kWh_y": float(row_qb.facade_annual_irr_kWh_y) if ("facade_annual_irr_kWh_y" in row_qb.index and not pd.isna(row_qb.facade_annual_irr_kWh_y)) else None,
                "temperature_threshold_heating_C": float(row_qb.temperature_threshold_heating_C) if ("temperature_threshold_heating_C" in row_qb.index and not pd.isna(row_qb.temperature_threshold_heating_C)) else None,
                "temperature_threshold_cooling_C": float(row_qb.temperature_threshold_cooling_C) if ("temperature_threshold_cooling_C" in row_qb.index and not pd.isna(row_qb.temperature_threshold_cooling_C)) else None,
                "temperature_interior_C": float(row_qb.temperature_interior_C) if ("temperature_interior_C" in row_qb.index and not pd.isna(row_qb.temperature_interior_C)) else None,
                "id_city": int(row_qb.id_city) if ("id_city" in row_qb.index and not pd.isna(row_qb.id_city)) else None,
            }
        
        # Amenity summary near agent (500 m)
        amenity_summary: Dict[str, Any] = {}
        if not pois_lv95.empty:
            try:
                buffer = agent_point_lv95.buffer(AMENITY_RADIUS_M)
                cand = pois_lv95[pois_lv95.geometry.within(buffer)]
                if not cand.empty:
                    counts = cand.groupby("category").size().sort_values(ascending=False)
                    amenity_summary["counts_within_500m"] = counts.to_dict()
                # nearest per selected categories
                cat_list = ["grocery", "education", "health", "leisure", "food_drink", "transit"]
                for cat in cat_list:
                    sub = pois_lv95[pois_lv95["category"] == cat]
                    if sub.empty:
                        amenity_summary[f"nearest_{cat}_m"] = None
                    else:
                        # compute min distance
                        dists = sub.distance(agent_point_lv95)
                        amenity_summary[f"nearest_{cat}_m"] = float(dists.min()) if len(dists) else None
            except Exception:
                pass

        survey_pref = {
            "Heating_control": _safe_json_val(row.get("Heating_control")) if "Heating_control" in row.index else None,
            "comfort_winter": _safe_json_val(row.get("comfort_winter")) if "comfort_winter" in row.index else None,
            "comfort_summer": _safe_json_val(row.get("comfort_summer")) if "comfort_summer" in row.index else None,
            "cooling_needs": _safe_json_val(row.get("cooling_needs")) if "cooling_needs" in row.index else None,
            "air_conditioner_count": _safe_json_val(row.get("air_conditioner_count")) if "air_conditioner_count" in row.index else None,
            "air_conditioner_usage": _safe_json_val(row.get("air_conditioner_usage")) if "air_conditioner_usage" in row.index else None,
            "cooling_fans_count": _safe_json_val(row.get("cooling_fans_count")) if "cooling_fans_count" in row.index else None,
            "cooling_fans_usage": _safe_json_val(row.get("cooling_fans_usage")) if "cooling_fans_usage" in row.index else None,
            "heating_system_set_point": _safe_json_val(row.get("heating_system_set_point")) if "heating_system_set_point" in row.index else None,
        }

        agent = {
            "id": int(row.get("id")) if not pd.isna(row.get("id")) else None,
            "postal_code": pc_row if pc_row else (str(row.get("postal_code")).strip().replace(".0", "").zfill(4) if not pd.isna(row.get("postal_code")) else None),
            "clicked_location": None,
            "assigned_location": {"lat": lat, "lon": lon},
            "assigned_method": method,
            "aoi_id": aoi_id_val,
            "survey_preferences": survey_pref,
            "qbuilding": qb_entry,
            "amenities": amenity_summary,
            "notes": aoi_assign_note,
        }
        # include clicked location if available
        home = parse_home_coord(row.get("Home"))
        if home is not None:
            agent["clicked_location"] = {"lat": home[0], "lon": home[1]}

        agents.append(agent)

    return agents


def plot_agents_map(agents: List[Dict[str, Any]], aoi_gdf_ll: gpd.GeoDataFrame, postal_gdf_ll: gpd.GeoDataFrame, city_boundary_ll: gpd.GeoDataFrame, lakes_ll: Optional[gpd.GeoDataFrame] = None):
    if folium is None:
        raise ImportError("Folium is required for map rendering. Please install with: pip install folium")

    # Build agents DataFrame for easier iteration
    df = pd.DataFrame([
        {
            "id": ag.get("id"),
            "postal_code": ag.get("postal_code"),
            "lat": ag["assigned_location"]["lat"],
            "lon": ag["assigned_location"]["lon"],
            "method": ag.get("assigned_method"),
            "aoi_id": ag.get("aoi_id"),
            "q_egid": (ag.get("qbuilding") or {}).get("egid"),
            "q_period": (ag.get("qbuilding") or {}).get("period"),
            "q_class": (ag.get("qbuilding") or {}).get("class"),
            "q_area_era_m2": (ag.get("qbuilding") or {}).get("area_era_m2"),
            "q_system_heating": (ag.get("qbuilding") or {}).get("system_heating"),
            "q_source_heating": (ag.get("qbuilding") or {}).get("source_heating"),
            "q_energy_heat": (ag.get("qbuilding") or {}).get("energy_heating_2024_kWh_y"),
            "q_energy_hw": (ag.get("qbuilding") or {}).get("energy_hotwater_2024_kWh_y"),
        }
        for ag in agents
    ])

    # Map center
    if not df.empty:
        ctr_lat = float(df["lat"].mean())
        ctr_lon = float(df["lon"].mean())
    else:
        c = city_boundary_ll.geometry.iloc[0].centroid
        ctr_lat, ctr_lon = float(c.y), float(c.x)

    m = folium.Map(location=[ctr_lat, ctr_lon], zoom_start=12, tiles="cartodbpositron")

    # Helper to add a GeoDataFrame as a layer with safe properties
    def add_geojson_layer(gdf: gpd.GeoDataFrame, name: str, style: Dict, fields: Optional[List[str]] = None, show: bool = True):
        if gdf is None or gdf.empty:
            return
        g = gdf.copy()
        g = g[g.geometry.notnull()].copy()
        if fields is not None:
            keep = [c for c in fields if c in g.columns]
            g = g[keep + ["geometry"]] if keep else g[["geometry"]]
        # Build FeatureCollection manually with only allowed fields
        features = []
        use_cols = [c for c in g.columns if c != "geometry"]
        for _, row in g.iterrows():
            props = {}
            for c in use_cols:
                v = row[c]
                if pd.isna(v):
                    props[c] = None
                elif isinstance(v, (int, float, str)):
                    props[c] = v
                else:
                    # coerce everything else to string (incl. Timestamp, numpy types)
                    try:
                        props[c] = str(v)
                    except Exception:
                        props[c] = None
            try:
                geom = mapping(row.geometry)
            except Exception:
                continue
            features.append({"type": "Feature", "properties": props, "geometry": geom})
        geojson_data = {"type": "FeatureCollection", "features": features}
        # tooltip from up to first 3 non-geometry columns
        cols = use_cols[:3]
        tooltip = folium.GeoJsonTooltip(fields=cols, aliases=cols, sticky=False) if cols else None
        folium.GeoJson(
            data=geojson_data,
            name=name,
            style_function=lambda x, s=style: s,
            highlight_function=lambda x: {"weight": max(1.5, style.get("weight", 1)), "fillOpacity": min(0.6, style.get("fillOpacity", 0.3))},
            tooltip=tooltip,
            show=show,
        ).add_to(m)

    # AOI
    try:
        aoi_plot = aoi_gdf_ll.copy()
        aoi_plot = aoi_plot[aoi_plot.geometry.notnull()].copy()
        aoi_plot["geometry"] = aoi_plot.geometry.simplify(0.0008, preserve_topology=True)
        add_geojson_layer(aoi_plot, name="AOI areas", style=dict(fillColor="#1f77b4", color="#1f77b4", weight=1, fillOpacity=0.5), fields=["aoi_id"], show=True)
    except Exception:
        pass

    # Postal
    try:
        if postal_gdf_ll is not None and not postal_gdf_ll.empty:
            post_plot = postal_gdf_ll.copy()
            post_plot = post_plot[post_plot.geometry.notnull()].copy()
            post_plot["geometry"] = post_plot.geometry.simplify(0.0012, preserve_topology=True)
            add_geojson_layer(post_plot, name="Postal areas", style=dict(fillColor="#EF553B", color="#EF553B", weight=2, fillOpacity=0.45), fields=["postal_code"], show=True)
    except Exception:
        pass

    # Lakes
    try:
        if lakes_ll is not None and not lakes_ll.empty:
            lakes_plot = lakes_ll.copy()
            lakes_plot = lakes_plot[lakes_plot.geometry.notnull()].copy()
            lakes_plot["geometry"] = lakes_plot.geometry.simplify(0.0008, preserve_topology=True)
            # Do not include any attributes to avoid serialization issues
            add_geojson_layer(lakes_plot, name="Lakes", style=dict(fillColor="#4C78A8", color="#4C78A8", weight=1, fillOpacity=0.35), fields=[], show=True)
    except Exception:
        pass

    # City boundary
    try:
        city_plot = city_boundary_ll.copy()
        city_plot = city_plot[city_plot.geometry.notnull()].copy()
        city_plot["geometry"] = city_plot.geometry.simplify(0.0005, preserve_topology=True)
        # No attributes needed for boundary
        add_geojson_layer(city_plot, name="City boundary", style=dict(color="#2ca02c", weight=2, fillOpacity=0.0), fields=[], show=True)
    except Exception:
        pass

    # Agents
    method_colors = {
        "clicked": "#1f77b4",
        "sampled_building_zip": "#ff7f0e",
        "sampled_osm_building_zip": "#2ca02c",
        "sampled_zip": "#d62728",
        "fallback_city": "#9467bd",
    }
    try:
        agents_group = folium.FeatureGroup(name="Agents", show=True)

        for _, r in df.iterrows():
            lat = float(r["lat"])
            lon = float(r["lon"])
            method = str(r.get("method"))
            color = method_colors.get(method, "#444444")
            popup_html = f"""
            <div style='font-size:12px'>
                <b>ID</b>: {r.get('id')}<br>
                <b>Postal</b>: {r.get('postal_code')}<br>
                <b>AOI</b>: {r.get('aoi_id')}<br>
                <b>Method</b>: {method}<br>
                <b>EGID</b>: {r.get('q_egid')}<br>
                <b>Class</b>: {r.get('q_class')}<br>
                <b>Period</b>: {r.get('q_period')}<br>
                <b>ERA m²</b>: {r.get('q_area_era_m2')}<br>
                <b>Heating sys</b>: {r.get('q_system_heating')}<br>
                <b>Heating src</b>: {r.get('q_source_heating')}<br>
                <b>Energy heat</b>: {r.get('q_energy_heat')}<br>
                <b>Energy HW</b>: {r.get('q_energy_hw')}<br>
                <b>Lat</b>: {lat:.5f} | <b>Lon</b>: {lon:.5f}
            </div>
            """
            marker = folium.CircleMarker(
                location=[lat, lon],
                radius=4,
                color=color,
                fill=True,
                fill_color=color,
                fill_opacity=0.9,
                weight=1,
                tooltip=str(r.get("id")),
                popup=folium.Popup(popup_html, max_width=350),
            )
            marker.add_to(agents_group)
        agents_group.add_to(m)
    except Exception:
        pass

    folium.LayerControl(collapsed=False).add_to(m)

    # Static legend for methods
    try:
        legend_items = "".join([
            f"<div><span style='display:inline-block;width:12px;height:12px;background:{col};margin-right:6px;border:1px solid #777;'></span>{lbl}</div>"
            for lbl, col in method_colors.items()
        ])
        legend_html = f"""
        <div style='position: fixed; bottom: 20px; left: 20px; z-index: 9999; background: white; padding: 8px 10px; border: 1px solid #ccc; box-shadow: 0 1px 4px rgba(0,0,0,0.3); font-size: 12px;'>
            <b>Agent placement</b><br/>
            {legend_items}
        </div>
        """
        try:
            from branca.element import Element as _BrancaElement
            m.get_root().html.add_child(_BrancaElement(legend_html))
        except Exception:
            try:
                m.get_root().html.add_child(folium.Element(legend_html))
            except Exception:
                pass
    except Exception:
        pass

    out_path = os.path.join(PLOTS_DIR, "agents_map.html")
    m.save(out_path)
    return out_path


def main():
    ensure_dirs()

    # Load survey
    survey = pd.read_csv(SURVEY_CSV)

    # Prepare city boundary
    city_boundary_ll = get_city_boundary()

    # AOIs and POIs
    aoi_ll = get_osm_aoi_polygons(city_boundary_ll)
    pois_ll = get_osm_pois(city_boundary_ll)
    osm_buildings_ll = get_osm_buildings(city_boundary_ll)
    postal_rows = survey["postal_code"].dropna().astype(str).unique().tolist()
    postal_rows = [str(x).strip().replace(".0", "").zfill(4) for x in postal_rows]
    ch_plz = get_ch_plz_gdf_ll()
    if ch_plz is not None and not ch_plz.empty and len(postal_rows) > 0:
        postal_gdf_ll = ch_plz[ch_plz["postal_code"].isin(postal_rows)].copy()
    else:
        postal_polys_list = []
        if pgeocode is not None and len(postal_rows) > 0:
            nomi = pgeocode.Nominatim("ch")
            for pc in postal_rows:
                g = postal_polygon_for_code(pc, nomi)
                if g is not None and not g.empty:
                    g["postal_code"] = pc
                    postal_polys_list.append(g)
        postal_gdf_ll = gpd.GeoDataFrame(pd.concat(postal_polys_list, ignore_index=True), crs=CRS_WGS84) if postal_polys_list else gpd.GeoDataFrame(geometry=[], crs=CRS_WGS84)

    postal_polys: Dict[str, Polygon] = {}
    if postal_gdf_ll is not None and not postal_gdf_ll.empty:
        for _, r in postal_gdf_ll.iterrows():
            try:
                pc = str(r.get("postal_code")).strip().replace(".0", "").zfill(4)
                if pc and r.geometry is not None and not r.geometry.is_empty:
                    postal_polys[pc] = r.geometry
            except Exception:
                continue

    if postal_gdf_ll is not None and not postal_gdf_ll.empty:
        try:
            area_union = unary_union(postal_gdf_ll.geometry.tolist())
            area_boundary_ll = gpd.GeoDataFrame(index=[0], geometry=[area_union], crs=CRS_WGS84)
        except Exception:
            area_boundary_ll = city_boundary_ll
    else:
        area_boundary_ll = city_boundary_ll

    lakes_ll = get_ch_lakes_gdf_ll(area_boundary_ll)
    if lakes_ll is None or lakes_ll.empty:
        lakes_ll = get_lakes_gdf_ll(city_boundary_ll)

    # Load Qbuildings (selected columns only for memory)
    usecols = [
        "egid", "x", "y", "period", "class", "area_era_m2",
        "system_heating", "source_heating", "source_hotwater", "system_hotwater",
        "energy_heating_2024_kWh_y", "energy_hotwater_2024_kWh_y",
        "energy_heating_signature_kWh_y", "energy_cooling_signature_kWh_y", "energy_hotwater_signature_kWh_y",
        "power_heating_signature_kW", "power_cooling_signature_kW", "power_hotwater_signature_W",
        "thermal_specific_capacity_Wh_m2_K", "thermal_transmittance_signature_kW_m2_K",
        "solar_gain_factor_signature_m2", "total_annual_irr_kWh_y", "roof_annual_irr_kWh_y", "facade_annual_irr_kWh_y",
        "temperature_threshold_heating_C", "temperature_threshold_cooling_C", "temperature_interior_C",
        "id_city",
    ]
    qb_path = QBUILDINGS_SURVEY_CSV if os.path.isfile(QBUILDINGS_SURVEY_CSV) else QBUILDINGS_CSV
    qb_cols = pd.read_csv(qb_path, nrows=0).columns
    qb_usecols = [c for c in usecols if c in qb_cols]
    qbuild_df = pd.read_csv(qb_path, usecols=qb_usecols)
    # Normalize EGID to string to support composite IDs like '886108/886113/886116'
    if "egid" in qbuild_df.columns:
        qbuild_df["egid"] = qbuild_df["egid"].astype(str)

    # Build agents
    lakes_union_ll = unary_union(lakes_ll.geometry.tolist()) if lakes_ll is not None and not lakes_ll.empty else None
    agents = build_agents(survey, aoi_ll, pois_ll, osm_buildings_ll, qbuild_df, area_boundary_ll, lakes_union_ll, postal_polys)

    # Write JSON
    agents_path = os.path.join(OUTPUT_DIR, "agents.json")
    with open(agents_path, "w", encoding="utf-8") as f:
        json.dump(agents, f, ensure_ascii=False, indent=2)

    # Plot map
    map_path = plot_agents_map(agents, aoi_ll, postal_gdf_ll, area_boundary_ll, lakes_ll)

    print(f"Wrote agents to: {agents_path}")
    print(f"Saved map to: {map_path}")


if __name__ == "__main__":
    warnings.filterwarnings("ignore", category=UserWarning)
    main()
