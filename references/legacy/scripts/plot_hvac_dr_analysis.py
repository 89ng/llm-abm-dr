"""Generate HVAC DR analysis plots (categories A, B, C).

Outputs to outputs/plots/hvac_dr/A/, B/, C/ subfolders.
Run: conda run -n multizone python scripts\plot_hvac_dr_analysis.py
"""

import os
import numpy as np
import pandas as pd
import plotly.graph_objects as go
import plotly.express as px
from plotly.subplots import make_subplots

# ----------------------------
# Config
# ----------------------------
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
HH_CSV = os.path.join(PROJECT_ROOT, "hvac_flexibility_household_dataset_with_qbuilding_attributes.csv")
RESULTS_CSV = os.path.join(PROJECT_ROOT, "outputs", "hvac_flexibility_15min_results.csv")
PLOTS_BASE = os.path.join(PROJECT_ROOT, "outputs", "plots", "hvac_dr")
DT_H = 15.0 / 60.0
DR_START_H = 17.0
DR_END_H = 19.0

COLORS = {"baseline": "#1f77b4", "dr": "#d62728", "outdoor": "#2ca02c",
           "appliance": "#7f7f7f", "dr_window": "orange"}

# ----------------------------
# Load data
# ----------------------------
def load_data():
    hh = pd.read_csv(HH_CSV, low_memory=False)
    res = pd.read_csv(RESULTS_CSV)
    return hh, res


# ============================================================
# A. DR 意愿与行为偏好分析
# ============================================================

def plot_A1_dr_willingness_by_group(hh, outdir):
    """A1: DR 参与意愿分布 — 按 GMM / 收入 / 年龄段 / 房屋类型分组堆叠柱状图"""
    age_bins = [0, 30, 45, 60, 100]
    age_labels = ["18-30", "31-45", "46-60", "60+"]
    hh2 = hh.copy()
    hh2["age_group"] = pd.cut(hh2["age"], bins=age_bins, labels=age_labels)

    groups = {
        "GMM Cluster": "gmm_labels",
        "Income": "Income_category",
        "Age Group": "age_group",
        "House Type": "house_type",
    }
    classes = ["Always", "Sometimes", "Rarely/Never"]
    colors_map = {"Always": "#2ca02c", "Sometimes": "#ff7f0e", "Rarely/Never": "#d62728"}

    fig = make_subplots(
        rows=2, cols=2, subplot_titles=list(groups.keys()),
        vertical_spacing=0.12, horizontal_spacing=0.10,
    )
    for idx, (title, col) in enumerate(groups.items()):
        row, col_pos = divmod(idx, 2)
        r, c = row + 1, col_pos + 1
        ct = pd.crosstab(hh2[col], hh2["heating_dr_willingness_predicted_class"], normalize="index") * 100
        for cls in classes:
            if cls not in ct.columns:
                ct[cls] = 0.0
        x = [str(v) for v in ct.index]
        bottom = np.zeros(len(x))
        for cls in classes:
            fig.add_trace(
                go.Bar(x=x, y=ct[cls].values, name=cls, legendgroup=cls,
                       marker_color=colors_map[cls], showlegend=(idx == 0),
                       base=bottom),
                row=r, col=c,
            )
            bottom += ct[cls].values
        fig.update_yaxes(title_text="%", row=r, col=c, range=[0, 105])

    fig.update_layout(
        title="A1: DR Willingness Distribution by Group", barmode="stack",
        height=700, legend=dict(orientation="h", y=-0.05),
    )
    path = os.path.join(outdir, "A1_dr_willingness_by_group.html")
    fig.write_html(path)
    print(f"  Saved: {path}")


