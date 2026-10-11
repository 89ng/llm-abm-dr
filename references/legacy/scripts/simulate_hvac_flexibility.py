"""Simulate HVAC flexibility for the hvac_flexibility households at 15-min resolution.

Combines:
  - hvac_flexibility_15min_dataset.csv       (occupancy / sleeping / appliance loads, non-HVAC)
  - hvac_flexibility_household_dataset_with_qbuilding_attributes.csv  (RC thermal params, DR willingness)
  - EPW weather (cold winter day)

Scenarios:
  - baseline : standard setpoint schedule (occupied / setback when away)
  - dr       : stochastic DR event during evening peak; participation sampled from
               heating_dr_willingness probabilities, setpoint reduction sampled from
               temperature_set_point_change probabilities, gated by the time-of-day
               set_point_willingness class.

Outputs:
  - outputs/hvac_flexibility_15min_results.csv   (per household per timestep, both scenarios)
  - outputs/plots/hvac_flexibility_dr.html        (aggregate comparison plots)
"""

import os
import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

# ----------------------------
# Config
# ----------------------------
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
BEHAVIOR_CSV = os.path.join(PROJECT_ROOT, "hvac_flexibility_15min_dataset.csv")
HOUSEHOLD_CSV = os.path.join(
    PROJECT_ROOT, "hvac_flexibility_household_dataset_with_qbuilding_attributes.csv"
)
WEATHER_EPW = os.path.join(
    PROJECT_ROOT,
    "CHE_VD_Lausanne.Intl.AP.067100_TMYx",
    "CHE_VD_Lausanne.Intl.AP.067100_TMYx.epw",
)
OUTPUT_DIR = os.path.join(PROJECT_ROOT, "outputs")
PLOTS_DIR = os.path.join(OUTPUT_DIR, "plots")
RESULTS_CSV = os.path.join(OUTPUT_DIR, "hvac_flexibility_15min_results.csv")
PLOT_HTML = os.path.join(PLOTS_DIR, "hvac_flexibility_dr.html")

SIM_MONTH = 1
SIM_DAY = 31  # coldest January day in the TMY (mean -4.8 C)
DT_MIN = 15
DT_H = DT_MIN / 60.0
N_STEPS = 24 * 60 // DT_MIN

# DR event window (evening peak, hours of day)
DR_START_H = 17.0
DR_END_H = 19.0

RANDOM_SEED = 42

# People metabolic heat gains (W per person), consistent with simulate_energy.py
PEOPLE_W_AWAKE = 90.0
PEOPLE_W_SLEEPING = 70.0
APPLIANCE_HEAT_FRAC = 0.9


# ----------------------------
# Weather
# ----------------------------
def load_weather_day(epw_path: str, month: int, day: int) -> pd.DataFrame:
    """Return 15-min interpolated weather (temp_out_C, ghi_W_m2) for one EPW day."""
    df = pd.read_csv(epw_path, skiprows=8, header=None, usecols=[1, 2, 3, 6, 13])
    df.columns = ["month", "day", "hour", "temp_out_C", "ghi_Wh_m2"]
    df = df[(df["month"] == month) & (df["day"] == day)].copy()
    df["hour0"] = (df["hour"].astype(int) - 1).clip(0, 23)
    df = df.sort_values("hour0").reset_index(drop=True)
    # hourly values refer to the interval ending at `hour`; treat hour0 as the hour start
    hours = df["hour0"].astype(float).to_numpy()
    temp = df["temp_out_C"].astype(float).to_numpy()
    ghi = df["ghi_Wh_m2"].astype(float).clip(0.0).to_numpy()  # avg W/m2 over the hour
    t_new = np.arange(N_STEPS) * DT_H
    temp_15 = np.interp(t_new, hours, temp)
    ghi_15 = np.interp(t_new, hours, ghi)
    return pd.DataFrame({"t_h": t_new, "temp_out_C": temp_15, "ghi_W_m2": ghi_15})


