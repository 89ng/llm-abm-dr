import os
import json
import pandas as pd
import numpy as np
import plotly.graph_objects as go
import plotly.express as px
from typing import Dict, Any, List, Optional

# ----------------------------
# Config / Constants
# ----------------------------
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
RAND_CSV = os.path.join(PROJECT_ROOT, "rand48.csv")
AGENTS_JSON = os.path.join(PROJECT_ROOT, "outputs", "agents.json")
SURVEY_CSV = os.path.join(PROJECT_ROOT, "data_survey_for_llm.csv")
ACTIVITY_MAP_FILE = os.path.join(PROJECT_ROOT, "activity_map.txt")
OUTPUT_DIR = os.path.join(PROJECT_ROOT, "outputs", "plots")
OUTPUT_HTML = os.path.join(OUTPUT_DIR, "energy_simulation.html")
WEATHER_EPW = os.path.join(
    PROJECT_ROOT,
    "CHE_VD_Lausanne.Intl.AP.067100_TMYx",
    "CHE_VD_Lausanne.Intl.AP.067100_TMYx.epw",
)
SIM_START = pd.Timestamp("2025-01-01 00:00:00")

# Default Appliance Power (Watts)
# These are assumed "active" power levels during the activity
APPLIANCE_POWER_MAP = {
    "Sleeping": 50,       # Baseload/standby
    "Working": 150,       # Laptop/Monitor
    "Shopping": 0,        # Not at home
    "Cooking": 1500,      # Stove/Oven
    "Eating": 100,        # Lights/Radio
    "Travel": 0,          # Not at home
    "Relaxing": 200,      # TV/Entertainment
    "Home_Other": 100,    # General active
    "Other": 50,          # Default baseload
}

# Location Inference (Is the agent at home?)
IS_HOME_MAP = {
    "Sleeping": True,
    "Working": False,     # Assume office work for simplicity, unless "WFH" explicit
    "Shopping": False,
    "Cooking": True,
    "Eating": True,       # Assume eating at home for simplicity
    "Travel": False,
    "Relaxing": True,
    "Home_Other": True,
    "Other": True         # Conservative assumption
}

# Fallback Activity Keywords if file is empty
DEFAULT_ACTIVITY_KEYWORDS = {
    "sleep": "Sleeping",
    "bed": "Sleeping",
    "wake": "Home_Other",
    "work": "Working",
    "office": "Working",
    "shop": "Shopping",
    "store": "Shopping",
    "grocer": "Shopping",
    "cook": "Cooking",
    "kitchen": "Cooking",
    "prepare": "Cooking",
    "eat": "Eating",
    "breakfast": "Eating",
    "lunch": "Eating",
    "dinner": "Eating",
    "travel": "Travel",
    "commut": "Travel",
    "driv": "Travel",
    "walk": "Travel",
    "bus": "Travel",
    "train": "Travel",
    "relax": "Relaxing",
    "watch": "Relaxing",
    "read": "Relaxing",
    "home": "Home_Other",
    "routine": "Home_Other",
    "dress": "Home_Other",
    "shower": "Home_Other",
    "gather": "Home_Other",
    "check": "Home_Other",
}

# Heating/Cooling Constants
HVAC_SETPOINT_OCCUPIED_FACTOR = 1.0
HVAC_SETPOINT_UNOCCUPIED_FACTOR = 0.5  # Reduced power when away
DEFAULT_BASE_HEATING_W = 500.0         # Fallback if no Qbuilding data


class EPWWeather:
    def __init__(self, epw_path: str):
        self.epw_path = epw_path
        self._map = None
        self._load()

    def _load(self):
        if not os.path.isfile(self.epw_path):
            self._map = None
            return
        try:
            df = pd.read_csv(self.epw_path, skiprows=8, header=None)
            if df.shape[1] < 14:
                self._map = None
                return
            df = df[[1, 2, 3, 6, 13]].copy()
            df.columns = ["month", "day", "hour", "temp_out_C", "ghi_Wh_m2"]
            df["month"] = pd.to_numeric(df["month"], errors="coerce")
            df["day"] = pd.to_numeric(df["day"], errors="coerce")
            df["hour"] = pd.to_numeric(df["hour"], errors="coerce")
            df["temp_out_C"] = pd.to_numeric(df["temp_out_C"], errors="coerce")
            df["ghi_Wh_m2"] = pd.to_numeric(df["ghi_Wh_m2"], errors="coerce")
            df = df.dropna(subset=["month", "day", "hour", "temp_out_C", "ghi_Wh_m2"])
            df["hour"] = df["hour"].astype(int)
            df["hour0"] = (df["hour"] - 1).clip(lower=0, upper=23)
            df["ghi_W_m2"] = (df["ghi_Wh_m2"]).clip(lower=0.0)
            self._map = {
                (int(r.month), int(r.day), int(r.hour0)): {
                    "temp_out_C": float(r.temp_out_C),
                    "ghi_W_m2": float(r.ghi_W_m2),
                }
                for r in df.itertuples(index=False)
            }
        except Exception:
            self._map = None

    def get(self, ts: pd.Timestamp) -> Dict[str, float]:
        if self._map is None:
            return {"temp_out_C": 5.0, "ghi_W_m2": 0.0}
        t = pd.Timestamp(ts).floor("H")
        k = (int(t.month), int(t.day), int(t.hour))
        v = self._map.get(k)
        if v is None:
            return {"temp_out_C": 5.0, "ghi_W_m2": 0.0}
        return v