def plot_A2_setpoint_willingness_heatmap(hh, outdir):
    """A2: 分时段设定点调节意愿热力图 — 总体 + 按 GMM 簇"""
    periods = ["morning", "afternoon", "evening", "night"]
    classes = ["Mostly", "Sometime", "Rarely/Never"]

    # Overall
    matrix = []
    for p in periods:
        col = f"set_point_willingness_{p}_predicted_class"
        vc = hh[col].value_counts(normalize=True) * 100
        matrix.append([vc.get(c, 0) for c in classes])
    matrix = np.array(matrix)

    # By GMM
    gmm_matrices = {}
    for g in sorted(hh["gmm_labels"].unique()):
        sub = hh[hh["gmm_labels"] == g]
        m = []
        for p in periods:
            col = f"set_point_willingness_{p}_predicted_class"
            vc = sub[col].value_counts(normalize=True) * 100
            m.append([vc.get(c, 0) for c in classes])
        gmm_matrices[g] = np.array(m)

    fig = make_subplots(
        rows=1, cols=4,
        subplot_titles=["Overall", "GMM 0", "GMM 1", "GMM 2"],
        horizontal_spacing=0.05,
    )
    mats = [matrix, gmm_matrices[0], gmm_matrices[1], gmm_matrices[2]]
    for i, m in enumerate(mats):
        fig.add_trace(
            go.Heatmap(
                z=m, x=classes, y=periods,
                colorscale="RdYlGn", zmin=0, zmax=100,
                text=np.round(m, 1), texttemplate="%{text}%",
                showlegend=False, showscale=(i == 3),
            ),
            row=1, col=i + 1,
        )
    fig.update_yaxes(autorange="reversed")
    fig.update_layout(
        title="A2: Setpoint Adjustment Willingness by Time of Day (% of households)",
        height=350,
    )
    path = os.path.join(outdir, "A2_setpoint_willingness_heatmap.html")
    fig.write_html(path)
    print(f"  Saved: {path}")


def plot_A3_temp_change_distribution(hh, outdir):
    """A3: 温度变化幅度意愿分布 — 总体 + DR 意愿交叉"""
    classes_order = ["0 C / 0 F", "1-2 C / 2-4 F", "3+ C / 5+ F"]
    colors_map = {"0 C / 0 F": "#7f7f7f", "1-2 C / 2-4 F": "#ff7f0e", "3+ C / 5+ F": "#d62728"}

    # Overall pie
    vc = hh["temperature_set_point_change_predicted_class"].value_counts()
    fig = make_subplots(
        rows=1, cols=2,
        subplot_titles=["Overall Distribution", "Cross-tab: DR Willingness x Temp Change"],
        specs=[[{"type": "domain"}, {"type": "domain"}]],
    )
    fig.add_trace(
        go.Pie(labels=[str(v) for v in vc.index], values=vc.values,
               name="Overall", marker=dict(colors=[colors_map.get(str(v), "#999") for v in vc.index])),
        row=1, col=1,
    )
    # Cross: DR Always + 3+°C
    cross = hh.groupby(["heating_dr_willingness_predicted_class", "temperature_set_point_change_predicted_class"]).size().reset_index(name="count")
    fig.add_trace(
        go.Pie(
            labels=[f"{r['heating_dr_willingness_predicted_class']} | {r['temperature_set_point_change_predicted_class']}"
                    for _, r in cross.iterrows()],
            values=cross["count"],
            name="Cross-tab",
        ),
        row=1, col=2,
    )
    fig.update_layout(title="A3: Temperature Setpoint Change Willingness Distribution", height=400)
    path = os.path.join(outdir, "A3_temp_change_distribution.html")
    fig.write_html(path)
    print(f"  Saved: {path}")


