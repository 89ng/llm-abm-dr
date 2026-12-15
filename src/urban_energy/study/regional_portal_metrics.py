"""Lausanne portal indicators. Energy uses regional HT totals, adoption uses census counts.

All shares are fractions except the explicitly percentage-valued illustrative water
reuse field. The historical Swiss reference profile is fixed across scenarios.
"""
from __future__ import annotations

import csv
import math
from pathlib import Path

PRIMARY_ENERGY_PROFILE = {
    "version": "KBOB 2009/1:2016",
    "source": "https://www.kbob.admin.ch/dam/fr/sd-web/EoVAHXgiDYjY/"
              "20171109_2009_1_2016_Empfehlung__Oekobilanzdaten_im_Baubereich_DE.pdf",
    "pages": [16, 17],
    "factors": {"electricity": 3.008, "DistrictHeating": 0.875, "Gas": 1.165, "Oil": 1.307, "Wood": 1.774},
    "ids": {"electricity": "45.020", "DistrictHeating": "42.016", "Gas": "43.002",
            "Oil": "43.001", "Wood": "43.006"},
    "assumptions_en": "Historical total primary energy. Gross HVAC electricity before PV, average Swiss "
                      "district heat with unit transfer efficiency, useful boiler heat with log wood as proxy. "
                      "Boiler factors include conversion losses. No 2050 forecast or certification is implied.",
    "assumptions_zh": "历史总一次能源系数。暖通用电未扣除光伏，瑞士平均区域供热按传输效率 1 计，"
                      "锅炉按有效供热量计，木材以原木为代表。系数已含锅炉损耗，不用于 2050 年预测或认证。",
}
WATER = {
    "status": "placeholder", "badge": "Placeholder · 示意数据",
    "note_en": "All scenarios use the same illustrative water values until the water model is integrated.",
    "note_zh": "水模型接入前，各情景的水系统指标暂用统一示意值。",
    "domestic_consumption_l_person_day": 140.0, "water_reuse_pct": 15.0,
    "runoff_m3_event": 625.0, "flood_depth_m": 0.10,
}


def _metric(en, zh, unit, definition_en, definition_zh):
    return dict(label_en=en, label_zh=zh, unit=unit, definition_en=definition_en, definition_zh=definition_zh)