# ----------------------------
# Household RC model
# ----------------------------
class HouseholdRC:
    """1R1C RC thermal model with stochastic DR setpoint control."""

    def __init__(self, row: pd.Series, rng: np.random.Generator):
        self.hh_id = int(row.name)
        self.n_members = max(1, int(row.get("Total_number_members") or 1))

        bld_area = self._f(row.get("qb_area_era_m2"), 100.0)
        # qbuilding area is the whole building ERA; the household occupies one dwelling.
        # Use the survey-reported dwelling floor area when available, else estimate from
        # rooms (~30 m2/room), else fall back to the building area capped at 150 m2.
        surv_area = self._f(row.get("floor_area_m2"), np.nan)
        rooms = self._f(row.get("rooms"), np.nan)
        if np.isfinite(surv_area) and surv_area >= 10.0:
            area = surv_area
        elif np.isfinite(rooms) and rooms >= 1.0:
            area = rooms * 30.0
        else:
            area = min(bld_area, 150.0)
        scale = min(1.0, area / bld_area) if bld_area > 0 else 1.0
        self.dwell_area_m2 = area

        c_spec = self._f(row.get("qb_thermal_specific_capacity_Wh_m2_K"), 90.0)
        u_sig = self._f(row.get("qb_thermal_transmittance_signature_kW_m2_K"), 0.0020)
        self.C_Wh_K = max(1000.0, c_spec * area)
        self.UA_W_K = max(50.0, u_sig * 1000.0 * area)
        self.solar_gain_m2 = self._f(row.get("qb_solar_gain_factor_signature_m2"), 0.0) * scale
        self.t_in_0 = self._f(row.get("qb_temperature_interior_C"), 20.0)
        self.t_heat_enable_C = self._f(row.get("qb_temperature_threshold_heating_C"), 15.5)
        self.p_heat_max_W = self._f(row.get("qb_power_heating_signature_kW"), np.nan)
        if np.isfinite(self.p_heat_max_W):
            self.p_heat_max_W *= 1000.0 * scale
        else:
            self.p_heat_max_W = None

        # Heating supply
        sys_h = str(row.get("qb_system_heating") or "").strip().lower()
        src_h = str(row.get("qb_source_heating") or "").strip().lower()
        if "heat pump" in sys_h:
            self.carrier, self.eff_type = "electricity", "cop"
        elif "electric" in sys_h:
            self.carrier, self.eff_type = "electricity", "eta"
            self.eta = 1.0
        elif "heat exchanger" in sys_h or "district" in sys_h or "dhn" in sys_h:
            self.carrier, self.eff_type, self.eta = "district", "eta", 0.95
        elif "boiler" in sys_h or "gas" in src_h or "oil" in src_h:
            if "gas" in src_h:
                self.carrier = "gas"
            elif "oil" in src_h:
                self.carrier = "oil"
            elif "district" in src_h or "dhn" in src_h:
                self.carrier = "district"
            else:
                self.carrier = "fuel"
            self.eff_type, self.eta = "eta", 0.90
        else:
            self.carrier, self.eff_type, self.eta = "electricity", "eta", 1.0

        # Setpoint schedule
        ctrl = str(row.get("Heating_control") or "").strip().lower()
        self.setback = 0.8 if "collective" in ctrl else 2.0
        self.t_set_home = self.t_in_0

        # --- Stochastic DR characterisation (sampled once per household) ---
        self.dr_participates = rng.random() < self._dr_participation_prob(row)
        self.dr_delta_C = self._sample_setpoint_delta(row, rng)
        self.dr_evening_ok = self._evening_willingness_ok(row, rng)

    @staticmethod
    def _f(v, default):
        try:
            v = float(v)
            return v if np.isfinite(v) else default
        except Exception:
            return default

    @staticmethod
    def _dr_participation_prob(row) -> float:
        """Probability of joining a DR event: Always=1, Sometimes=0.5, Rarely=0."""
        pa = HouseholdRC._f(row.get("heating_dr_willingness_prob_always"), np.nan)
        ps = HouseholdRC._f(row.get("heating_dr_willingness_prob_sometimes"), np.nan)
        if not np.isfinite(pa) or not np.isfinite(ps):
            cls = str(row.get("heating_dr_willingness_predicted_class") or "")
            return {"Always": 1.0, "Sometimes": 0.5}.get(cls, 0.0)
        return min(1.0, pa + 0.5 * ps)

    @staticmethod
    def _sample_setpoint_delta(row, rng) -> float:
        """Sample setpoint change magnitude (C) from the 3-class probabilities."""
        p0 = HouseholdRC._f(row.get("temperature_set_point_change_prob_0_c__0_f"), np.nan)
        p12 = HouseholdRC._f(row.get("temperature_set_point_change_prob_1_2_c__2_4_f"), np.nan)
        p3 = HouseholdRC._f(row.get("temperature_set_point_change_prob_3plus_c__5plus_f"), np.nan)
        if not (np.isfinite(p0) and np.isfinite(p12) and np.isfinite(p3)):
            cls = str(row.get("temperature_set_point_change_predicted_class") or "")
            if cls.startswith("3"):
                return float(rng.uniform(3.0, 4.0))
            if cls.startswith("1"):
                return float(rng.uniform(1.0, 2.0))
            return 0.0
        probs = np.array([max(p0, 0.0), max(p12, 0.0), max(p3, 0.0)])
        probs = probs / probs.sum() if probs.sum() > 0 else np.array([1.0, 0.0, 0.0])
        k = rng.choice(3, p=probs)
        if k == 0:
            return 0.0
        if k == 1:
            return float(rng.uniform(1.0, 2.0))
        return float(rng.uniform(3.0, 4.0))

    @staticmethod
    def _evening_willingness_ok(row, rng) -> bool:
        """Whether the household accepts evening setpoint changes (gating factor)."""
        cls = str(row.get("set_point_willingness_evening_predicted_class") or "")
        if cls == "Mostly":
            return True
        if cls == "Sometime":
            return bool(rng.random() < 0.5)
        return False

    def heat_pump_cop(self, t_out_C: float) -> float:
        return float(np.clip(3.5 + 0.06 * (t_out_C - 7.0), 1.8, 4.5))

    def simulate(
        self,
        behavior: pd.DataFrame,
        weather: pd.DataFrame,
        dr: bool,
    ) -> pd.DataFrame:
        """Simulate one day; returns per-timestep dict of results."""
        t_in = self.t_in_0
        t_out = weather["temp_out_C"].to_numpy()
        ghi = weather["ghi_W_m2"].to_numpy()
        t_h = weather["t_h"].to_numpy()
        occ = behavior["occupancy"].to_numpy()
        slp = behavior["sleeping"].to_numpy()
        appl_w = behavior["total_kw"].to_numpy() * 1000.0

        dr_mask = (t_h >= DR_START_H) & (t_h < DR_END_H)
        apply_dr = dr and self.dr_participates and self.dr_evening_ok and self.dr_delta_C > 0.0

        rec_t_in = np.empty(N_STEPS)
        rec_heat_w = np.empty(N_STEPS)
        rec_elec_w = np.empty(N_STEPS)
        rec_fuel_w = np.empty(N_STEPS)
        rec_set = np.empty(N_STEPS)

        for i in range(N_STEPS):
            is_home = occ[i] >= 0.5
            people_w = (self.n_members if is_home else 0) * (
                PEOPLE_W_SLEEPING if slp[i] >= 0.5 else PEOPLE_W_AWAKE
            )
            q_int = appl_w[i] * APPLIANCE_HEAT_FRAC + people_w
            q_sol = ghi[i] * self.solar_gain_m2

            t_set = self.t_set_home if is_home else (self.t_set_home - self.setback)
            if apply_dr and dr_mask[i]:
                t_set = max(10.0, t_set - self.dr_delta_C)
            rec_set[i] = t_set

            p_env = self.UA_W_K * (t_out[i] - t_in)
            t_free = t_in + ((p_env + q_int + q_sol) * DT_H) / self.C_Wh_K

            heat_w = 0.0
            if t_out[i] <= self.t_heat_enable_C and t_free < t_set:
                heat_w = ((t_set - t_in) * self.C_Wh_K / DT_H) - (p_env + q_int + q_sol)
                heat_w = max(0.0, heat_w)
                if self.p_heat_max_W is not None:
                    heat_w = min(self.p_heat_max_W, heat_w)

            t_in = t_in + ((p_env + q_int + q_sol + heat_w) * DT_H) / self.C_Wh_K

            elec_w = 0.0
            fuel_w = 0.0
            if heat_w > 0.0:
                if self.carrier == "electricity" and self.eff_type == "cop":
                    elec_w = heat_w / self.heat_pump_cop(t_out[i])
                elif self.carrier == "electricity":
                    elec_w = heat_w / max(0.01, self.eta)
                else:
                    fuel_w = heat_w / max(0.01, self.eta)

            rec_t_in[i] = t_in
            rec_heat_w[i] = heat_w
            rec_elec_w[i] = elec_w
            rec_fuel_w[i] = fuel_w

        return pd.DataFrame(
            {
                "t_h": t_h,
                "t_in_C": rec_t_in,
                "t_out_C": t_out,
                "setpoint_C": rec_set,
                "occupancy": occ,
                "appliance_w": appl_w,
                "heat_demand_w": rec_heat_w,
                "hvac_electricity_w": rec_elec_w,
                "hvac_fuel_w": rec_fuel_w,
            }
        )