def plot_A4_willingness_correlation(hh, outdir):
    """A4: 意愿字段之间的相关性热力图"""
    prob_cols = [
        "heating_dr_willingness_prob_always",
        "heating_dr_willingness_prob_sometimes",
        "heating_dr_willingness_prob_rarely_never",
        "set_point_willingness_morning_prob_mostly",
        "set_point_willingness_afternoon_prob_mostly",
        "set_point_willingness_evening_prob_mostly",
        "set_point_willingness_night_prob_mostly",
        "temperature_set_point_change_prob_0_c__0_f",
        "temperature_set_point_change_prob_1_2_c__2_4_f",
        "temperature_set_point_change_prob_3plus_c__5plus_f",
    ]
    labels = [
        "DR: Always", "DR: Sometimes", "DR: Rarely",
        "SP: Morning Mostly", "SP: Afternoon Mostly", "SP: Evening Mostly", "SP: Night Mostly",
        "ΔT: 0°C", "ΔT: 1-2°C", "ΔT: 3+°C",
    ]
    corr = hh[prob_cols].corr()
    fig = go.Figure(data=go.Heatmap(
        z=corr.values, x=labels, y=labels,
        colorscale="RdBu_r", zmin=-1, zmax=1,
        text=np.round(corr.values, 2), texttemplate="%{text}",
    ))
    fig.update_layout(
        title="A4: Correlation Matrix of DR Willingness Probability Fields",
        height=600, width=700,
    )
    path = os.path.join(outdir, "A4_willingness_correlation.html")
    fig.write_html(path)
    print(f"  Saved: {path}")


# ============================================================
# B. DR 事件效果分析
# ============================================================

def _event_mask(t_h):
    return (t_h >= DR_START_H) & (t_h < DR_END_H)


def plot_B1_aggregate_load(hh, res, outdir):
    """B1: 聚合负载曲线（电/热/非HVAC）— baseline vs DR"""
    agg = res.groupby(["scenario", "t_h"], as_index=False).agg(
        hvac_elec_w=("hvac_electricity_w", "sum"),
        hvac_fuel_w=("hvac_fuel_w", "sum"),
        heat_demand_w=("heat_demand_w", "sum"),
        appliance_w=("appliance_w", "sum"),
        t_in_C=("t_in_C", "mean"),
    )
    non_hvac = res[res["scenario"] == "baseline"].groupby("t_h")["appliance_w"].sum().reset_index()

    fig = make_subplots(
        rows=3, cols=1, shared_xaxes=True, vertical_spacing=0.08,
        subplot_titles=(
            "Aggregate Electricity Load: HVAC + Non-HVAC Appliances",
            "Aggregate Thermal Demand (all carriers)",
            "Mean Indoor Temperature",
        ),
    )
    base = agg[agg["scenario"] == "baseline"]
    drd = agg[agg["scenario"] == "dr"]

    # Row 1: electricity
    fig.add_trace(go.Scatter(x=non_hvac["t_h"], y=non_hvac["appliance_w"] / 1000,
                              name="Non-HVAC Appliances (kW)", line=dict(color=COLORS["appliance"], dash="dot")),
                  row=1, col=1)
    fig.add_trace(go.Scatter(x=base["t_h"], y=base["hvac_elec_w"] / 1000,
                              name="HVAC Electricity Baseline (kW)", line=dict(color=COLORS["baseline"])),
                  row=1, col=1)
    fig.add_trace(go.Scatter(x=drd["t_h"], y=drd["hvac_elec_w"] / 1000,
                              name="HVAC Electricity DR (kW)", line=dict(color=COLORS["dr"])),
                  row=1, col=1)
    # Row 2: thermal
    fig.add_trace(go.Scatter(x=base["t_h"], y=base["heat_demand_w"] / 1000,
                              name="Thermal Demand Baseline (kW_th)", line=dict(color=COLORS["baseline"]), showlegend=False),
                  row=2, col=1)
    fig.add_trace(go.Scatter(x=drd["t_h"], y=drd["heat_demand_w"] / 1000,
                              name="Thermal Demand DR (kW_th)", line=dict(color=COLORS["dr"]), showlegend=False),
                  row=2, col=1)
    # Row 3: temperature
    fig.add_trace(go.Scatter(x=base["t_h"], y=base["t_in_C"],
                              name="T_in baseline (°C)", line=dict(color=COLORS["baseline"]), showlegend=False),
                  row=3, col=1)
    fig.add_trace(go.Scatter(x=drd["t_h"], y=drd["t_in_C"],
                              name="T_in DR (°C)", line=dict(color=COLORS["dr"]), showlegend=False),
                  row=3, col=1)
    fig.add_trace(go.Scatter(x=base["t_h"], y=base["t_in_C"] * 0 + res.groupby("t_h")["t_out_C"].first().values,
                              name="T_out (°C)", line=dict(color=COLORS["outdoor"], dash="dash"), showlegend=False),
                  row=3, col=1)

    for r in (1, 2, 3):
        fig.add_vrect(x0=DR_START_H, x1=DR_END_H, fillcolor=COLORS["dr_window"],
                       opacity=0.12, line_width=0, row=r, col=1)
    fig.update_xaxes(title_text="Hour of Day", row=3, col=1)
    fig.update_yaxes(title_text="kW", row=1, col=1)
    fig.update_yaxes(title_text="kW_th", row=2, col=1)
    fig.update_yaxes(title_text="°C", row=3, col=1)
    fig.update_layout(
        title="B1: Aggregate Load Profiles — Winter Day Jan 31, DR Event 17:00-19:00",
        height=900, legend=dict(orientation="h", y=-0.06),
    )
    path = os.path.join(outdir, "B1_aggregate_load.html")
    fig.write_html(path)
    print(f"  Saved: {path}")