METRIC_DEFINITIONS = {
    "heating_cooling_primary_energy_kwh_m2_yr": _metric(
        "Heating and cooling primary energy", "供暖与制冷一次能源强度", "kWh/m²·yr",
        "Annual heating plus cooling primary energy using KBOB 2009/1:2016, divided by HT-conditioned floor area.",
        "采用 KBOB 2009/1:2016 系数，将全年供暖与制冷一次能源之和除以 HT 加权空调建筑面积。"),
    "heating_primary_energy_kwh_m2_yr": _metric(
        "Heating primary energy", "供暖一次能源强度", "kWh/m²·yr",
        "Annual HP electricity and useful district and boiler heat times carrier factors per conditioned m².",
        "全年热泵用电、区域供热与锅炉有效供热量分别乘一次能源系数，再除以空调建筑面积。"),
    "cooling_primary_energy_kwh_m2_yr": _metric(
        "Cooling primary energy", "制冷一次能源强度", "kWh/m²·yr",
        "Annual gross cooling electricity times 3.008 per conditioned m².", "全年制冷总用电量乘 3.008 再除以空调建筑面积。"),
    "ht_conditioned_era_m2": _metric("Conditioned area", "空调建筑面积", "m²",
        "Sum of sample conditioned areas times HT weights.", "样本空调建筑面积按 HT 权重加总。"),
    "domestic_peak_kw": _metric("Domestic peak", "住户用电峰值", "kWₑ",
        "Maximum citywide non-HVAC power over the winter evaluation week, January 15–21. 1 MW = 1,000 kW.",
        "冬季评估周（1 月 15–21 日）全市住宅非暖通用电的最大功率。1 MW = 1,000 kW。"),
    "hp_peak_kw": _metric("Heat pump peak", "热泵用电峰值", "kWₑ",
        "Maximum concurrent citywide heating and cooling electricity over the winter evaluation week. 1 MW = 1,000 kW.",
        "冬季评估周全市热泵供暖与制冷用电同时功率之和的最大值。1 MW = 1,000 kW。"),
    "ev_peak_kw": _metric("EV charging", "电动汽车充电", "kWₑ",
        "EV charging is outside the simulation boundary and excluded from electricity and flexibility indicators.",
        "当前模型尚未模拟电动汽车充电，所有用电及灵活性指标均不包含 EV 负荷。"),
    "annual_pv_demand_ratio": _metric("Annual PV/demand", "年度光伏供需比", "%",
        "Annual PV50 generation divided by annual gross residential electricity demand. "
        "This compares annual volumes without matching generation and demand in time. Values may exceed 100%.",
        "全年 PV50 发电量除以全年住宅总用电量。仅比较年度总量，不考虑发电与用电的时间匹配，结果可超过 100%。"),
    "regional_self_sufficiency": _metric("Regional self-sufficiency", "区域电力自给率", "%",
        "At each 15-minute step, sum PV generation and demand across the residential district, "
        "take their minimum, then divide the annual sum by annual gross demand.",
        "每 15 分钟汇总整个住宅区域的光伏发电与用电需求，取两者较小值，全年累加后除以全年住宅总用电量。"),
    "regional_self_consumption": _metric("Regional self-consumption", "区域光伏自用率", "%",
        "Regional coincident PV absorption divided by annual PV50 generation.", "区域同时消纳的光伏电量除以全年 PV50 发电量。"),
    "domestic_consumption_l_person_day": _metric("Domestic water", "生活用水量", "L/cap·d",
        "Illustrative domestic water volume divided by resident-days.", "示意生活用水量除以居民总人日数。"),
    "water_reuse_pct": _metric("Water reuse", "水回用率", "%",
        "Illustrative reused water divided by domestic water demand.", "示意回用水量占生活用水总需求的比例。"),
    "runoff_m3_event": _metric("Runoff", "径流量", "m³",
        "Illustration for one 250 m cell with 20 mm rainfall and a 0.5 runoff coefficient.",
        "以 250 米网格、20 毫米降雨和 0.5 径流系数计算的示意值。"),
    "flood_depth_m": _metric("Flood depth", "积水深度", "m",
        "Illustrative maximum local inundation depth.", "局部最大积水深度示意值。"),
}
for _peak in ("domestic_peak_kw", "hp_peak_kw"):
    _base = METRIC_DEFINITIONS[_peak]
    for _suffix, _en, _zh in (("dw", "HT dwelling", "HT 加权住宅户数"), ("bldg", "building", "全体建筑数")):
        METRIC_DEFINITIONS[f"{_peak}_per_{_suffix}"] = _metric(
            f"{_base['label_en']} per {_en}", f"{_base['label_zh']}（按{_zh}折算）", "kWₑ",
            f"Winter citywide {_base['label_en'].lower()} divided by the {_en} count.",
            f"冬季全市{_base['label_zh']}除以{_zh}。")
for _season, _zh in (("winter", "冬季"), ("summer", "夏季")):
    METRIC_DEFINITIONS[f"{_season}_flexibility_mwh_per_h"] = _metric(
        f"{_season.title()} flexibility", f"{_zh}灵活性", "MWh/h",
        "Mean hourly electricity reduction across 17:00–22:00 (weekly evening reduction ÷ 35 h, "
        "numerically equal to mean shed power in MW).",
        "晚间高峰（17–22 时）每小时平均可削减电量（周晚峰总削减量 ÷ 35 小时），数值上等同于平均削峰功率（MW）。")
    METRIC_DEFINITIONS[f"{_season}_flexibility_kwh_per_step"] = _metric(
        f"{_season.title()} flexibility", f"{_zh}灵活性", "kWh/15 min",
        f"Signed {_season} evening reduction with staggered 2h HP control and wet shifting, "
        "averaged over 140 quarter-hours from 17:00 to 22:00 in the evaluation week.",
        f"{_zh}评估周热泵错峰控制两小时并转移湿家电负荷，17–22 时净削减电量除以 140 个时段，保留负值。")
for _key, _en, _zh in (
    ("pv_adoption", "PV adoption", "光伏普及率"), ("hp_adoption", "Heat pump adoption", "热泵普及率"),
    ("dh_adoption", "District heating", "区域供热普及率"), ("renovated", "Renovation (LR + HR)", "改造率（LR + HR）"),
    ("lr", "Light renovation", "轻度改造率"), ("hr", "Heavy renovation", "深度改造率"),
):
    METRIC_DEFINITIONS[f"{_key}_share"] = _metric(
        _en, _zh, "%", f"{_en} as a share of all HERUS buildings. HP and PV may overlap. "
        "HP adoption measures technology uptake, independent of the electricity mix.",
        f"{_zh}按 HERUS 全部建筑数量计算。热泵和光伏可重叠，热泵普及率仅反映技术采用情况。")