# ----------------------------
# Plot
# ----------------------------
def build_plot(df: pd.DataFrame, weather: pd.DataFrame) -> go.Figure:
    agg = df.groupby(["scenario", "t_h"], as_index=False).agg(
        hvac_electricity_w=("hvac_electricity_w", "sum"),
        hvac_fuel_w=("hvac_fuel_w", "sum"),
        heat_demand_w=("heat_demand_w", "sum"),
        appliance_w=("appliance_w", "mean"),
        t_in_C=("t_in_C", "mean"),
    )
    non_hvac = (
        df[df["scenario"] == "baseline"].groupby("t_h")["appliance_w"].sum().reset_index()
    )

    fig = make_subplots(
        rows=3,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.07,
        subplot_titles=(
            "Aggregate electrical load: HVAC baseline vs DR + non-HVAC appliance load",
            "Aggregate HVAC thermal demand (all carriers)",
            "Mean indoor temperature",
        ),
    )

    base = agg[agg["scenario"] == "baseline"]
    drd = agg[agg["scenario"] == "dr"]

    fig.add_trace(
        go.Scatter(x=non_hvac["t_h"], y=non_hvac["appliance_w"] / 1000.0,
                   name="Non-HVAC appliances (kW)", line=dict(color="#7f7f7f", dash="dot")),
        row=1, col=1,
    )
    fig.add_trace(
        go.Scatter(x=base["t_h"], y=base["hvac_electricity_w"] / 1000.0,
                   name="HVAC electricity baseline (kW)", line=dict(color="#1f77b4")),
        row=1, col=1,
    )
    fig.add_trace(
        go.Scatter(x=drd["t_h"], y=drd["hvac_electricity_w"] / 1000.0,
                   name="HVAC electricity DR (kW)", line=dict(color="#d62728")),
        row=1, col=1,
    )
    fig.add_trace(
        go.Scatter(x=base["t_h"], y=base["heat_demand_w"] / 1000.0,
                   name="Thermal demand baseline (kW_th)", line=dict(color="#1f77b4"), showlegend=False),
        row=2, col=1,
    )
    fig.add_trace(
        go.Scatter(x=drd["t_h"], y=drd["heat_demand_w"] / 1000.0,
                   name="Thermal demand DR (kW_th)", line=dict(color="#d62728"), showlegend=False),
        row=2, col=1,
    )
    fig.add_trace(
        go.Scatter(x=base["t_h"], y=base["t_in_C"],
                   name="T_in baseline (°C)", line=dict(color="#1f77b4"), showlegend=False),
        row=3, col=1,
    )
    fig.add_trace(
        go.Scatter(x=drd["t_h"], y=drd["t_in_C"],
                   name="T_in DR (°C)", line=dict(color="#d62728"), showlegend=False),
        row=3, col=1,
    )
    fig.add_trace(
        go.Scatter(x=weather["t_h"], y=weather["temp_out_C"],
                   name="T_out (°C)", line=dict(color="#2ca02c", dash="dash"), showlegend=False),
        row=3, col=1,
    )

    for fig_row in (1, 2, 3):
        fig.add_vrect(
            x0=DR_START_H, x1=DR_END_H,
            fillcolor="orange", opacity=0.15, line_width=0,
            row=fig_row, col=1,
        )

    fig.update_xaxes(title_text="Hour of day", row=3, col=1)
    fig.update_yaxes(title_text="kW", row=1, col=1)
    fig.update_yaxes(title_text="kW_th", row=2, col=1)
    fig.update_yaxes(title_text="°C", row=3, col=1)
    fig.update_layout(
        title=f"HVAC flexibility simulation — winter day {SIM_DAY:02d}/{SIM_MONTH:02d}, "
              f"DR event {DR_START_H:.0f}:00–{DR_END_H:.0f}:00",
        height=1000,
        legend=dict(orientation="h", yanchor="top", y=-0.08, x=0.5, xanchor="center"),
    )
    return fig