def plot_B2_peak_reduction_waterfall(hh, res, outdir):
    """B2: 削峰效果瀑布图"""
    ev = res[_event_mask(res["t_h"])]
    base_total = ev[ev["scenario"] == "baseline"]["heat_demand_w"].sum() * DT_H / 1000  # kWh_th
    dr_total = ev[ev["scenario"] == "dr"]["heat_demand_w"].sum() * DT_H / 1000
    reduction = base_total - dr_total

    # Post-event rebound
    post = res[(res["t_h"] >= DR_END_H) & (res["t_h"] < DR_END_H + 2)]
    base_post = post[post["scenario"] == "baseline"]["heat_demand_w"].sum() * DT_H / 1000
    dr_post = post[post["scenario"] == "dr"]["heat_demand_w"].sum() * DT_H / 1000
    rebound = dr_post - base_post
    net = reduction - rebound

    labels = ["Baseline Event Window", "DR Reduction", "Rebound Compensation", "Net Reduction"]
    values = [base_total, -reduction, rebound, -net]
    measures = ["absolute", "relative", "relative", "total"]

    fig = go.Figure(go.Waterfall(
        x=labels, y=values, measure=measures,
        connector=dict(line=dict(color="#999")),
        increasing=dict(marker=dict(color="#d62728")),
        decreasing=dict(marker=dict(color="#2ca02c")),
        totals=dict(marker=dict(color="#1f77b4")),
    ))
    fig.update_layout(
        title=f"B2: Peak Reduction Waterfall (kWh_th) — Event Window {DR_START_H:.0f}:00-{DR_END_H:.0f}:00 + 2h Rebound",
        yaxis_title="kWh_th", height=450,
    )
    path = os.path.join(outdir, "B2_peak_reduction_waterfall.html")
    fig.write_html(path)
    print(f"  Saved: {path}")