def stock_counts(rows):
    """Exact population counts at either the regional or cell level."""
    lr = sum(r["renovationState"] == "LR" for r in rows)
    hr = sum(r["renovationState"] == "HR" for r in rows)
    hp = sum(r["heatingSystem"] == "HeatPump" for r in rows)
    dh = sum(r["heatingSystem"] == "DistrictHeating" for r in rows)
    return dict(n_buildings=len(rows), n_dwellings=sum(r["dwelling_count"] for r in rows),
                new_n=sum(r["is_new_build"] for r in rows), hp_n=hp, dh_n=dh, other_n=len(rows) - hp - dh,
                pv_n=sum(r["pvAdopted"] for r in rows), lr_n=lr, hr_n=hr, renovated_n=lr + hr)


def primary_energy(total, sample_csv):
    """Convert gross electricity and useful heat in MWh to kWh per HT m²."""
    factors = PRIMARY_ENERGY_PROFILE["factors"]
    other = total["other_by_raw_heating_system"]
    for carrier, value in other.items():
        if value and carrier not in ("Gas", "Oil", "Wood"):
            raise ValueError(f"unexpected nonzero raw heating system: {carrier}")
    with Path(sample_csv).open(encoding="utf-8-sig", newline="") as stream:
        area = math.fsum(float(row["w_h"]) * float(row["area_m2"]) for row in csv.DictReader(stream))
    if not math.isfinite(area) or area <= 0:
        raise ValueError("invalid HT conditioned area")
    heat = 1000 / area * (total["hp_heating_mwh_e"] * factors["electricity"]
                          + total["dh_mwh_th"] * factors["DistrictHeating"]
                          + sum(value * factors[key] for key, value in other.items() if value))
    cool = 1000 / area * total["hp_cooling_mwh_e"] * factors["electricity"]
    return dict(ht_conditioned_era_m2=area, heating_primary_energy_kwh_m2_yr=heat,
                cooling_primary_energy_kwh_m2_yr=cool, heating_cooling_primary_energy_kwh_m2_yr=heat + cool)


def quadrant_kpis(bundle, sample_csv, stock):
    """Compute citywide results from the baseline bundle, never by summing grid estimates."""
    total = bundle["annual_baseline"]["total"]
    result = primary_energy(total, sample_csv)
    ts = bundle["weeks"]["winter"]["arms"]["baseline"]["timeseries_15min"]
    peaks = {"domestic": max(ts["non_hvac_mw"]),
             "hp": max(h + c for h, c in zip(ts["hp_elec_mw"], ts["cool_elec_mw"], strict=True))}
    n = stock["n_buildings"]
    for name, mw in peaks.items():
        result[f"{name}_peak_kw"] = 1000 * mw
        result[f"{name}_peak_kw_per_dw"] = 1000 * mw / bundle["meta"]["weighted_dwellings"]
        result[f"{name}_peak_kw_per_bldg"] = 1000 * mw / n
    pv = total["pv_50"]
    demand = total["total_electric_mwh_e"]
    generation, absorbed = pv["generation_mwh"], pv["regional_absorption_mwh"]
    result.update(ev_peak_kw=None, ev_status="unmodelled",
                  annual_pv_demand_ratio=generation / demand if demand else None,
                  regional_self_sufficiency=absorbed / demand if demand else None,
                  regional_self_consumption=absorbed / generation if generation else None)
    for season in ("winter", "summer"):
        shed = bundle["weeks"][season]["dr_potential"]["evening_total_shed_mwh"]
        result[f"{season}_flexibility_kwh_per_step"] = 1000 * shed / (7 * 5 * 4)
        result[f"{season}_flexibility_mwh_per_h"] = shed / (7 * 5)
    for name in ("pv", "hp", "dh", "renovated", "lr", "hr"):
        suffix = "adoption_share" if name in ("pv", "hp", "dh") else "share"
        result[f"{name}_{suffix}"] = stock[f"{name}_n"] / n
    return result