# ----------------------------
# Classes
# ----------------------------

class ActivityMapper:
    def __init__(self, map_file: str):
        self.map = {}
        self._load_map(map_file)

    def _load_map(self, path: str):
        # Try loading from file
        if os.path.exists(path) and os.path.getsize(path) > 0:
            try:
                with open(path, 'r') as f:
                    for line in f:
                        if '->' in line:
                            k, v = line.split('->')
                            self.map[k.strip().lower()] = v.strip()
            except Exception as e:
                print(f"Error reading activity map file: {e}")
        
        # Merge/Use defaults if empty
        if not self.map:
            # print("Using default activity keywords.")
            self.map = DEFAULT_ACTIVITY_KEYWORDS

    def get_category(self, text: str) -> str:
        text_lower = str(text).lower()
        # Simple keyword matching
        for keyword, category in self.map.items():
            if keyword in text_lower:
                return category
        return "Other"

class AgentEnergyModel:
    def __init__(self, agent_data: Dict[str, Any]):
        self.id = agent_data.get("id")
        self.qbuilding = agent_data.get("qbuilding") or {}
        self.survey_preferences = agent_data.get("survey_preferences") or {}
        self.survey_row = agent_data.get("_survey_row") or {}
        try:
            self._survey_lc = {str(k).strip().lower(): v for k, v in dict(self.survey_row).items()}
        except Exception:
            self._survey_lc = {}
        self._t_in_C = None
        self._fuel_type = None
        
        # Calculate Base Heating Power (W)
        # Logic: Annual kWh / 8760 hours = Average kW -> * 1000 = Average W
        # This is a simplification. Real HVAC varies by season/temp.
        # We treat this as the "Occupied" steady-state power requirement.
        annual_heat = self.qbuilding.get("energy_heating_2024_kWh_y")
        area = self.qbuilding.get("area_era_m2")
        
        if annual_heat is not None and annual_heat > 0:
            self.base_heating_w = (annual_heat / 8760.0) * 1000.0
            # Scale up slightly because "Average" includes summer (0 usage). 
            # Assume heating season is ~6 months, so double the power during simulation (if winter).
            # For generic simulation, let's just multiply by 2.0 to mimic winter load.
            self.base_heating_w *= 2.0
        elif area is not None and area > 0:
            # Approx 10 W/m2 for modern/renovated, 50 W/m2 for old. 
            # Let's assume average 20 W/m2 for generic.
            self.base_heating_w = area * 20.0
        else:
            self.base_heating_w = DEFAULT_BASE_HEATING_W

        self._init_rc_params()

    def _init_rc_params(self):
        area = self.qbuilding.get("area_era_m2")
        try:
            area = float(area) if area is not None and not pd.isna(area) else None
        except Exception:
            area = None

        c_spec = self.qbuilding.get("thermal_specific_capacity_Wh_m2_K")
        u_sig = self.qbuilding.get("thermal_transmittance_signature_kW_m2_K")
        g_sig_m2 = self.qbuilding.get("solar_gain_factor_signature_m2")

        try:
            c_spec = float(c_spec) if c_spec is not None and not pd.isna(c_spec) else None
        except Exception:
            c_spec = None
        try:
            u_sig = float(u_sig) if u_sig is not None and not pd.isna(u_sig) else None
        except Exception:
            u_sig = None
        try:
            g_sig_m2 = float(g_sig_m2) if g_sig_m2 is not None and not pd.isna(g_sig_m2) else None
        except Exception:
            g_sig_m2 = None

        if area is None:
            area = 100.0

        if c_spec is None:
            c_spec = 90.0
        self.C_Wh_K = max(1000.0, float(c_spec) * float(area))

        if u_sig is None:
            u_sig = 0.0020
        self.UA_W_K = max(50.0, float(u_sig) * 1000.0 * float(area))

        self.solar_gain_m2 = float(g_sig_m2) if g_sig_m2 is not None else 0.0

        t_in0 = self.qbuilding.get("temperature_interior_C")
        try:
            t_in0 = float(t_in0) if t_in0 is not None and not pd.isna(t_in0) else None
        except Exception:
            t_in0 = None
        self._t_in_C = float(t_in0) if t_in0 is not None else 20.0

        try:
            self._t_out_heat_enable_C = float(self.qbuilding.get("temperature_threshold_heating_C"))
        except Exception:
            self._t_out_heat_enable_C = None
        try:
            self._t_out_cool_enable_C = float(self.qbuilding.get("temperature_threshold_cooling_C"))
        except Exception:
            self._t_out_cool_enable_C = None

        try:
            self._p_heat_max_W = float(self.qbuilding.get("power_heating_signature_kW")) * 1000.0
        except Exception:
            self._p_heat_max_W = None
        try:
            self._p_cool_max_W = float(self.qbuilding.get("power_cooling_signature_kW")) * 1000.0
        except Exception:
            self._p_cool_max_W = None

    def _canon_text(self, v: Any) -> str:
        try:
            if v is None or pd.isna(v):
                return ""
        except Exception:
            if v is None:
                return ""
        return str(v).strip().lower()

    def _survey_val(self, key: str) -> Any:
        if not key:
            return None
        v = self._survey_lc.get(str(key).strip().lower())
        if v is not None:
            return v
        return None

    def _parse_count(self, v: Any) -> int:
        try:
            if v is None or pd.isna(v):
                return 0
        except Exception:
            if v is None:
                return 0
        s = str(v).strip().lower()
        if s in {"", "none", "nan"}:
            return 0
        if "more than" in s:
            return 3
        try:
            return max(0, int(round(float(s))))
        except Exception:
            return 0

    def _usage_factor(self, v: Any) -> float:
        s = self._canon_text(v)
        if not s:
            return 0.15
        if "never" in s:
            return 0.0
        if "rare" in s:
            return 0.05
        if "weekly" in s:
            return 0.15
        if "few" in s and "week" in s:
            return 0.35
        if "daily" in s:
            return 0.75
        if "sometimes" in s or "sometime" in s:
            return 0.20
        if "always" in s:
            return 0.85
        if "mostly" in s:
            return 0.60
        if "don't know" in s or "dont know" in s or "no answer" in s:
            return 0.15
        return 0.15

    def _appl_exp_w(self, count_key: str, usage_key: str, rated_w: float, multiplier: float = 1.0) -> float:
        c = self._parse_count(self._survey_val(count_key))
        if c <= 0:
            return 0.0
        f = self._usage_factor(self._survey_val(usage_key))
        return float(c) * float(rated_w) * float(f) * float(multiplier)

    def _appliance_power(self, category: str, is_home: bool, weather: Dict[str, float]) -> float:
        if not self._survey_lc:
            return float(APPLIANCE_POWER_MAP.get(category, APPLIANCE_POWER_MAP["Other"]))

        fridge_n = self._parse_count(self._survey_val("refrigerator_count"))
        base = 15.0 + 45.0 * float(fridge_n if fridge_n > 0 else 1)
        if not is_home:
            return float(base)

        base += 60.0

        cat = str(category)
        p = 0.0

        if cat in {"Cooking"}:
            p += self._appl_exp_w("electric_stove_count", "electric_stove_usage", 1200.0, 1.0)
            p += self._appl_exp_w("oven_count", "oven_usage", 2000.0, 1.0)
            p += self._appl_exp_w("microwave_count", "microwave_usage", 1000.0, 1.0)
            p += self._appl_exp_w("kettle_count", "kettle_usage", 1500.0, 1.0)
        elif cat in {"Working"}:
            p += self._appl_exp_w("desktop_and_laptop_count", "desktop_and_laptop_usage", 65.0, 1.0)
        elif cat in {"Relaxing"}:
            p += self._appl_exp_w("television_count", "television_usage", 110.0, 1.0)
            p += self._appl_exp_w("desktop_and_laptop_count", "desktop_and_laptop_usage", 40.0, 0.6)
        elif cat in {"Eating"}:
            p += self._appl_exp_w("dishwasher_count", "dishwasher_usage", 1200.0, 0.35)
        elif cat in {"Home_Other", "Other", "Sleeping"}:
            p += self._appl_exp_w("dishwasher_count", "dishwasher_usage", 1200.0, 0.25)
            p += self._appl_exp_w("washer_count", "washer_usage", 600.0, 0.25)
            p += self._appl_exp_w("dryer_count", "dryer_usage", 2200.0, 0.20)
            p += self._appl_exp_w("vacuum_cleaner_count", "vacuum_cleaner_usage", 800.0, 0.15)

        try:
            t_out = float(weather.get("temp_out_C", 0.0))
        except Exception:
            t_out = 0.0
        if t_out >= 24.0:
            p += self._appl_exp_w("cooling_fans_count", "cooling_fans_usage", 45.0, 0.8)
            p += self._appl_exp_w("air_conditioner_count", "air_conditioner_usage", 900.0, 0.7)

        return float(base + p)

    def _n_household(self) -> int:
        v = self._survey_val("total_number_members")
        if v is None:
            v = self._survey_val("Total_number_members")
        n = self._parse_count(v)
        return int(n) if n > 0 else 1

    def _people_heat_w_per_person(self, category: str) -> float:
        c = str(category)
        if c == "Sleeping":
            return 70.0
        if c == "Relaxing":
            return 90.0
        if c == "Eating":
            return 95.0
        if c == "Cooking":
            return 120.0
        if c == "Home_Other":
            return 110.0
        if c == "Other":
            return 90.0
        if c == "Working":
            return 100.0
        return 90.0

    def _comfort_offset_winter_C(self) -> float:
        s = self._canon_text(self.survey_preferences.get("comfort_winter") or self._survey_val("comfort_winter"))
        if not s:
            return 0.0
        if "very uncomfortable" in s:
            return 2.0
        if "somewhat uncomfortable" in s:
            return 1.0
        if "moderately comfortable" in s:
            return 0.5
        return 0.0

    def _comfort_offset_summer_C(self) -> float:
        s = self._canon_text(self.survey_preferences.get("comfort_summer") or self._survey_val("comfort_summer"))
        if not s:
            return 0.0
        if "very uncomfortable" in s:
            return -2.0
        if "somewhat uncomfortable" in s:
            return -1.0
        if "moderately comfortable" in s:
            return -0.5
        if "very comfortable" in s:
            return 0.5
        return 0.0

    def _heat_pump_cop(self, t_out_C: float) -> float:
        cop = 3.5 + 0.06 * (float(t_out_C) - 7.0)
        return float(np.clip(cop, 1.8, 4.5))

    def _cooling_cop(self) -> float:
        return 3.0

    def _has_active_cooling(self) -> bool:
        v = self.survey_preferences.get("air_conditioner_count")
        try:
            if v is None or (isinstance(v, str) and v.strip() == ""):
                return False
            return float(v) > 0.0
        except Exception:
            return False

    def _heating_supply(self, t_out_C: float) -> Dict[str, Any]:
        sys_h = self._canon_text(self.qbuilding.get("system_heating"))
        src_h = self._canon_text(self.qbuilding.get("source_heating"))
        if "heat pump" in sys_h:
            self._fuel_type = "electricity"
            return {"carrier": "electricity", "eff": self._heat_pump_cop(t_out_C), "eff_type": "cop"}
        if "electric" in sys_h:
            self._fuel_type = "electricity"
            return {"carrier": "electricity", "eff": 1.0, "eff_type": "eta"}
        if "heat exchanger" in sys_h or "district" in sys_h or "dhn" in sys_h:
            self._fuel_type = "district"
            return {"carrier": "fuel", "eff": 0.95, "eff_type": "eta"}
        if "boiler" in sys_h:
            if "gas" in src_h:
                self._fuel_type = "gas"
            elif "oil" in src_h:
                self._fuel_type = "oil"
            elif "district" in src_h or "dhn" in src_h:
                self._fuel_type = "district"
            else:
                self._fuel_type = "fuel"
            return {"carrier": "fuel", "eff": 0.90, "eff_type": "eta"}
        if "gas" in src_h:
            self._fuel_type = "gas"
            return {"carrier": "fuel", "eff": 0.90, "eff_type": "eta"}
        if "oil" in src_h:
            self._fuel_type = "oil"
            return {"carrier": "fuel", "eff": 0.85, "eff_type": "eta"}
        self._fuel_type = "electricity"
        return {"carrier": "electricity", "eff": 1.0, "eff_type": "eta"}

    def _setpoints(self, is_home: bool) -> Dict[str, float]:
        base = float(self._t_in_C)
        if self.qbuilding.get("temperature_interior_C") is not None:
            try:
                base = float(self.qbuilding.get("temperature_interior_C"))
            except Exception:
                base = base
        ctrl = self._canon_text(self.survey_preferences.get("Heating_control"))
        setback = 0.8 if "collective" in ctrl else 2.0

        base_winter = base + float(self._comfort_offset_winter_C())
        base_summer = base + float(self._comfort_offset_summer_C())

        t_heat = base_winter if is_home else (base_winter - setback)

        t_cool_home = base_summer + 2.0
        if self._has_active_cooling():
            t_cool_home = base_summer + 1.5
        t_cool = t_cool_home if is_home else (t_cool_home + 1.5)
        return {"t_heat_C": t_heat, "t_cool_C": t_cool}

    def calculate_step(self, category: str, dt_s: float, weather: Dict[str, float]) -> Dict[str, float]:
        """
        Calculate power for a single time step based on activity category.
        """
        # 1. Appliance Power
        appliance_w = self._appliance_power(category, IS_HOME_MAP.get(category, True), weather)
        
        # 2. HVAC Power
        is_home = IS_HOME_MAP.get(category, True)

        try:
            temp_out_C = float(weather.get("temp_out_C"))
        except Exception:
            temp_out_C = 5.0
        try:
            ghi_W_m2 = float(weather.get("ghi_W_m2"))
        except Exception:
            ghi_W_m2 = 0.0

        dt_s = max(1.0, float(dt_s))
        dt_h = dt_s / 3600.0

        n_house = self._n_household()
        n_home = n_house if is_home else 0
        people_W = float(n_home) * float(self._people_heat_w_per_person(category))
        q_internal_W = float(appliance_w) * 0.9 + float(people_W)
        q_solar_W = float(ghi_W_m2) * float(self.solar_gain_m2)

        sps = self._setpoints(is_home)
        t_heat_set_C = float(sps["t_heat_C"])
        t_cool_set_C = float(sps["t_cool_C"])

        t0 = float(self._t_in_C)
        p_env_W = float(self.UA_W_K) * (float(temp_out_C) - t0)
        t_free = t0 + ((p_env_W + q_internal_W + q_solar_W) * dt_h) / float(self.C_Wh_K)

        heat_demand_W = 0.0
        cool_demand_W = 0.0
        hvac_thermal_W = 0.0

        heat_allowed = True
        if self._t_out_heat_enable_C is not None:
            heat_allowed = float(temp_out_C) <= float(self._t_out_heat_enable_C)
        cool_allowed = self._has_active_cooling()
        if self._t_out_cool_enable_C is not None:
            cool_allowed = cool_allowed and (float(temp_out_C) >= float(self._t_out_cool_enable_C))

        if heat_allowed and t_free < t_heat_set_C:
            need_W = ((t_heat_set_C - t0) * float(self.C_Wh_K) / dt_h) - (p_env_W + q_internal_W + q_solar_W)
            need_W = max(0.0, need_W)
            if self._p_heat_max_W is not None:
                need_W = min(float(self._p_heat_max_W), need_W)
            heat_demand_W = need_W
            hvac_thermal_W = need_W
        elif cool_allowed and t_free > t_cool_set_C:
            need_W = ((t_cool_set_C - t0) * float(self.C_Wh_K) / dt_h) - (p_env_W + q_internal_W + q_solar_W)
            need_W = min(0.0, need_W)
            if self._p_cool_max_W is not None:
                need_W = max(-float(self._p_cool_max_W), need_W)
            cool_demand_W = -need_W
            hvac_thermal_W = need_W

        t1 = t0 + ((p_env_W + q_internal_W + q_solar_W + hvac_thermal_W) * dt_h) / float(self.C_Wh_K)
        self._t_in_C = float(t1)

        hvac_final_electricity_W = 0.0
        hvac_final_gas_W = 0.0
        hvac_final_oil_W = 0.0
        hvac_final_district_W = 0.0
        hvac_final_other_fuel_W = 0.0
        if heat_demand_W > 0.0:
            sup = self._heating_supply(temp_out_C)
            eff = max(0.01, float(sup.get("eff", 1.0)))
            if sup.get("carrier") == "electricity":
                hvac_final_electricity_W += float(heat_demand_W) / eff
            else:
                fuel = str(self._fuel_type or "fuel")
                q = float(heat_demand_W) / eff
                if fuel == "gas":
                    hvac_final_gas_W += q
                elif fuel == "oil":
                    hvac_final_oil_W += q
                elif fuel == "district":
                    hvac_final_district_W += q
                else:
                    hvac_final_other_fuel_W += q
        if cool_demand_W > 0.0:
            hvac_final_electricity_W += float(cool_demand_W) / float(self._cooling_cop())
            if self._fuel_type is None:
                self._fuel_type = "electricity"

        hvac_final_total_W = (
            hvac_final_electricity_W
            + hvac_final_gas_W
            + hvac_final_oil_W
            + hvac_final_district_W
            + hvac_final_other_fuel_W
        )

        appliance_kWh = float(appliance_w) * dt_h / 1000.0
        hvac_elec_kWh = float(hvac_final_electricity_W) * dt_h / 1000.0
        hvac_gas_kWh = float(hvac_final_gas_W) * dt_h / 1000.0
        hvac_oil_kWh = float(hvac_final_oil_W) * dt_h / 1000.0
        hvac_district_kWh = float(hvac_final_district_W) * dt_h / 1000.0
        hvac_other_fuel_kWh = float(hvac_final_other_fuel_W) * dt_h / 1000.0
        heat_demand_kWh = float(heat_demand_W) * dt_h / 1000.0
        cool_demand_kWh = float(cool_demand_W) * dt_h / 1000.0

        return {
            "appliance_w": float(appliance_w),
            "hvac_final_total_w": float(hvac_final_total_W),
            "hvac_final_electricity_w": float(hvac_final_electricity_W),
            "hvac_final_gas_w": float(hvac_final_gas_W),
            "hvac_final_oil_w": float(hvac_final_oil_W),
            "hvac_final_district_w": float(hvac_final_district_W),
            "hvac_final_other_fuel_w": float(hvac_final_other_fuel_W),
            "hvac_heat_demand_w": float(heat_demand_W),
            "hvac_cool_demand_w": float(cool_demand_W),
            "appliance_kWh": float(appliance_kWh),
            "hvac_final_electricity_kWh": float(hvac_elec_kWh),
            "hvac_final_gas_kWh": float(hvac_gas_kWh),
            "hvac_final_oil_kWh": float(hvac_oil_kWh),
            "hvac_final_district_kWh": float(hvac_district_kWh),
            "hvac_final_other_fuel_kWh": float(hvac_other_fuel_kWh),
            "hvac_heat_demand_kWh": float(heat_demand_kWh),
            "hvac_cool_demand_kWh": float(cool_demand_kWh),
            "dt_s": float(dt_s),
            "people_gain_w": float(people_W),
            "n_household": float(n_house),
            "indoor_temp_C": float(self._t_in_C),
            "outdoor_temp_C": float(temp_out_C),
            "ghi_W_m2": float(ghi_W_m2),
            "fuel_type": self._fuel_type,
            "total_w": float(appliance_w) + float(hvac_final_total_W),
            "is_home": bool(is_home),
        }