def plot_B3_by_carrier(hh, res, outdir):
    """B3: 分载能类型的 DR 效果"""
    # Merge carrier info
    hh_carrier = hh.set_index("household_id")["energy_source_space_heating"]
    res2 = res.copy()
    res2["carrier"] = res2["household_id"].map(hh_carrier).fillna("Unknown")

    carriers = ["Electricity", "Heat pumps", "Gas", "Heating Oil", "District heating"]
    fig = make_subplots(
        rows=len(carriers), cols=1, shared_xaxes=True,
        vertical_spacing=0.04,
        subplot_titles=[f"{c} (n={res2[res2.carrier==c].household_id.nunique()} hh)" for c in carriers],
    )
    for i, carrier in enumerate(carriers):
        sub = res2[res2["carrier"] == carrier]
        for sc, color in [("baseline", COLORS["baseline"]), ("dr", COLORS["dr"])]:
            s = sub[sub["scenario"] == sc].groupby("t_h")["heat_demand_w"].sum() / 1000
            fig.add_trace(
                go.Scatter(x=s.index, y=s.values, name=f"{carrier} {sc}",
                           line=dict(color=color, dash=None if sc == "baseline" else "dash"),
                           showlegend=(i == 0)),
                row=i + 1, col=1,
            )
        fig.add_vrect(x0=DR_START_H, x1=DR_END_H, fillcolor=COLORS["dr_window"],
                       opacity=0.12, line_width=0, row=i + 1, col=1)
        fig.update_yaxes(title_text="kW_th", row=i + 1, col=1)

    fig.update_xaxes(title_text="Hour of Day", row=len(carriers), col=1)
    fig.update_layout(
        title="B3: Thermal Demand by Energy Carrier — Baseline (solid) vs DR (dashed)",
        height=200 * len(carriers) + 100,
    )
    path = os.path.join(outdir, "B3_by_carrier.html")
    fig.write_html(path)
    print(f"  Saved: {path}")


def plot_B4_temperature_fan(hh, res, outdir):
    """B4: 室内温度轨迹扇形图（均值 + 10/90 分位带）"""
    fig = go.Figure()
    for sc, color in [("baseline", COLORS["baseline"]), ("dr", COLORS["dr"])]:
        sub = res[res["scenario"] == sc]
        stats = sub.groupby("t_h")["t_in_C"].agg(["mean", lambda x: x.quantile(0.10), lambda x: x.quantile(0.90)])
        stats.columns = ["mean", "p10", "p90"]
        # Band
        fig.add_trace(go.Scatter(
            x=list(stats.index) + list(stats.index[::-1]),
            y=list(stats["p90"]) + list(stats["p10"][::-1]),
            fill="toself", fillcolor=color, opacity=0.15,
            line=dict(width=0), name=f"{sc} 10-90%", showlegend=True,
        ))
        fig.add_trace(go.Scatter(
            x=stats.index, y=stats["mean"], line=dict(color=color, width=2),
            name=f"{sc} Mean", showlegend=True,
        ))

    # Outdoor
    tout = res.groupby("t_h")["t_out_C"].first()
    fig.add_trace(go.Scatter(x=tout.index, y=tout.values, name="T_out",
                              line=dict(color=COLORS["outdoor"], dash="dash")))
    fig.add_vrect(x0=DR_START_H, x1=DR_END_H, fillcolor=COLORS["dr_window"],
                   opacity=0.12, line_width=0)
    fig.update_layout(
        title="B4: Indoor Temperature Trajectory Fan Chart (Mean + 10/90 Percentile Band)",
        xaxis_title="Hour of Day", yaxis_title="°C", height=500,
    )
    path = os.path.join(outdir, "B4_temperature_fan.html")
    fig.write_html(path)
    print(f"  Saved: {path}")