# ----------------------------
# Main
# ----------------------------
def main():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    os.makedirs(PLOTS_DIR, exist_ok=True)

    print("Loading household + qbuilding attributes...")
    hh = pd.read_csv(HOUSEHOLD_CSV, low_memory=False)
    hh = hh.set_index("household_id")

    print("Loading 15-min behavior dataset (this may take a moment)...")
    usecols = ["household_id", "hour", "time", "occupancy", "sleeping", "total_kw"]
    beh = pd.read_csv(BEHAVIOR_CSV, usecols=usecols)
    beh["t_h"] = beh["hour"] + beh["time"].str.slice(3, 5).astype(int) / 60.0
    beh = beh.sort_values(["household_id", "t_h"])

    weather = load_weather_day(WEATHER_EPW, SIM_MONTH, SIM_DAY)
    print(f"Weather {SIM_DAY:02d}/{SIM_MONTH:02d}: "
          f"T_out {weather.temp_out_C.min():.1f}..{weather.temp_out_C.max():.1f} °C")

    rng = np.random.default_rng(RANDOM_SEED)
    results = []
    dr_stats = []
    hh_ids = beh["household_id"].unique()
    print(f"Simulating {len(hh_ids)} households x 2 scenarios...")

    for hh_id in hh_ids:
        if hh_id not in hh.index:
            continue
        model = HouseholdRC(hh.loc[hh_id], rng)
        b = beh[beh["household_id"] == hh_id].reset_index(drop=True)
        if len(b) != N_STEPS:
            continue
        for scenario, dr_flag in (("baseline", False), ("dr", True)):
            r = model.simulate(b, weather, dr=dr_flag)
            r["household_id"] = hh_id
            r["scenario"] = scenario
            results.append(r)
        dr_stats.append(
            {
                "household_id": hh_id,
                "carrier": model.carrier,
                "dr_participates": model.dr_participates,
                "dr_evening_ok": model.dr_evening_ok,
                "dr_delta_C": model.dr_delta_C,
                "dr_applied": model.dr_participates and model.dr_evening_ok and model.dr_delta_C > 0,
            }
        )

    df = pd.concat(results, ignore_index=True)
    df.to_csv(RESULTS_CSV, index=False)
    stats = pd.DataFrame(dr_stats)

    # Metrics
    def event_energy(sub):
        m = (sub["t_h"] >= DR_START_H) & (sub["t_h"] < DR_END_H)
        return sub.loc[m, "heat_demand_w"].sum() * DT_H / 1000.0

    ev = df.groupby("scenario").apply(event_energy, include_groups=False)
    peak_base = df[df["scenario"] == "baseline"].groupby("t_h")["heat_demand_w"].sum().max() / 1000.0
    peak_dr = df[df["scenario"] == "dr"].groupby("t_h")["heat_demand_w"].sum().max() / 1000.0

    print("\n=== DR summary ===")
    print(f"Households simulated: {len(stats)}")
    print(f"DR participates (sampled): {stats.dr_participates.sum()} "
          f"({100*stats.dr_participates.mean():.1f}%)")
    print(f"DR applied (participates & evening-ok & delta>0): {stats.dr_applied.sum()} "
          f"({100*stats.dr_applied.mean():.1f}%)")
    print(f"Mean sampled setpoint reduction: {stats.dr_delta_C.mean():.2f} °C")
    print(f"Heating carrier mix: {stats.carrier.value_counts().to_dict()}")
    print(f"Event-window thermal energy: baseline {ev.get('baseline', 0):.1f} kWh_th, "
          f"DR {ev.get('dr', 0):.1f} kWh_th")
    print(f"Peak aggregate thermal demand: baseline {peak_base:.1f} kW_th, DR {peak_dr:.1f} kW_th")
    print(f"\nSaved per-timestep results to: {RESULTS_CSV}")

    fig = build_plot(df, weather)
    fig.write_html(PLOT_HTML)
    print(f"Saved plot to: {PLOT_HTML}")


if __name__ == "__main__":
    main()