# ----------------------------
# Main Simulation
# ----------------------------

def main():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    
    # 1. Load Data
    print(f"Loading agents from {AGENTS_JSON}...")
    with open(AGENTS_JSON, 'r', encoding='utf-8') as f:
        agents_list = json.load(f)
    
    # Index agents by ID (ensure ID is string for consistency with CSV)
    agents_map = {str(a["id"]): a for a in agents_list}

    try:
        survey_df = pd.read_csv(SURVEY_CSV, dtype=str)
        if "id" in survey_df.columns:
            survey_df["id"] = survey_df["id"].astype(str)
            survey_map = {str(r["id"]): r for r in survey_df.to_dict(orient="records")}
        else:
            survey_map = {}
    except Exception:
        survey_map = {}
    
    print(f"Loading simulation results from {RAND_CSV}...")
    df = pd.read_csv(RAND_CSV)
    # Ensure ID is string
    df["id"] = df["id"].astype(str)
    
    # 2. Setup Helper Classes
    mapper = ActivityMapper(ACTIVITY_MAP_FILE)
    weather = EPWWeather(WEATHER_EPW)
    
    # Instantiate Energy Models for observed agents
    # Note: RAND_CSV might contain IDs not in agents.json (though user said they align)
    # We only simulate for IDs present in RAND_CSV
    unique_ids = df["id"].unique()
    models = {}
    for agent_id in unique_ids:
        if agent_id in agents_map:
            a = dict(agents_map[agent_id])
            a["_survey_row"] = survey_map.get(str(agent_id), {})
            models[agent_id] = AgentEnergyModel(a)
        else:
            # Fallback mock agent if missing in JSON
            # print(f"Warning: Agent {agent_id} not found in agents.json. Using default attributes.")
            models[agent_id] = AgentEnergyModel({"id": agent_id, "_survey_row": survey_map.get(str(agent_id), {})})

    # 3. Run Simulation
    print("Simulating energy profiles...")
    results = []
    
    # Sort by time
    df = df.sort_values(by=["id", "t"])
    
    for agent_id, g in df.groupby("id", sort=False):
        g = g.sort_values(by=["t"]).reset_index(drop=True)
        if len(g) == 0:
            continue
        if len(g) >= 2:
            try:
                default_dt_s = float(np.median(np.diff(g["t"].astype(float).values)))
            except Exception:
                default_dt_s = 600.0
        else:
            default_dt_s = 600.0

        model = models.get(str(agent_id))
        if model is None:
            continue

        for i in range(len(g)):
            action = g.loc[i, "action"]
            t = float(g.loc[i, "t"])
            t_next = float(g.loc[i + 1, "t"]) if i + 1 < len(g) else (t + default_dt_s)
            dt_s = max(1.0, t_next - t)
            ts = SIM_START + pd.to_timedelta(float(t), unit="s")

            category = mapper.get_category(action)
            w = weather.get(ts)
            powers = model.calculate_step(category, float(dt_s), w)

            results.append({
                "Agent ID": str(agent_id),
                "Time (s)": t,
                "dt (s)": powers["dt_s"],
                "Action": action,
                "Category": category,
                "Appliance Power (W)": powers["appliance_w"],
                "HVAC Final Total (W)": powers["hvac_final_total_w"],
                "HVAC Final Electricity (W)": powers["hvac_final_electricity_w"],
                "HVAC Final Gas (W)": powers["hvac_final_gas_w"],
                "HVAC Final Oil (W)": powers["hvac_final_oil_w"],
                "HVAC Final District (W)": powers["hvac_final_district_w"],
                "HVAC Final Other Fuel (W)": powers["hvac_final_other_fuel_w"],
                "HVAC Heating Demand (W)": powers["hvac_heat_demand_w"],
                "HVAC Cooling Demand (W)": powers["hvac_cool_demand_w"],
                "Appliance (kWh)": powers["appliance_kWh"],
                "HVAC Final Electricity (kWh)": powers["hvac_final_electricity_kWh"],
                "HVAC Final Gas (kWh)": powers["hvac_final_gas_kWh"],
                "HVAC Final Oil (kWh)": powers["hvac_final_oil_kWh"],
                "HVAC Final District (kWh)": powers["hvac_final_district_kWh"],
                "HVAC Final Other Fuel (kWh)": powers["hvac_final_other_fuel_kWh"],
                "HVAC Heating Demand (kWh)": powers["hvac_heat_demand_kWh"],
                "HVAC Cooling Demand (kWh)": powers["hvac_cool_demand_kWh"],
                "People Gain (W)": powers["people_gain_w"],
                "Household Size": powers["n_household"],
                "Indoor Temp (C)": powers["indoor_temp_C"],
                "Outdoor Temp (C)": powers["outdoor_temp_C"],
                "GHI (W/m2)": powers["ghi_W_m2"],
                "HVAC Fuel Type": powers["fuel_type"],
                "Total Power (W)": powers["total_w"],
                "Is Home": powers["is_home"],
            })
        
    sim_df = pd.DataFrame(results)
    
    # Convert 't' to relative timedelta/datetime for better plotting
    # Assume t=0 is Start
    sim_df["Time"] = SIM_START + pd.to_timedelta(sim_df["Time (s)"], unit='s')
    
    # 4. Visualization
    print("Generating Plotly visualization...")
    
    # Create figure with dropdowns
    fig = go.Figure()
    
    # We will add traces for each agent, but initially visible only for the first agent
    # Each agent needs 2 traces (Stacked Area? Or just Lines):
    # Trace 1: HVAC
    # Trace 2: Appliances (Stacked on HVAC)
    
    agent_ids = sorted(list(unique_ids))
    
    # Pre-calculate traces
    for i, uid in enumerate(agent_ids):
        data = sim_df[sim_df["Agent ID"] == uid]
        
        visible = (i == 0)
        
        # HVAC Trace (Area)
        fig.add_trace(go.Scatter(
            x=data["Time"],
            y=data["HVAC Final Total (W)"],
            mode='lines',
            name='HVAC Power',
            stackgroup='one', # Enable stacking
            line=dict(width=0.5, color='#ef553b'),
            fillcolor='rgba(239, 85, 59, 0.6)',
            visible=visible,
            hovertext=data["Category"] + ": " + data["Action"],
            customdata=np.stack([
                data["Action"],
                data["HVAC Heating Demand (W)"],
                data["HVAC Cooling Demand (W)"],
                data["HVAC Final Electricity (W)"],
                data["HVAC Final Gas (W)"],
                data["HVAC Final Oil (W)"],
                data["HVAC Final District (W)"],
                data["HVAC Final Other Fuel (W)"],
                data["People Gain (W)"],
                data["Household Size"],
                data["Indoor Temp (C)"],
                data["Outdoor Temp (C)"],
                data["GHI (W/m2)"],
                data["HVAC Fuel Type"],
            ], axis=-1),
            hovertemplate=(
                "<b>Time</b>: %{x}"
                "<br><b>HVAC final</b>: %{y:.1f} W"
                "<br><b>Heat demand</b>: %{customdata[1]:.1f} W"
                "<br><b>Cool demand</b>: %{customdata[2]:.1f} W"
                "<br><b>Final elec</b>: %{customdata[3]:.1f} W"
                "<br><b>Final gas</b>: %{customdata[4]:.1f} W"
                "<br><b>Final oil</b>: %{customdata[5]:.1f} W"
                "<br><b>Final district</b>: %{customdata[6]:.1f} W"
                "<br><b>Final other fuel</b>: %{customdata[7]:.1f} W"
                "<br><b>People gain</b>: %{customdata[8]:.1f} W"
                "<br><b>Household</b>: %{customdata[9]:.0f}"
                "<br><b>T_in</b>: %{customdata[10]:.2f} C"
                "<br><b>T_out</b>: %{customdata[11]:.2f} C"
                "<br><b>GHI</b>: %{customdata[12]:.0f} W/m2"
                "<br><b>Fuel</b>: %{customdata[13]}"
                "<br><b>Action</b>: %{customdata[0]}"
                "<extra></extra>"
            )
        ))
        
        # Appliance Trace (Area, stacked on HVAC)
        fig.add_trace(go.Scatter(
            x=data["Time"],
            y=data["Appliance Power (W)"],
            mode='lines',
            name='Appliance Power',
            stackgroup='one',
            line=dict(width=0.5, color='#636efa'),
            fillcolor='rgba(99, 110, 250, 0.6)',
            visible=visible,
            hovertext=data["Category"] + ": " + data["Action"],
            customdata=data["Action"],
            hovertemplate="<b>Time</b>: %{x}<br><b>Appliance</b>: %{y:.1f} W<br><b>Action</b>: %{customdata}<extra></extra>"
        ))

    # Create Dropdown Menus
    # Each button needs to toggle visibility of 2 traces per agent
    buttons = []
    for i, uid in enumerate(agent_ids):
        # Create visibility array: [False, False, ..., True, True, ..., False]
        # Size = 2 * num_agents
        vis = [False] * (2 * len(agent_ids))
        vis[2*i] = True
        vis[2*i + 1] = True
        
        buttons.append(dict(
            label=f"Agent {uid}",
            method="update",
            args=[{"visible": vis},
                  {"title": f"Energy Consumption Profile - Agent {uid}"}]
        ))
    
    fig.update_layout(
        updatemenus=[dict(
            active=0,
            buttons=buttons,
            x=1.0,
            y=1.18,
            xanchor='right',
            yanchor='top',
        )],
        title=f"Energy Consumption Profile - Agent {agent_ids[0]}",
        xaxis_title="Time",
        yaxis_title="Power (Watts)",
        hovermode="x unified",
        template="plotly_white",
        legend=dict(
            orientation="h",
            yanchor="top",
            y=-0.18,
            xanchor="center",
            x=0.5,
        ),
        margin=dict(t=110, b=120),
        height=600
    )
    
    fig.write_html(
        OUTPUT_HTML,
        config={
            "toImageButtonOptions": {
                "format": "png",
                "filename": "energy_simulation",
                "width": 2200,
                "height": 1200,
                "scale": 2,
            }
        },
    )
    print(f"Simulation complete. View results at: {OUTPUT_HTML}")

if __name__ == "__main__":
    main()