def plot_B5_rebound(hh, res, outdir):
    """B5: 反弹曲线 — 19:00–23:00 DR/baseline 比值"""
    post = res[(res["t_h"] >= DR_END_H) & (res["t_h"] < 23.0)]
    pivot = post.groupby(["t_h", "scenario"])["heat_demand_w"].sum().unstack("scenario")
    pivot["ratio"] = pivot["dr"] / pivot["baseline"]

    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.10,
                        subplot_titles=("Thermal Demand: Baseline vs DR (kW_th)", "DR / Baseline Ratio"))
    fig.add_trace(go.Scatter(x=pivot.index, y=pivot["baseline"] / 1000,
                              name="Baseline", line=dict(color=COLORS["baseline"])), row=1, col=1)
    fig.add_trace(go.Scatter(x=pivot.index, y=pivot["dr"] / 1000,
                              name="DR", line=dict(color=COLORS["dr"])), row=1, col=1)
    fig.add_trace(go.Scatter(x=pivot.index, y=pivot["ratio"],
                              name="Rebound ratio", line=dict(color="#9467bd")), row=2, col=1)
    fig.add_hline(y=1.0, line_dash="dash", line_color="gray", row=2, col=1)
    fig.update_xaxes(title_text="Hour of Day", row=2, col=1)
    fig.update_yaxes(title_text="kW_th", row=1, col=1)
    fig.update_yaxes(title_text="Ratio", row=2, col=1)
    fig.update_layout(title="B5: Post-Event Rebound Curve (19:00-23:00)", height=600)
    path = os.path.join(outdir, "B5_rebound.html")
    fig.write_html(path)
    print(f"  Saved: {path}")


# ============================================================
# C. 异质性分析
# ============================================================

def _compute_per_hh_dr_stats(hh, res):
    """Compute per-household DR statistics."""
    ev = res[_event_mask(res["t_h"])]
    pivot = ev.pivot_table(index="household_id", columns="scenario", values="heat_demand_w", aggfunc="sum")
    pivot["reduction_w"] = pivot.get("baseline", 0) - pivot.get("dr", 0)
    pivot["reduction_kWh"] = pivot["reduction_w"] * DT_H / 1000

    # Min indoor temp during event (DR scenario)
    dr_ev = ev[ev["scenario"] == "dr"]
    min_t = dr_ev.groupby("household_id")["t_in_C"].min()
    pivot["min_t_in_dr"] = min_t

    # Merge with household attributes
    stats = pivot.reset_index().merge(hh, on="household_id", how="left")
    return stats


def plot_C1_response_rate_by_group(hh, res, outdir):
    """C1: 响应率分层对比"""
    stats = _compute_per_hh_dr_stats(hh, res)
    stats["is_responder"] = stats["reduction_kWh"] > 0.01  # threshold for actual reduction

    groups = {
        "GMM Cluster": "gmm_labels",
        "Income": "Income_category",
        "House Type": "house_type",
        "Heating Control": "Heating_control",
        "Building Age": "building_age_band",
        "Energy Source": "energy_source_space_heating",
    }
    rates = []
    for title, col in groups.items():
        g = stats.groupby(col)["is_responder"].agg(["mean", "count"]).reset_index()
        g["group"] = title
        g["label"] = g[col].astype(str)
        rates.append(g[["group", "label", "mean", "count"]])
    df_rates = pd.concat(rates, ignore_index=True)
    df_rates["mean"] *= 100

    fig = px.bar(
        df_rates, x="label", y="mean", color="group",
        facet_col="group", facet_col_wrap=3,
        labels={"mean": "DR Actual Response Rate (%)", "label": ""},
        title="C1: DR Actual Response Rate by Group",
    )
    fig.update_layout(height=600, showlegend=False)
    fig.for_each_annotation(lambda a: a.update(text=a.text.split("=")[-1]))
    path = os.path.join(outdir, "C1_response_rate_by_group.html")
    fig.write_html(path)
    print(f"  Saved: {path}")


def plot_C2_reduction_distribution(hh, res, outdir):
    """C2: 单户削减量分布 — 按建筑年代/面积段"""
    stats = _compute_per_hh_dr_stats(hh, res)
    stats = stats[stats["reduction_kWh"] > 0.01].copy()  # only responders

    # Dwelling area estimate
    stats["dwell_area"] = stats["floor_area_m2"].fillna(stats["rooms"] * 30).fillna(150)
    stats["area_band"] = pd.cut(stats["dwell_area"], bins=[0, 80, 120, 200, 500],
                                 labels=["<80 m²", "80-120 m²", "120-200 m²", "200+ m²"])

    fig = make_subplots(rows=1, cols=2, subplot_titles=("By Building Age", "By Dwelling Area"),
                        horizontal_spacing=0.08)
    # By building age
    for i, period in enumerate(sorted(stats["building_age_band"].dropna().unique())):
        sub = stats[stats["building_age_band"] == period]
        fig.add_trace(go.Violin(y=sub["reduction_kWh"], name=str(period),
                                 box_visible=True, meanline_visible=True,
                                 showlegend=False), row=1, col=1)
    # By area band
    for i, band in enumerate(["<80 m²", "80-120 m²", "120-200 m²", "200+ m²"]):
        sub = stats[stats["area_band"] == band]
        if len(sub) > 0:
            fig.add_trace(go.Violin(y=sub["reduction_kWh"], name=band,
                                     box_visible=True, meanline_visible=True,
                                     showlegend=False), row=1, col=2)
    fig.update_yaxes(title_text="Event Window Reduction (kWh_th)", row=1, col=1)
    fig.update_yaxes(title_text="Reduction (kWh_th)", row=1, col=2)
    fig.update_layout(title="C2: Per-Household Reduction Distribution (DR Responders Only)", height=450)
    path = os.path.join(outdir, "C2_reduction_distribution.html")
    fig.write_html(path)
    print(f"  Saved: {path}")


def plot_C3_reduction_vs_deltaT(hh, res, outdir):
    """C3: 削减量 vs 设定点偏移散点图"""
    stats = _compute_per_hh_dr_stats(hh, res)
    stats = stats[stats["reduction_kWh"] > 0.01].copy()

    # Estimate delta_T from setpoint difference during event
    ev = res[_event_mask(res["t_h"])]
    sp_diff = ev.pivot_table(index="household_id", columns="scenario", values="setpoint_C", aggfunc="mean")
    sp_diff["delta_T"] = sp_diff.get("baseline", 0) - sp_diff.get("dr", 0)
    stats = stats.merge(sp_diff[["delta_T"]].reset_index(), on="household_id", how="left")

    # Thermal capacity band
    stats["C_kWh_K"] = stats["qb_thermal_specific_capacity_Wh_m2_K"].fillna(90) * stats["floor_area_m2"].fillna(stats["rooms"] * 30).fillna(150) / 1000
    stats["C_band"] = pd.cut(stats["C_kWh_K"], bins=[0, 5, 15, 100],
                              labels=["Low C", "Medium C", "High C"])

    fig = px.scatter(
        stats, x="delta_T", y="reduction_kWh", color="C_band",
        labels={"delta_T": "Setpoint Offset ΔT (°C)", "reduction_kWh": "Event Window Reduction (kWh_th)",
                "C_band": "Thermal Capacity"},
        title="C3: Reduction vs Setpoint Offset (color = Building Thermal Capacity)",
    )
    # Manual OLS trendline
    valid = stats.dropna(subset=["delta_T", "reduction_kWh"])
    if len(valid) > 2:
        z = np.polyfit(valid["delta_T"], valid["reduction_kWh"], 1)
        x_line = np.linspace(valid["delta_T"].min(), valid["delta_T"].max(), 50)
        fig.add_trace(go.Scatter(x=x_line, y=np.polyval(z, x_line),
                                  mode="lines", name=f"OLS: y={z[0]:.2f}x+{z[1]:.2f}",
                                  line=dict(color="black", dash="dash")))
    fig.update_layout(height=500)
    path = os.path.join(outdir, "C3_reduction_vs_deltaT.html")
    fig.write_html(path)
    print(f"  Saved: {path}")


def plot_C4_comfort_cost(hh, res, outdir):
    """C4: 舒适度代价评估 — DR 执行户事件窗口最低室内温度分布"""
    stats = _compute_per_hh_dr_stats(hh, res)
    responders = stats[stats["reduction_kWh"] > 0.01].copy()
    non_responders = stats[stats["reduction_kWh"] <= 0.01].copy()

    fig = go.Figure()
    fig.add_trace(go.Histogram(
        x=responders["min_t_in_dr"], name=f"DR Responders (n={len(responders)})",
        marker_color=COLORS["dr"], opacity=0.7, nbinsx=30,
    ))
    fig.add_trace(go.Histogram(
        x=non_responders["min_t_in_dr"], name=f"Non-Responders (n={len(non_responders)})",
        marker_color=COLORS["baseline"], opacity=0.5, nbinsx=30,
    ))
    fig.add_vline(x=18.0, line_dash="dash", line_color="red", annotation_text="18°C Comfort Threshold")
    fig.add_vline(x=20.0, line_dash="dot", line_color="gray", annotation_text="20°C Setpoint Baseline")
    fig.update_layout(
        title="C4: Minimum Indoor Temperature During DR Event",
        xaxis_title="Minimum Indoor Temperature (°C)", yaxis_title="Household Count",
        barmode="overlay", height=450,
    )
    # Add CDF
    fig2 = go.Figure()
    for label, sub, color in [("DR Responders", responders, COLORS["dr"]),
                               ("Non-Responders", non_responders, COLORS["baseline"])]:
        sorted_t = np.sort(sub["min_t_in_dr"].dropna())
        cdf = np.arange(1, len(sorted_t) + 1) / len(sorted_t)
        fig2.add_trace(go.Scatter(x=sorted_t, y=cdf, name=label, line=dict(color=color)))
    fig2.add_vline(x=18.0, line_dash="dash", line_color="red", annotation_text="18°C")
    fig2.update_layout(
        title="C4b: Minimum Indoor Temperature CDF",
        xaxis_title="Minimum Indoor Temperature (°C)", yaxis_title="Cumulative Probability",
        height=400,
    )
    path1 = os.path.join(outdir, "C4_comfort_cost_histogram.html")
    path2 = os.path.join(outdir, "C4b_comfort_cost_cdf.html")
    fig.write_html(path1)
    fig2.write_html(path2)
    print(f"  Saved: {path1}")
    print(f"  Saved: {path2}")


# ============================================================
# Main
# ============================================================
def main():
    print("Loading data...")
    hh, res = load_data()
    print(f"  Households: {len(hh)}, Results: {len(res):,} rows")

    dirs = {
        "A": os.path.join(PLOTS_BASE, "A_willingness"),
        "B": os.path.join(PLOTS_BASE, "B_effect"),
        "C": os.path.join(PLOTS_BASE, "C_heterogeneity"),
    }
    for d in dirs.values():
        os.makedirs(d, exist_ok=True)

    print("\n=== A. DR Willingness & Behavioral Preferences ===")
    plot_A1_dr_willingness_by_group(hh, dirs["A"])
    plot_A2_setpoint_willingness_heatmap(hh, dirs["A"])
    plot_A3_temp_change_distribution(hh, dirs["A"])
    plot_A4_willingness_correlation(hh, dirs["A"])

    print("\n=== B. DR Event Effects ===")
    plot_B1_aggregate_load(hh, res, dirs["B"])
    plot_B2_peak_reduction_waterfall(hh, res, dirs["B"])
    plot_B3_by_carrier(hh, res, dirs["B"])
    plot_B4_temperature_fan(hh, res, dirs["B"])
    plot_B5_rebound(hh, res, dirs["B"])

    print("\n=== C. Heterogeneity Analysis ===")
    plot_C1_response_rate_by_group(hh, res, dirs["C"])
    plot_C2_reduction_distribution(hh, res, dirs["C"])
    plot_C3_reduction_vs_deltaT(hh, res, dirs["C"])
    plot_C4_comfort_cost(hh, res, dirs["C"])

    print(f"\nAll plots saved to: {PLOTS_BASE}")


if __name__ == "__main__":
    main()
