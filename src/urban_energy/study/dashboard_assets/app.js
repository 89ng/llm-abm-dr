(() => {
  "use strict";

  let language = "zh";
  const t = (zh, en, ...values) => {
    const message = language === "en" ? en : zh;
    return values.length ? message.replace(/\{(\d+)\}/g, (_, index) => values[index]) : message;
  };

  const ARMS = ["baseline", "voluntary_dual", "direct_2h_sync", "direct_2h_staggered", "direct_5h"];
  const ARM_META = {
    baseline:            { get label() { return t("基准无干预", "Baseline (No DR)"); },    color: "#5a6f72", dash: "5,4" },
    voluntary_dual:      { get label() { return t("自愿双窗口", "Voluntary DR"); },   color: "#4d785e", dash: "" },
    direct_2h_sync:      { get label() { return t("直控 2h 同步", "Direct 2h (Sync)"); },     color: "#b54826", dash: "" },
    direct_2h_staggered: { get label() { return t("直控 2h 错峰", "Direct 2h (Staggered)"); },  color: "#b87a1c", dash: "" },
    direct_5h:           { get label() { return t("直控 5h 停机", "Direct 5h Stop"); },     color: "#864a3d", dash: "" },
  };
  const WEEK_LABELS = {
    get winter() { return t("冬季峰值周（1 月 15–21 日）", "Winter peak week (Jan 15–21)"); },
    get spring() { return t("春季光伏周（4 月 16–22 日）", "Spring solar week (Apr 16–22)"); },
    get summer() { return t("夏季热浪周（8 月 7–13 日）", "Summer heatwave week (Aug 7–13)"); },
  };
  const HEAT_LABELS = {
    get HeatPump() { return t("热泵", "Heat pump"); },
    get DistrictHeating() { return t("区域热网", "District heating"); },
    get Other() { return t("其他燃料 (气/油/木)", "Other fuels (gas, oil, wood)"); },
  };
  const CLASS_LABELS = {
    get SFH() { return t("独栋 SFH", "Single-family (SFH)"); },
    get MFH_small() { return t("小型多户 (2–6)", "Small multi-family (2–6)"); },
    get MFH_medium() { return t("中型多户 (7–15)", "Medium multi-family (7–15)"); },
    get MFH_large() { return t("大型多户 (16+)", "Large multi-family (16+)"); },
  };

  const COMMUNE_LABELS = {
    Lausanne: "Lausanne", Pully: "Pully", "Renens (VD)": "Renens", "Ecublens (VD)": "Ecublens",
    Crissier: "Crissier", Prilly: "Prilly", Epalinges: "Epalinges", Lutry: "Lutry", Bussigny: "Bussigny",
    "Le Mont-sur-Lausanne": "Le Mont", Savigny: "Savigny",
    "Cheseaux-sur-Lausanne": "Cheseaux", "Saint-Sulpice (VD)": "Saint-Sulpice",
  };
  const SECTOR_COLORS = { Lausanne: "#445b60", East: "#866955", West: "#527571", North: "#676e7b" };
  const comfortUnit = () => t("K·h/户·日", "K·h/dw·d");
  const WEEK_DAYS = 7;
  const DAY_STEPS = 96;
  const HOT28 = "occupied_hot_28_dwelling_K_h_per_dwelling_day";

  const state = {
    core: null,
    loadError: null,
    layer: "overview",
    week: "winter",
    arm: "direct_2h_staggered",
    tradeoffMode: "grid",
    sensMode: "alpha",
    spatialLayer: "hp_share",
    spatialHighlightInsp: false,
    spatialShowBoundaries: true,
    pinnedGrid: null,
    annualMode: "electric",
    tsView: "diurnal",
    tsChannel: "hp_total",
    equityDim: "heatingSystem",
    inspEgid: null,
    inspDay: "all",
    inspCache: new Map(),
    inspectorSet: new Set(),
    buildingsByEgid: new Map(),
    spatialCellsGeom: [],
    hoveredGrid: null,
    method: {
      housing: "MFH", setpoint: 20, season: "winter", wetHousing: "MFH",
      thermalLayer: "h_mean", tauGroup: "region_42k",
    },
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function setupLanguage() {
    const translations = [
      ["i18n", "textContent"], ["i18n-html", "innerHTML"],
      ["i18n-placeholder", "placeholder"], ["i18n-aria", "aria-label"],
    ].flatMap(([key, target]) => $$(`[data-${key}]`).map((node) => {
      const property = target !== "aria-label";
      const zh = property ? node[target] : node.getAttribute(target);
      const en = node.getAttribute(`data-${key}`);
      return () => {
        const text = t(zh, en);
        if (property) node[target] = text;
        else node.setAttribute(target, text);
      };
    }));
    const buttons = $$("#lang-switch .seg-btn");
    const url = new URL(window.location.href);
    const requested = url.searchParams.get("lang");
    let stored;
    try { stored = window.localStorage.getItem("lausanne_lang"); } catch { /* Storage may be disabled. */ }
    const apply = (lang) => {
      language = lang === "en" ? "en" : "zh";
      document.documentElement.lang = language;
      for (const update of translations) update();
      for (const button of buttons) {
        const active = button.dataset.lang === language;
        button.classList.toggle("active", active);
        button.setAttribute("aria-pressed", String(active));
      }
    };
    apply(["en", "zh"].includes(requested) ? requested : stored);
    for (const button of buttons) {
      button.addEventListener("click", () => {
        if (language === button.dataset.lang) return;
        apply(button.dataset.lang);
        try { window.localStorage.setItem("lausanne_lang", language); } catch { /* Storage may be disabled. */ }
        if (url.searchParams.has("lang")) {
          url.searchParams.set("lang", language);
          window.history.replaceState(null, "", url);
        }
        if (state.core) {
          renderStudySetup();
          setupInspectorPicker();
          renderActiveLayer();
        } else if (state.loadError) {
          renderLoadError();
        }
      });
    }
  }

  const fmt = (v, d = 1) => {
    if (v === null || v === undefined || !Number.isFinite(v)) return "—";
    return v.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
  };
  const fmtInt = (v) => (v === null || v === undefined || !Number.isFinite(v)) ? "—" : Math.round(v).toLocaleString("en-US");
  const fmtPct = (v, d = 1) => (v === null || v === undefined || !Number.isFinite(v)) ? "—" : `${(v * 100).toFixed(d)}%`;
  const fmtSign = (v, d = 1) => {
    if (v === null || v === undefined || !Number.isFinite(v)) return "—";
    return `${v >= 0 ? "+" : ""}${fmt(v, d)}`;
  };
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" }[c]));

  function svgEl(tag, attrs = {}, text = null) {
    const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
    if (text !== null) el.textContent = String(text);
    return el;
  }

  function makeTooltip(container) {
    let tip = container.querySelector(".chart-tooltip");
    if (!tip) {
      tip = document.createElement("div");
      tip.className = "chart-tooltip";
      tip.hidden = true;
      container.appendChild(tip);
    }
    return tip;
  }

  function positionTooltip(container, tip, clientX, clientY) {
    const rect = container.getBoundingClientRect();
    const x = clientX - rect.left;
    const y = clientY - rect.top;
    tip.hidden = false;
    const tw = tip.offsetWidth || 190;
    const th = tip.offsetHeight || 90;
    const left = (x + 14 + tw > rect.width) ? Math.max(6, x - tw - 14) : x + 14;
    const top = Math.max(6, Math.min(rect.height - th - 6, y - th / 2));
    tip.style.left = `${left}px`;
    tip.style.top = `${top}px`;
  }

  function heatTag(sys, raw) {
    const cls = sys === "HeatPump" ? "tag-hp" : sys === "DistrictHeating" ? "tag-dh" : "tag-other";
    const fuel = {
      Gas: t("燃气", "Gas"), Oil: t("燃油", "Oil"), Wood: t("木材", "Wood"),
    }[raw];
    const label = sys === "Other" && fuel ? fuel : HEAT_LABELS[sys] || sys;
    return `<span class="tag ${cls}">${esc(label)}</span>`;
  }

  function niceMax(val, minFloor = 1) {
    const m = Math.max(val, minFloor);
    const pow = Math.pow(10, Math.floor(Math.log10(m)));
    const frac = m / pow;
    const step = frac <= 1.2 ? 1.2 : frac <= 1.5 ? 1.5 : frac <= 2 ? 2 : frac <= 2.5 ? 2.5 : frac <= 3 ? 3 : frac <= 4 ? 4 : frac <= 5 ? 5 : frac <= 6 ? 6 : frac <= 8 ? 8 : 10;
    return step * pow;
  }

  function temperatureRange(values) {
    const min = Math.floor((Math.min(...values) - 0.3) * 2) / 2;
    const max = Math.ceil((Math.max(...values) + 0.3) * 2) / 2;
    if (max - min >= 1.5) return [min, max];
    const paddedMin = Math.floor((min + max - 1.5)) / 2;
    return [paddedMin, paddedMin + 1.5];
  }

  function drawTemperatureReference(svg, min, max, y, left, right) {
    const threshold = state.week === "summer" ? 28 : 19;
    if (threshold <= min || threshold >= max) return;
    const cy = y(threshold);
    svg.append(
      svgEl("line", {
        x1: left, x2: right, y1: cy, y2: cy, stroke: "#899c98", "stroke-dasharray": "4 4",
        "data-temperature-reference": threshold,
      }),
      svgEl("text", { x: right - 4, y: cy - 4, "text-anchor": "end", fill: "#5a6f72" }, `${threshold}°C`),
    );
  }

  /* =========================================================================
   * BOOTSTRAP & EVENT WIRING
   * ========================================================================= */
  async function init() {
    setupLanguage();
    try {
      const resp = await fetch("data/core.json");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      state.core = await resp.json();
      $("#loading-banner").hidden = true;

      for (const row of state.core.buildings_table) state.buildingsByEgid.set(row.egid, row);
      for (const item of state.core.inspector_index) {
        state.inspectorSet.add(item.egid);
      }

      renderStudySetup();
      setupControls();
      setupInspectorPicker();
      renderActiveLayer();
    } catch (err) {
      state.loadError = err.message;
      renderLoadError();
    }
  }

  function renderLoadError() {
    const banner = $("#loading-banner");
    banner.hidden = false;
    banner.textContent = t("加载数据失败：{0}（请通过本地 HTTP 服务打开本页面）", "Could not load study data ({0}). Open the dashboard through a local HTTP server.", state.loadError);
    banner.classList.add("loading-error");
  }

  function renderStudySetup() {
    const m = state.core.meta;
    const parity = m.propagator_parity || {};
    const error = (v) => Number.isFinite(v) ? v.toExponential(2) + " K" : "—";
    const items = [
      [t("建筑存量与分层抽样", "Building stock and stratified sample"), t("HERUS synthetic_buildings_final_growth1pct.csv · {0} 栋 · {1} 户 · {2} 栋分层抽样", "HERUS synthetic_buildings_final_growth1pct.csv · {0} buildings · {1} dwellings · {2} sampled buildings", fmtInt(m.population_buildings), fmtInt(m.population_dwellings), fmtInt(m.sample_buildings))],
      [t("热工与设备", "Thermal model and equipment"), t("ISO 13790 2R2C · WCC α={0} · 随室外与供水温度变化的 Carnot COP", "ISO 13790 2R2C · WCC α={0} · Carnot COP varies with outdoor and supply temperatures", fmt(m.alpha, 2))],
      [t("PV50 装机口径", "PV50 capacity"), t("适宜屋顶面积 × 50% × 0.20 kWp/m²，折合 0.10 kWp/m²，与 HERUS REAL 口径一致。洛桑 HERUS 输入中 9,509 条有屋顶面积与装机记录的样本，反算平均覆盖率为 48.5%。", "Suitable roof area × 50% × 0.20 kWp/m² gives 0.10 kWp/m², following HERUS REAL. In the 9,509 Lausanne HERUS records with roof area and installed capacity, the implied mean coverage is 48.5%.")],
      [t("2R2C 数值校验误差", "2R2C numerical check"), t("空气节点 {0} · 蓄热体 {1}", "Air node {0} · Thermal mass node {1}", error(parity.t_air_K), error(parity.t_mass_K))],
      [t("在室舒适阈值", "Occupied comfort thresholds"), t("冬季在室冷暴露按 <19°C 计算，夏季在室过热按 >28°C 计算。", "Occupied exposure is counted below 19°C in winter and above 28°C in summer.")],
    ];
    $("#study-setup").innerHTML = items.map(([title, text]) =>
      `<div><dt>${esc(title)}</dt><dd>${esc(text)}</dd></div>`
    ).join("");
  }

  function setupControls() {
    $$(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (state.layer === btn.dataset.layer) return;
        switchLayer(btn.dataset.layer);
        window.scrollTo(0, 0);
      });
    });
    $("#ctrl-week").addEventListener("change", (e) => {
      state.week = e.target.value;
      renderActiveLayer();
    });
    $("#ctrl-arm").addEventListener("change", (e) => {
      state.arm = e.target.value;
      renderActiveLayer();
    });

    [
      ["method-geak-tabs", "housing", renderGeak],
      ["method-wcc-tabs", "setpoint", renderWcc],
      ["method-tau-tabs", "tauGroup", renderTauComparison],
      ["method-day-tabs", "season", renderDrDay],
      ["method-wet-tabs", "wetHousing", renderWetSurvey],
    ].forEach(([id, key, render]) => {
      const buttons = $$(`#${id} .seg-btn`);
      buttons.forEach((btn) => btn.addEventListener("click", () => {
        state.method[key] = btn.dataset.value;
        for (const other of buttons) {
          other.classList.toggle("active", other === btn);
          other.setAttribute("aria-pressed", String(other === btn));
        }
        render();
      }));
    });

    // Layer 1 seg controls
    $$("#tradeoff-metric-tabs .seg-btn").forEach((b) => b.addEventListener("click", () => {
      $$("#tradeoff-metric-tabs .seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      state.tradeoffMode = b.dataset.mode;
      renderOverviewTradeoff();
    }));
    $$("#sens-tabs .seg-btn").forEach((b) => b.addEventListener("click", () => {
      $$("#sens-tabs .seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      state.sensMode = b.dataset.sens;
      renderOverviewSensitivity();
    }));

    // Layer 2 spatial controls
    $("#ctrl-spatial-layer").addEventListener("change", (e) => {
      state.spatialLayer = e.target.value;
      renderSpatial();
    });
    $("#ctrl-spatial-sampled-only").addEventListener("change", (e) => {
      state.spatialHighlightInsp = e.target.checked;
      drawSpatialCanvas();
    });

    $("#ctrl-spatial-boundaries").addEventListener("change", (e) => {
      state.spatialShowBoundaries = e.target.checked;
      drawSpatialCanvas();
    });
    setupThermalMap();

    // Layer 3 temporal & equity controls
    $$("#annual-mode-tabs .seg-btn").forEach((b) => b.addEventListener("click", () => {
      $$("#annual-mode-tabs .seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      state.annualMode = b.dataset.mode;
      renderAnnualMonthly();
    }));
    $$("#ts-view-tabs .seg-btn").forEach((b) => b.addEventListener("click", () => {
      $$("#ts-view-tabs .seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      state.tsView = b.dataset.view;
      renderWeeklyTimeseries();
    }));
    $("#ctrl-ts-channel").addEventListener("change", (e) => {
      state.tsChannel = e.target.value;
      renderWeeklyTimeseries();
    });
    $$("#equity-dim-tabs .seg-btn").forEach((b) => b.addEventListener("click", () => {
      $$("#equity-dim-tabs .seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      state.equityDim = b.dataset.dim;
      renderEquity();
    }));

    // Layer 4 inspector controls
    $("#ctrl-insp-egid").addEventListener("change", (e) => {
      loadAndRenderInspector(e.target.value);
    });
    $("#ctrl-insp-day").addEventListener("change", (e) => {
      state.inspDay = e.target.value;
      if (state.inspEgid) loadAndRenderInspector(state.inspEgid);
    });
    ["#flt-search", "#flt-heat", "#flt-class", "#flt-sort", "#flt-insp-only"].forEach((sel) => {
      $(sel).addEventListener("input", renderBuildingsTable);
      $(sel).addEventListener("change", renderBuildingsTable);
    });

    window.addEventListener("resize", () => {
      if (state.layer === "spatial") renderSpatial();
      if (state.layer === "inspector" && state.inspEgid) loadAndRenderInspector(state.inspEgid);
      if (state.layer.startsWith("method-")) renderMethodLayer();
    });
  }

  function switchLayer(layer) {
    state.layer = layer;
    $$(".tab-btn").forEach((b) => {
      const on = b.dataset.layer === layer;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", String(on));
    });
    $$(".layer").forEach((sec) => sec.classList.toggle("active", sec.id === `layer-${layer}`));
    $("#global-controls").hidden = layer.startsWith("method-");
    renderActiveLayer();
  }

  function renderActiveLayer() {
    if (!state.core) return;
    if (state.layer === "overview") renderOverview();
    else if (state.layer === "spatial") renderSpatial();
    else if (state.layer === "temporal") renderTemporal();
    else if (state.layer === "inspector") renderInspectorLayer();
    else if (state.layer.startsWith("method-")) renderMethodLayer();
  }

  /* =========================================================================
   * LAYER 1: OVERVIEW & MECHANISM COMPARISON
   * ========================================================================= */
  function renderOverview() {
    const wk = state.core.weeks[state.week];
    const base = wk.arms.baseline.kpis;
    const cur = wk.arms[state.arm].kpis;
    const pv = cur.pv_50;
    const isSummer = state.week === "summer";
    const armLabel = ARM_META[state.arm].label;

    const evRed = cur.HeatPump.evening_peak_reduction_mw_e;
    const ramp = cur.HeatPump.restart_max_15min_ramp_mw_e;
    const syncRamp = wk.arms.direct_2h_sync.kpis.HeatPump.restart_max_15min_ramp_mw_e;
    const rampComparison = state.arm === "direct_2h_staggered" && syncRamp > 0
      ? t(" · 较同步 2h {0}%", " · {0}% vs. direct 2h sync", fmtSign((ramp / syncRamp - 1) * 100, 0)) : "";

    const comfort = cur.comfort.all;
    const coldAll = comfort.occupied_cold_dwelling_K_h_per_dwelling_day;
    const viol = cur.willingness_violations.share_any_violation;

    $("#overview-kpis").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">${t("热泵晚高峰负荷 · {0}", "Heat pump evening peak · {0}", esc(armLabel))}</div>
        <div class="kpi-val">${fmt(cur.HeatPump.evening_peak_mw_e, 2)}<small>MWₑ</small></div>
        <div class="kpi-sub">${t("基准 {0} MWₑ · 削减", "Baseline {0} MWₑ · reduction", fmt(base.HeatPump.evening_peak_mw_e, 2))} <strong>${fmtSign(evRed, 2)} MWₑ</strong><br>${t("重启最大 15min 爬坡", "Largest 15-minute restart ramp")} <strong>${fmt(ramp, 2)} MWₑ</strong>${rampComparison}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">${t("区域光伏新增消纳 ΔE_reg (PV50)", "Added regional PV use (ΔE_reg)")}</div>
        <div class="kpi-val">${fmtSign(pv.delta_E_reg_mwh, 1)}<small>${t("MWh/周", "MWhₑ/week")}</small></div>
        <div class="kpi-sub">${t("区域消纳率", "Regional PV use")} <strong>${fmtPct(pv.regional_self_consumption)}</strong> ${t("／ 单体自用率", "vs. building self-consumption")} <strong>${fmtPct(pv.private_self_consumption)}</strong><br>${t("净购电节省 {0} MWh", "Net grid import savings {0} MWhₑ", fmtSign(pv.grid_net_import_savings_mwh, 1))}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">${t("热网 CAD 与其他热源（热力单列）", "District heating &amp; other fuels (thermal)")}</div>
        <div class="kpi-val">${fmt(cur.DistrictHeating.energy_mwh_th, 0)}<small>MWhₜₕ</small></div>
        <div class="kpi-sub">${t("区域热网晚峰", "District heating evening peak")} <strong>${fmt(cur.DistrictHeating.evening_peak_mw_th, 2)} MWₜₕ</strong>${t("（削减 {0}）", " (reduction {0})", fmtSign(cur.DistrictHeating.evening_peak_reduction_mw_th, 2))}<br>${t("气/油/木基准周耗热 {0} MWhₜₕ", "Weekly heat from gas, oil and wood {0} MWhₜₕ", fmt(cur.Other.energy_mwh_th, 0))}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">${isSummer ? t("在室显著过热 (&gt;28°C)", "Overheating (&gt;28°C)") : t("在室冷暴露 (&lt;19°C)", "Cold exposure (&lt;19°C)")}</div>
        <div class="kpi-val">${fmt(isSummer ? comfort[HOT28] : coldAll, 2)}<small>${t("K·h/户·日", "K·h/dw·d")}</small></div>
        <div class="kpi-sub">${
          isSummer
            ? `${t("全城最高室温", "Highest indoor temperature")} <strong>${fmt(comfort.maximum_t_air_C, 1)}°C</strong>${t("（基准 {0}°C）", " (baseline {0}°C)", fmt(base.comfort.all.maximum_t_air_C, 1))}`
            : `${t("全城最低室温", "Lowest indoor temperature")} <strong>${fmt(cur.comfort.all.minimum_t_air_C, 1)}°C</strong>${t("（基准 {0}°C）", " (baseline {0}°C)", fmt(base.comfort.all.minimum_t_air_C, 1))}<br>${t("在室均温 {0}°C", "Mean while occupied {0}°C", fmt(cur.comfort.all.occupied_mean_t_air_C, 2))}`
        }</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">${t("居民意愿违背率 &amp; 湿家电转移", "Willingness conflicts &amp; wet appliances")}</div>
        <div class="kpi-val">${fmtPct(viol, 1)}<small>${t("住户", "dwellings")}</small></div>
        <div class="kpi-sub">${t("湿家电转移", "Wet-appliance energy shifted")} <strong>${fmt(cur.appliances.wet_kwh_shifted / 1000, 1)} MWh</strong>${t("（中位推迟 {0} h）", " (median delay {0} h)", fmt(cur.appliances.chore_delay_median_h, 2))}<br>${t("P90 推迟 {0} h · 任务数 {1}", "P90 delay {0} h · {1} cycles", fmt(cur.appliances.chore_delay_p90_h, 1), fmtInt(cur.appliances.moved_tasks))}</div>
      </div>
    `;

    renderOverviewTradeoff();
    renderOverviewSensitivity();
    renderOverviewScorecard();
  }

  function renderOverviewTradeoff() {
    const box = $("#chart-overview-tradeoff");
    const wk = state.core.weeks[state.week];
    const mode = state.tradeoffMode;

    let series = [];
    if (mode === "grid") {
      series = [
        { key: "evPk",  name: t("晚高峰热泵峰值 (17–22h)", "Heat pump evening peak (17–22h)"), color: "#0b6e72", get: (a) => wk.arms[a].kpis.HeatPump.evening_peak_mw_e },
        { key: "rstPk", name: t("重启窗口峰值 (MWₑ)", "Peak at restart (MWₑ)"),      color: "#b87a1c", get: (a) => wk.arms[a].kpis.HeatPump.restart_peak_mw_e },
        { key: "ramp",  name: t("最大 15min 爬坡冲击", "Largest 15-minute ramp"),     color: "#b54826", get: (a) => wk.arms[a].kpis.HeatPump.restart_max_15min_ramp_mw_e },
      ];
    } else if (mode === "pv") {
      series = [
        { key: "privSc", name: t("单体光伏自用率 (%)", "Building PV self-consumption (%)"), color: "#5a6f72", get: (a) => wk.arms[a].kpis.pv_50.private_self_consumption * 100 },
        { key: "regSc",  name: t("区域光伏消纳率 (%)", "Regional PV use (%)"), color: "#0b6e72", get: (a) => wk.arms[a].kpis.pv_50.regional_self_consumption * 100 },
        { key: "dE",     name: t("区域新增消纳 ΔE (×0.2 MWh)", "Added regional PV use ΔE (×0.2 MWh)"), color: "#b87a1c", get: (a) => Math.max(0, wk.arms[a].kpis.pv_50.delta_E_reg_mwh * 0.2), raw: (a) => wk.arms[a].kpis.pv_50.delta_E_reg_mwh },
      ];
    } else {
      const isSummer = state.week === "summer";
      series = [
        { key: "viol", name: t("意愿/容忍度违背率 (%)", "Willingness or tolerance conflicts (%)"), color: "#864a3d", get: (a) => wk.arms[a].kpis.willingness_violations.share_any_violation * 100 },
        { key: "comf", name: isSummer ? t("过热 >28°C ×10 (K·h/户·日)", "Overheating >28°C ×10 (K·h/dw·d)") : t("冷暴露 <19°C ×10 (K·h/户·日)", "Cold exposure <19°C ×10 (K·h/dw·d)"), color: "#b54826",
          get: (a) => (isSummer ? wk.arms[a].kpis.comfort.all[HOT28] : wk.arms[a].kpis.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day) * 10 || 0,
          raw: (a) => isSummer ? wk.arms[a].kpis.comfort.all[HOT28] : wk.arms[a].kpis.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day },
        { key: "wet",  name: t("湿家电转移量 (×0.3 MWh)", "Wet-appliance energy shifted (×0.3 MWh)"), color: "#4d785e", get: (a) => (wk.arms[a].kpis.appliances.wet_kwh_shifted / 1000) * 0.3, raw: (a) => wk.arms[a].kpis.appliances.wet_kwh_shifted / 1000 },
      ];
    }

    const W = 680, H = 272, M = { t: 20, r: 20, b: 42, l: 54 };
    const cw = W - M.l - M.r, ch = H - M.t - M.b;
    const allVals = ARMS.flatMap((a) => series.map((s) => s.get(a)));
    const yMax = niceMax(Math.max(...allVals, 1) * 1.12, 10);
    const yScale = (v) => M.t + ch - (Math.max(0, v) / yMax) * ch;

    box.innerHTML = "";
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}` });
    const tip = makeTooltip(box);

    appendChartLegend(box, series);

    // Y grid
    for (let k = 0; k <= 4; k++) {
      const val = (yMax * k) / 4;
      const y = yScale(val);
      svg.appendChild(svgEl("line", { x1: M.l, y1: y, x2: W - M.r, y2: y, stroke: k === 0 ? "#8da09d" : "#e5ece9", "stroke-width": 1 }));
      svg.appendChild(svgEl("text", { x: M.l - 8, y: y + 4, "text-anchor": "end", fill: "#5a6f72" }, fmt(val, yMax < 10 ? 1 : 0)));
    }

    const groupW = cw / ARMS.length;
    const barW = Math.min(24, (groupW - 24) / series.length);

    ARMS.forEach((arm, gi) => {
      const cx = M.l + gi * groupW + groupW / 2;
      const isSelected = arm === state.arm;
      const bg = svgEl("rect", {
        x: M.l + gi * groupW + 5, y: M.t, width: groupW - 10, height: ch, rx: 6,
        fill: isSelected ? "#e4f2f2" : "transparent",
        stroke: isSelected ? "#0b6e72" : "transparent",
        "stroke-width": 1.2,
        style: "cursor:pointer",
      });
      bg.addEventListener("click", () => {
        state.arm = arm;
        $("#ctrl-arm").value = arm;
        renderOverview();
      });
      svg.appendChild(bg);

      const startX = cx - (series.length * (barW + 4) - 4) / 2;
      series.forEach((s, si) => {
        const val = s.get(arm);
        const y = yScale(val);
        const h = Math.max(1, M.t + ch - y);
        const bx = startX + si * (barW + 4);
        const rect = svgEl("rect", { x: bx, y, width: barW, height: h, rx: 3, fill: s.color, opacity: isSelected ? 1 : 0.84, style: "cursor:pointer" });
        const showTip = (ev) => {
          const rows = series.map((ss) => {
            const rv = ss.raw ? ss.raw(arm) : ss.get(arm);
            const u = mode === "grid" ? "MWₑ" : (ss.key === "dE" ? "MWh" : ss.key === "wet" ? "MWh" : ss.key === "comf" ? t("K·h/户·日", "K·h/dw·d") : "%");
            return `<div class="tt-row"><span><i class="tt-dot" style="background:${ss.color}"></i>${esc(ss.name.split(" (")[0])}</span><strong>${fmt(rv, 2)} ${u}</strong></div>`;
          }).join("");
          tip.innerHTML = `<div class="tt-title">${esc(ARM_META[arm].label)} · ${esc(WEEK_LABELS[state.week])}</div>${rows}`;
          positionTooltip(box, tip, ev.clientX, ev.clientY);
        };
        rect.addEventListener("mousemove", showTip);
        rect.addEventListener("mouseleave", () => { tip.hidden = true; });
        rect.addEventListener("click", () => {
          state.arm = arm;
          $("#ctrl-arm").value = arm;
          renderOverview();
        });
        svg.appendChild(rect);
        const labelVal = s.raw ? s.raw(arm) : val;
        if (h > 14 || labelVal > 0.05) {
          svg.appendChild(svgEl("text", {
            x: bx + barW / 2, y: y - 4, "text-anchor": "middle", fill: "#364c4e", "font-weight": 650,
          }, mode === "social" && s.key === "comf" ? fmt(labelVal, 2) : fmt(labelVal, labelVal >= 100 ? 0 : 1)));
        }
      });

      const label = svgEl("text", {
        x: cx, y: H - 22, "text-anchor": "middle",
        fill: isSelected ? "#0b6e72" : "#3a5153", "font-weight": isSelected ? 700 : 600,
      });
      ARM_META[arm].label.split(/ (?=\()/).forEach((line, i) => {
        label.appendChild(svgEl("tspan", { x: cx, dy: i ? 14 : 0 }, line));
      });
      svg.appendChild(label);
    });

    box.appendChild(svg);
  }

  function renderOverviewSensitivity() {
    const box = $("#chart-overview-sensitivity");
    const sum = $("#sens-summary");
    const sens = state.core.sensitivities;
    const W = 540, H = 250, M = { t: 28, r: 20, b: 44, l: 50 };
    const cw = W - M.l - M.r, ch = H - M.t - M.b;
    box.innerHTML = "";
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}` });
    const tip = makeTooltip(box);

    if (state.sensMode === "alpha") {
      const alphas = ["0.0", "0.25", "1.0"];
      const labels = [t("α = 0.0 (纯气候补偿)", "α = 0.0 (open-loop)"), t("α = 0.25 (主基准)", "α = 0.25 (baseline)"), t("α = 1.0 (全温控阀)", "α = 1.0 (full TRV)")];
      const series = [
        { name: t("5h 停机冷暴露 (K·h/户·日)", "5h stop cold exposure (K·h/dw·d)"), color: "#b54826", get: (a) => sens.alpha_winter[a].direct_5h.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day },
        { name: t("2h 错峰冷暴露 (K·h/户·日)", "Staggered 2h cold exposure (K·h/dw·d)"), color: "#b87a1c", get: (a) => sens.alpha_winter[a].direct_2h_staggered.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day },
        { name: t("5h 重启峰值 (÷5 MWₑ)", "5h restart peak (÷5 MWₑ)"),      color: "#0b6e72", get: (a) => sens.alpha_winter[a].direct_5h.HeatPump.restart_peak_mw_e / 5, raw: (a) => sens.alpha_winter[a].direct_5h.HeatPump.restart_peak_mw_e },
      ];
      drawGroupedMiniBars(svg, box, tip, W, H, M, cw, ch, alphas, labels, series, (a, s) => s.raw ? `${fmt(s.raw(a), 2)} MWₑ` : t("{0} K·h/户·日", "{0} K·h/dw·d", fmt(s.get(a), 2)));
      const c0 = sens.alpha_winter["0.0"].direct_5h.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day;
      const c25 = sens.alpha_winter["0.25"].direct_5h.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day;
      const c1 = sens.alpha_winter["1.0"].direct_5h.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day;
      const r0 = sens.alpha_winter["0.0"].direct_5h.HeatPump.restart_peak_mw_e;
      const r1 = sens.alpha_winter["1.0"].direct_5h.HeatPump.restart_peak_mw_e;
      sum.textContent = t(
        "室温反馈 α 从 0 提高至 0.25 和 1.0 时，5h 停机冷暴露从 {0} 降至 {1} 和 {2} {3}，22:00 重启峰值从 {4} 升至 {5} MWₑ。",
        "As α rises from 0 to 0.25 and 1.0, cold exposure after a 5h stop falls from {0} to {1} and {2} {3}. The 22:00 restart peak rises from {4} to {5} MWₑ.",
        fmt(c0, 2), fmt(c25, 2), fmt(c1, 2), comfortUnit(), fmt(r0, 1), fmt(r1, 1));
    } else {
      const ws = sens.weekend_spring;
      const cats = ["voluntary_dual", "direct_2h_staggered"];
      const labels = [t("自愿双窗口", "Voluntary DR"), t("直接控制 2h 错峰", "Direct 2h (Staggered)")];
      const series = [
        { name: t("关闭周末在家 · 日间湿家电转移 (MWh)", "Without weekend correction · daytime shifting (MWh)"), color: "#5a6f72", get: (c) => ws.false[c].appliances.daytime_pv_wet_kwh_shifted / 1000 },
        { name: t("开启周末在家 · 日间湿家电转移 (MWh)", "With weekend correction · daytime shifting (MWh)"), color: "#0b6e72", get: (c) => ws.true[c].appliances.daytime_pv_wet_kwh_shifted / 1000 },
        { name: t("区域光伏新增吸收 (MWh)", "Added regional PV use (MWh)"),             color: "#b87a1c", get: (c) => ws.true[c].appliances.daytime_regional_wet_pv_gain_kwh / 1000 },
      ];
      drawGroupedMiniBars(svg, box, tip, W, H, M, cw, ch, cats, labels, series, (c, s) => `${fmt(s.get(c), 2)} MWh`);
      const d = ws.enabled_minus_disabled.direct_2h_staggered;
      sum.textContent = t(
        "春季校正周末白日在家后，直控日间湿家电转移增加 {0} MWh，区域光伏消纳增加 {1} MWh，单体光伏自用增加 {2} MWh。",
        "With the spring weekend correction, direct control shifts {0} MWh more wet-appliance load during the day. Regional PV use rises by {1} MWh and building self-consumption by {2} MWh.",
        fmtSign(d.daytime_pv_wet_kwh_shifted / 1000, 2), fmtSign(d.daytime_regional_wet_pv_gain_kwh / 1000, 2),
        fmtSign(d.daytime_private_wet_pv_gain_kwh / 1000, 2));
    }
    box.appendChild(svg);
  }

  function drawGroupedMiniBars(svg, box, tip, W, H, M, cw, ch, cats, labels, series, fmtTip) {
    const vals = cats.flatMap((c) => series.map((s) => s.get(c)));
    const yMax = niceMax(Math.max(...vals, 1) * 1.15, 1);
    appendChartLegend(box, series);
    const ys = (v) => M.t + ch - (Math.max(0, v) / yMax) * ch;

    for (let k = 0; k <= 4; k++) {
      const val = (yMax * k) / 4;
      const y = ys(val);
      svg.appendChild(svgEl("line", { x1: M.l, y1: y, x2: W - M.r, y2: y, stroke: k === 0 ? "#8da09d" : "#e5ece9" }));
      svg.appendChild(svgEl("text", { x: M.l - 7, y: y + 4, "text-anchor": "end", fill: "#5a6f72" }, fmt(val, yMax < 10 ? 1 : 0)));
    }

    const gw = cw / cats.length;
    const bw = Math.min(26, (gw - 26) / series.length);
    cats.forEach((cat, ci) => {
      const cx = M.l + ci * gw + gw / 2;
      const sx = cx - (series.length * (bw + 4) - 4) / 2;
      series.forEach((s, si) => {
        const val = s.get(cat);
        const y = ys(val);
        const h = Math.max(1, M.t + ch - y);
        const bx = sx + si * (bw + 4);
        const r = svgEl("rect", { x: bx, y, width: bw, height: h, rx: 3, fill: s.color });
        r.addEventListener("mousemove", (ev) => {
          const rows = series.map((ss) => `<div class="tt-row"><span><i class="tt-dot" style="background:${ss.color}"></i>${esc(ss.name)}</span><strong>${esc(fmtTip(cat, ss))}</strong></div>`).join("");
          tip.innerHTML = `<div class="tt-title">${esc(labels[ci])}</div>${rows}`;
          positionTooltip(box, tip, ev.clientX, ev.clientY);
        });
        r.addEventListener("mouseleave", () => { tip.hidden = true; });
        svg.appendChild(r);
        svg.appendChild(svgEl("text", { x: bx + bw / 2, y: y - 3, "text-anchor": "middle", fill: "#364c4e", "font-weight": 650 }, fmt(s.raw ? s.raw(cat) : val, (s.raw ? s.raw(cat) : val) >= 100 ? 0 : 1)));
      });
      svg.appendChild(svgEl("text", { x: cx, y: H - 14, "text-anchor": "middle", fill: "#3a5153", "font-weight": 650 }, labels[ci]));
    });
  }

  function appendChartLegend(box, series) {
    const legend = document.createElement("div");
    legend.className = "legend-row";
    legend.innerHTML = series.map(({ name, color }) =>
      `<span><i class="sw" style="background:${color}"></i>${esc(name)}</span>`
    ).join("");
    box.appendChild(legend);
  }

  function renderOverviewScorecard() {
    const wk = state.core.weeks[state.week];
    const rows = ARMS.map((arm) => {
      const k = wk.arms[arm].kpis;
      const pv = k.pv_50;
      const sel = arm === state.arm ? "selected-row" : "";
      return `
        <tr class="clickable ${sel}" data-arm="${arm}">
          <th><span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:${ARM_META[arm].color};margin-right:6px"></span>${esc(ARM_META[arm].label)}</th>
          <td>${fmt(k.HeatPump.energy_mwh_e, 1)}</td>
          <td>${fmt(k.HeatPump.evening_peak_mw_e, 2)}</td>
          <td>${fmt(k.HeatPump.restart_peak_mw_e, 2)}</td>
          <td><strong>${fmt(k.HeatPump.restart_max_15min_ramp_mw_e, 2)}</strong></td>
          <td>${fmt(k.DistrictHeating.evening_peak_mw_th, 2)}</td>
          <td>${fmtSign(pv.delta_E_reg_mwh, 1)}</td>
          <td>${fmtPct(pv.regional_self_consumption)} / ${fmtPct(pv.private_self_consumption)}</td>
          <td>${fmt(k.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day, 2)}</td>
          <td><strong>${fmt(k.comfort.all[HOT28], 2)}</strong></td>
          <td>${fmt(k.appliances.wet_kwh_shifted / 1000, 1)}</td>
          <td>${fmtPct(k.willingness_violations.share_any_violation, 1)}</td>
        </tr>
      `;
    }).join("");
    $("#table-overview-scorecard").innerHTML = `
      <table>
        <thead>
          <tr>
            <th>${t("DR 机制 ({0})", "DR case ({0})", esc(WEEK_LABELS[state.week]))}</th>
            <th>${t("热泵周用电", "Weekly heat pump electricity")}<br>(MWhₑ)</th>
            <th>${t("热泵晚峰", "Heat pump evening peak")}<br>(MWₑ)</th>
            <th>${t("热泵重启峰", "Heat pump restart peak")}<br>(MWₑ)</th>
            <th>${t("重启 15m 爬坡", "15-minute restart ramp")}<br>(MWₑ)</th>
            <th>${t("区域热网晚峰", "District heating evening peak")}<br>(MWₜₕ)</th>
            <th>${t("区域 PV 增量", "Added regional PV use")}<br>ΔE_reg (MWh)</th>
            <th>${t("区域 / 单体", "Regional / building")}<br>${t("光伏消纳率", "PV use")}</th>
            <th>${t("在室冷暴露 &lt;19°C", "Occupied cold exposure &lt;19°C")}<br>${t("(K·h/户·日)", "(K·h/dw·d)")}</th>
            <th>${t("显著过热 &gt;28°C", "Overheating &gt;28°C")}<br>${t("(K·h/户·日)", "(K·h/dw·d)")}</th>
            <th>${t("湿家电转移", "Wet-appliance energy shifted")}<br>(MWh)</th>
            <th>${t("意愿违背", "Willingness conflicts")}<br>${t("(% 住户)", "(% of dwellings)")}</th>
          </tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
    `;
    $$("#table-overview-scorecard tbody tr").forEach((tr) => {
      tr.addEventListener("click", () => {
        state.arm = tr.dataset.arm;
        $("#ctrl-arm").value = state.arm;
        renderOverview();
      });
    });
  }

  /* =========================================================================
   * LAYER 2: LAUSANNE 250M SPATIAL HEATMAP
   * ========================================================================= */
  function spatialSpec(label, field, unit, palette, digits = 1, scale = 1) {
    return {
      label,
      palette,
      get: (grid) => Number.isFinite(grid[field]) ? grid[field] * scale : null,
      fmt: (v) => Number.isFinite(v) ? `${fmt(v, digits)}${unit === "%" ? "" : " "}${unit}` : "—",
    };
  }

  const spatialSpecs = () => ({
    hp_share: spatialSpec(t("热泵渗透率", "Heat pump share"), "hp_share", "%", "teal", 0, 100),
    pv_share: spatialSpec(t("屋顶光伏渗透率", "Rooftop PV share"), "pv_share", "%", "amber", 0, 100),
    dh_share: spatialSpec(t("区域热网渗透率", "District heating share"), "dh_share", "%", "slate", 0, 100),
    winter_peak_shed_kw: spatialSpec(t("冬季错峰热泵削峰 · 17–20h", "Winter staggered HP shed · 17–20h"), "winter_peak_shed_kw", "kWₑ", "teal"),
    winter_hp_shed_5h_kw: spatialSpec(t("冬季 5h 热泵削峰 · 17–22h", "Winter 5h HP shed · 17–22h"), "winter_hp_shed_5h_kw", "kWₑ", "teal"),
    wet_evening_shed_kw: spatialSpec(t("湿家电直控晚峰削减 · 17–22h", "Direct wet-appliance evening shed · 17–22h"), "wet_evening_shed_kw", "kWₑ", "teal", 2),
    wet_shifted_kwh_week: spatialSpec(t("湿家电直控周移峰电量", "Weekly wet-appliance energy shifted · direct"), "wet_shifted_kwh_week", t("kWh/周", "kWh/week"), "teal"),
    winter_cold_kh_per_dw_day: spatialSpec(t("冬季 5h 在室冷暴露 <19°C", "Winter 5h occupied cold exposure <19°C"), "winter_cold_kh_per_dw", comfortUnit(), "terra", 2, 1 / WEEK_DAYS),
    summer_overheat_28_kh_per_dw_day: spatialSpec(t("夏季基准在室过热 >28°C", "Summer baseline occupied overheating >28°C"), "summer_overheat_28_kh_per_dw", comfortUnit(), "terra", 2, 1 / WEEK_DAYS),
    pv_50_annual_mwh: spatialSpec(t("屋顶光伏年发电量 PV50", "Annual rooftop PV output (PV50)"), "pv_50_annual_mwh", "MWh", "amber"),
  });

  function traceMapPolygons(ctx, polygons, project) {
    ctx.beginPath();
    for (const rings of polygons) {
      for (const ring of rings) {
        ring.forEach(([lon, lat], i) => {
          const [x, y] = project(lon, lat);
          if (i === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.closePath();
      }
    }
  }

  function drawCommuneLabels(ctx, communes, project, width, height) {
    const offsets = [[0, 0], [0, -16], [0, 16], [-28, -14], [28, -14],
      [-28, 14], [28, 14], [0, -32], [0, 32], [-44, 0], [44, 0], [-38, 29], [38, 29]];
    const positions = [];
    const byName = new Map(communes.map((commune) => [commune.name, commune]));
    ctx.save();
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    for (const [name, label] of Object.entries(COMMUNE_LABELS)) {
      const commune = byName.get(name);
      if (!commune) continue;
      const [px, py] = project(...commune.centroid);
      if (px < 0 || px > width || py < 0 || py > height) continue;
      const font = `${name === "Lausanne" ? 700 : 600} 12px system-ui, sans-serif`;
      ctx.font = font;
      const half = ctx.measureText(label).width / 2 + 4;
      for (const [dx, dy] of offsets) {
        const x = px + dx, y = py + dy;
        if (x - half < 4 || x + half > width - 4 || y < 10 || y > height - 36) continue;
        if (positions.some((p) => Math.abs(p.x - x) < p.half + half && Math.abs(p.y - y) < 15)) continue;
        positions.push({ x, y, px, py, half, label, font, color: SECTOR_COLORS[commune.sector] || "#5a6f72" });
        break;
      }
    }
    for (const { x, y, px, py } of positions) {
      if (x === px && y === py) continue;
      ctx.beginPath();
      ctx.moveTo(px, py);
      ctx.lineTo(x, y);
      ctx.strokeStyle = "#6b7d7d";
      ctx.lineWidth = 0.7;
      ctx.stroke();
    }
    for (const { x, y, label, font, color } of positions) {
      ctx.font = font;
      ctx.strokeStyle = "#fff";
      ctx.lineWidth = 3.5;
      ctx.lineJoin = "round";
      ctx.strokeText(label, x, y);
      ctx.fillStyle = color;
      ctx.fillText(label, x, y);
    }
    ctx.restore();
  }

  function colorForPalette(palette, t) {
    const u = Math.max(0, Math.min(1, t));
    const stops = {
      teal:  [[234, 244, 243], [134, 198, 198], [11, 110, 114], [10, 58, 66]],
      amber: [[253, 248, 232], [244, 206, 118], [184, 122, 28], [128, 66, 8]],
      terra: [[249, 241, 236], [239, 174, 138], [181, 72, 38],  [112, 24, 28]],
      slate: [[238, 241, 243], [164, 184, 194], [90, 111, 114], [26, 48, 60]],
    }[palette];
    const scaled = u * (stops.length - 1);
    const idx = Math.min(stops.length - 2, Math.floor(scaled));
    const f = scaled - idx;
    const a = stops[idx], b = stops[idx + 1];
    return `rgb(${Math.round(a[0] + (b[0] - a[0]) * f)},${Math.round(a[1] + (b[1] - a[1]) * f)},${Math.round(a[2] + (b[2] - a[2]) * f)})`;
  }

  let spatialWired = false;

  function renderSpatial() {
    $("#spatial-tooltip").hidden = true;
    if (!spatialWired) {
      spatialWired = true;
      const canvas = $("#spatial-canvas");
      const tip = $("#spatial-tooltip");
      canvas.addEventListener("mousemove", (ev) => {
        const g = hitTestGrid(canvas, state.spatialCellsGeom, ev);
        if (g !== state.hoveredGrid) {
          state.hoveredGrid = g;
          drawSpatialCanvas();
        }
        if (!g) { tip.hidden = true; return; }
        const spec = spatialSpecs()[state.spatialLayer];
        const inspHits = g.sampled_egids.filter((id) => state.inspectorSet.has(id)).length;
        tip.innerHTML = `
          <div class="tt-title">${t("网格 ({0}, {1}) · {2}°N, {3}°E", "Cell ({0}, {1}) · {2}°N, {3}°E", g.grid_x, g.grid_y, fmt(g.lat, 4), fmt(g.lon, 4))}</div>
          <div class="tt-row"><span>${esc(spec.label)}</span><strong>${esc(spec.fmt(spec.get(g)))}</strong></div>
          <div class="tt-row"><span>${t("存量建筑 / 住户", "Stock buildings / dwellings")}</span><strong>${t("{0} 栋 / {1} 户", "{0} buildings / {1} dwellings", g.n_buildings, g.n_dwellings)}</strong></div>
          <div class="tt-row"><span>${t("热泵 / 光伏 / 热网", "Heat pumps / PV / district heating")}</span><strong>${fmtPct(g.hp_share, 0)} / ${fmtPct(g.pv_share, 0)} / ${fmtPct(g.dh_share, 0)}</strong></div>
          <div class="tt-row"><span>${t("抽样建筑 / 深度检验", "Sampled / inspectable buildings")}</span><strong>${t("{0} 栋 / {1} 栋", "{0} / {1} buildings", g.sampled_egids.length, inspHits)}</strong></div>
        `;
        positionTooltip($("#spatial-map-stage"), tip, ev.clientX, ev.clientY);
      });
      canvas.addEventListener("mouseleave", () => {
        state.hoveredGrid = null;
        $("#spatial-tooltip").hidden = true;
        drawSpatialCanvas();
      });
      canvas.addEventListener("click", (ev) => {
        const g = hitTestGrid(canvas, state.spatialCellsGeom, ev);
        if (g) {
          state.pinnedGrid = g;
          drawSpatialCanvas();
          renderSpatialDetail(g);
        }
      });
    }
    if (!state.pinnedGrid) {
      // Pick a dense central Lausanne grid with a sampled inspector building by default.
      const preferred = state.core.spatial_grids
        .filter((g) => g.sampled_egids.some((id) => state.inspectorSet.has(id)))
        .sort((a, b) => b.n_dwellings - a.n_dwellings)[0] || state.core.spatial_grids[0];
      state.pinnedGrid = preferred;
    }
    drawSpatialCanvas();
    renderSpatialDetail(state.pinnedGrid);
  }

  function hitTestGrid(canvas, cells, ev) {
    const rect = canvas.getBoundingClientRect();
    const mx = ev.clientX - rect.left, my = ev.clientY - rect.top;
    for (let i = cells.length - 1; i >= 0; i--) {
      const c = cells[i];
      if (mx >= c.x && mx <= c.x + c.w && my >= c.y && my <= c.y + c.h) return c.grid;
    }
    return null;
  }

  function drawGridMap(stage, canvas, grids, spec, {
    min = 0, max, showBoundaries = true, pinned, hovered, highlight,
  }) {
    const W = stage.clientWidth || 820;
    const H = stage.clientHeight || 540;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    if (!grids.length) return [];

    // Coordinate projection using exact LV95 grid_x / grid_y (isotropic!)
    let minGx = Infinity, maxGx = -Infinity, minGy = Infinity, maxGy = -Infinity;
    for (const g of grids) {
      if (g.grid_x < minGx) minGx = g.grid_x;
      if (g.grid_x > maxGx) maxGx = g.grid_x;
      if (g.grid_y < minGy) minGy = g.grid_y;
      if (g.grid_y > maxGy) maxGy = g.grid_y;
    }
    const pad = 28;
    const spanX = (maxGx - minGx + 1);
    const spanY = (maxGy - minGy + 1);
    const cellPx = Math.min((W - 2 * pad) / spanX, (H - 2 * pad - 18) / spanY);
    const offX = (W - spanX * cellPx) / 2;
    const offY = (H - spanY * cellPx) / 2 - 4;

    // WGS84 to LV95 for boundaries so they align with the 250 m grid.
    const lonLatToPx = (lon, lat) => {
      const lp = (lat * 3600 - 169028.66) / 10000;
      const bp = (lon * 3600 - 26782.5) / 10000;
      const e = 2600072.37 + 211455.93 * bp - 10938.51 * bp * lp - 0.36 * bp * lp * lp - 44.54 * bp * bp * bp;
      const n = 1200147.07 + 308807.95 * lp + 3745.25 * bp * bp + 76.63 * lp * lp - 194.56 * bp * bp * lp + 119.79 * lp * lp * lp;
      const gx = e / 250, gy = n / 250;
      return [offX + (gx - minGx) * cellPx, offY + (maxGy + 1 - gy) * cellPx];
    };

    const boundaries = state.core.map_boundaries || {};
    if (boundaries.lake?.length) {
      traceMapPolygons(ctx, boundaries.lake, lonLatToPx);
      ctx.fillStyle = "#dcebf1";
      ctx.fill("evenodd");
      ctx.strokeStyle = "#a0bcc7";
      ctx.lineWidth = 0.9;
      ctx.stroke();
      const [lx, ly] = lonLatToPx(6.60, 46.493);
      if (ly < H - 14 && ly > 14) {
        ctx.fillStyle = "#526e7b";
        ctx.font = "italic 12px system-ui, sans-serif";
        ctx.fillText(t("莱蒙湖", "Lac Léman"), Math.max(12, lx), ly);
      }
    }
    if (showBoundaries && boundaries.context_communes?.length) {
      traceMapPolygons(ctx, boundaries.context_communes.flatMap((commune) => commune.rings), lonLatToPx);
      ctx.strokeStyle = "#c9d4d0";
      ctx.lineWidth = 0.7;
      ctx.stroke();
    }

    // Align cell fills with the LV95 basemap.
    const geom = [];
    const gap = cellPx > 6 ? 0.6 : 0.2;
    for (const g of grids) {
      const x = offX + (g.grid_x - minGx) * cellPx;
      const y = offY + (maxGy - g.grid_y) * cellPx;
      const val = spec.get(g);
      const colorFraction = max > min ? (val - min) / (max - min) : 0.5;
      const highlighted = highlight?.(g);
      ctx.fillStyle = Number.isFinite(val) ? colorForPalette(spec.palette, colorFraction) : "#e4e8e6";
      ctx.globalAlpha = (highlight && !highlighted) ? 0.22 : 0.94;
      ctx.fillRect(x, y, Math.max(1.5, cellPx - gap), Math.max(1.5, cellPx - gap));
      if (highlighted) {
        ctx.globalAlpha = 1;
        ctx.strokeStyle = "#142628";
        ctx.lineWidth = 1.4;
        ctx.strokeRect(x, y, Math.max(1.5, cellPx - gap), Math.max(1.5, cellPx - gap));
      }
      geom.push({ x, y, w: cellPx, h: cellPx, grid: g });
    }
    ctx.globalAlpha = 1;

    if (showBoundaries && boundaries.study_communes?.length) {
      const communes = boundaries.study_communes;
      for (const commune of communes) {
        traceMapPolygons(ctx, commune.rings, lonLatToPx);
        ctx.strokeStyle = SECTOR_COLORS[commune.sector] || "#5a6f72";
        ctx.lineWidth = commune.name === "Lausanne" ? 1.6 : 0.9;
        ctx.stroke();
      }
      drawCommuneLabels(ctx, communes, lonLatToPx, W, H);
    }

    // Highlight pinned & hovered cells
    const drawOutline = (g, stroke, lw) => {
      if (!g) return;
      const x = offX + (g.grid_x - minGx) * cellPx;
      const y = offY + (maxGy - g.grid_y) * cellPx;
      ctx.strokeStyle = stroke;
      ctx.lineWidth = lw;
      ctx.strokeRect(x - 1, y - 1, cellPx + 2, cellPx + 2);
    };
    drawOutline(pinned, "#142628", 2.4);
    drawOutline(hovered, "#b54826", 2.0);

    // Scale bar (2 km = 8 grids)
    const barPx = 8 * cellPx;
    ctx.fillStyle = "rgba(255,255,255,0.86)";
    ctx.fillRect(W - barPx - 28, H - 34, barPx + 18, 24);
    ctx.strokeStyle = "#142628";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(W - barPx - 18, H - 18);
    ctx.lineTo(W - 18, H - 18);
    ctx.stroke();
    ctx.fillStyle = "#142628";
    ctx.font = "600 12px system-ui, sans-serif";
    ctx.fillText("2 km", W - barPx / 2 - 28, H - 22);

    return geom;
  }

  function gridColorLegend(id, spec, min, max, capped) {
    const grad = [0, 0.33, 0.67, 1].map((u) => colorForPalette(spec.palette, u)).join(",");
    $(id).innerHTML = `
      <span>${min === 0 ? "0" : esc(spec.fmt(min))}</span>
      <span class="legend-bar" style="background:linear-gradient(90deg, ${grad})"></span>
      <span>${esc(spec.fmt(max))}${capped ? " (P96+)" : ""}</span>
    `;
  }

  function drawSpatialCanvas() {
    const grids = state.core.spatial_grids;
    const spec = spatialSpecs()[state.spatialLayer];
    const values = grids.map(spec.get).filter(Number.isFinite);
    const sorted = values.slice().sort((a, b) => a - b);
    const p96 = sorted[Math.floor(sorted.length * 0.96)] || 1;
    const share = state.spatialLayer.endsWith("_share");
    const max = share ? 100 : Math.max(p96, 1e-4);
    state.spatialCellsGeom = drawGridMap($("#spatial-map-stage"), $("#spatial-canvas"), grids, spec, {
      max, showBoundaries: state.spatialShowBoundaries, pinned: state.pinnedGrid, hovered: state.hoveredGrid,
      highlight: state.spatialHighlightInsp ? (g) => g.sampled_egids.some((id) => state.inspectorSet.has(id)) : null,
    });
    gridColorLegend("#spatial-legend", spec, 0, max, !share);
    const middle = Math.floor(sorted.length / 2);
    const median = (sorted[middle] + sorted[Math.ceil(sorted.length / 2) - 1]) / 2;
    const mean = values.reduce((a, b) => a + b, 0) / values.length;
    $("#spatial-stats").textContent = t("{0} 个网格 · 中位数 {1} · 均值 {2} · 最大 {3}", "{0} cells · Median {1} · Mean {2} · Max {3}", fmtInt(grids.length), spec.fmt(median), spec.fmt(mean), spec.fmt(sorted[sorted.length - 1]));
    const legend = $("#spatial-boundary-legend");
    const boundaries = state.core.map_boundaries || {};
    legend.hidden = !state.spatialShowBoundaries || !boundaries.study_communes?.length;
    if (!legend.hidden) {
      const missing = boundaries.missing_study_communes || [];
      legend.innerHTML = `<div class="legend-inline" aria-label="${t("研究分区", "Study sectors")}">${Object.entries(SECTOR_COLORS).map(([sector, color]) =>
        `<span><i class="sw" style="background:${color}"></i>${({ Lausanne: t("洛桑", "Lausanne"), East: t("东区", "East"), West: t("西区", "West"), North: t("北区", "North") })[sector]}</span>`
      ).join("")}</div>${missing.length ? `<span class="map-stats">${t("边界数据缺少 {0}", "Missing boundary data for {0}", esc(missing.join(t("、", ", "))))}</span>` : ""}`;
    }
  }

  function renderSpatialDetail(g) {
    if (!g) return;
    // Find sampled buildings in this grid, or nearest inspector buildings if empty
    const inCell = g.sampled_egids.map((id) => state.buildingsByEgid.get(id)).filter(Boolean);
    let listHtml = "";
    if (inCell.length) {
      listHtml = inCell.map((b) => {
        const hasDeep = state.inspectorSet.has(b.egid);
        return `
          <div class="bldg-mini">
            <div>
              <strong>EGID ${esc(b.egid)}</strong> ${heatTag(b.heatingSystem, b.raw_heating_system)}<br>
              <span style="color:#5a6f72">${t("{0} · {1} 户 · {2} · {3}", "{0} · {1} dwellings · {2} · {3}", esc(CLASS_LABELS[b.dwelling_class] || b.dwelling_class), b.dwellings, esc(b.era), b.pvAdopted ? t("有PV", "With PV") : t("无PV", "No PV"))}</span>
            </div>
            ${hasDeep ? `<button class="btn-jump" data-egid="${esc(b.egid)}">${t("深度检验 →", "Inspect building →")}</button>` : `<span class="tag tag-other">${t("在 480 表中", "In the 480-building table")}</span>`}
          </div>
        `;
      }).join("");
    } else {
      // Nearest 3 inspector buildings
      const nearest = state.core.inspector_index
        .map((item) => {
          const b = state.buildingsByEgid.get(item.egid);
          const dist = Math.hypot((b.lat - g.lat) * 111100, (b.lon - g.lon) * 76400);
          return { b, dist };
        })
        .sort((a, b) => a.dist - b.dist)
        .slice(0, 3);
      listHtml = `<p class="sub">${t("该网格指标由 480 栋同分层均值回填（无直接抽样建筑）。邻近可深度检验建筑：", "Estimates use averages from the same sample strata. Nearby inspectable buildings are listed below.")}</p>` +
        nearest.map(({ b, dist }) => `
          <div class="bldg-mini">
            <div>
              <strong>EGID ${esc(b.egid)}</strong> (${fmt(dist, 0)}m) ${heatTag(b.heatingSystem, b.raw_heating_system)}<br>
              <span style="color:#5a6f72">${t("{0} · {1} 户 · {2}", "{0} · {1} dwellings · {2}", esc(CLASS_LABELS[b.dwelling_class] || b.dwelling_class), b.dwellings, esc(b.era))}</span>
            </div>
            <button class="btn-jump" data-egid="${esc(b.egid)}">${t("深度检验 →", "Inspect building →")}</button>
          </div>
        `).join("");
    }

    $("#spatial-detail-body").innerHTML = `
      <div class="side-title">${t("网格 ({0}, {1}) · {2}°N, {3}°E", "Cell ({0}, {1}) · {2}°N, {3}°E", g.grid_x, g.grid_y, fmt(g.lat, 4), fmt(g.lon, 4))}</div>
      <div class="side-kv-grid">
        <div class="side-kv"><div class="k">${t("存量建筑 / 住户", "Stock buildings / dwellings")}</div><div class="v">${t("{0} 栋 · {1} 户", "{0} buildings · {1} dwellings", g.n_buildings, g.n_dwellings)}</div></div>
        <div class="side-kv"><div class="k">${t("新建建筑比例 (2050)", "New building share (2050)")}</div><div class="v">${fmtPct(g.new_share, 0)}</div></div>
        <div class="side-kv"><div class="k">${t("热泵渗透率 (HP)", "Heat pump share (HP)")}</div><div class="v">${fmtPct(g.hp_share, 1)}</div></div>
        <div class="side-kv"><div class="k">${t("屋顶光伏渗透率 (PV)", "Rooftop PV share")}</div><div class="v">${fmtPct(g.pv_share, 1)}</div></div>
        <div class="side-kv"><div class="k">${t("区域热网渗透率 (DH)", "District heating share (DH)")}</div><div class="v">${fmtPct(g.dh_share, 1)}</div></div>
        ${[
          "winter_peak_shed_kw", "winter_hp_shed_5h_kw", "wet_evening_shed_kw", "wet_shifted_kwh_week",
          "winter_cold_kh_per_dw_day", "summer_overheat_28_kh_per_dw_day",
          "pv_50_annual_mwh",
        ].map((key) => {
          const spec = spatialSpecs()[key];
          return `<div class="side-kv"><div class="k">${esc(spec.label)}</div><div class="v">${esc(spec.fmt(spec.get(g)))}</div></div>`;
        }).join("")}
      </div>
      <h3 class="side-title">${t("抽样建筑", "Sampled buildings")}</h3>
      <div class="bldg-mini-list">${listHtml}</div>
    `;
    $$("#spatial-detail-body .btn-jump").forEach((btn) => {
      btn.addEventListener("click", () => jumpToInspector(btn.dataset.egid));
    });
  }

  /* =========================================================================
   * LAYER 3: ANNUAL, WEEKLY 15-MIN TIMESERIES & EQUITY
   * ========================================================================= */
  function renderTemporal() {
    renderAnnualMonthly();
    renderWeeklyTimeseries();
    renderEquity();
  }

  function renderAnnualMonthly() {
    const box = $("#chart-annual-monthly");
    const sum = $("#annual-summary");
    const monthly = state.core.annual_baseline.monthly;
    const total = state.core.annual_baseline.total;
    const months = Array.from({ length: 12 }, (_, i) => String(i + 1));
    const W = 600, H = 310, M = { t: 30, r: 22, b: 40, l: 52 };
    const cw = W - M.l - M.r, ch = H - M.t - M.b;

    box.innerHTML = "";
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}` });
    const tip = makeTooltip(box);

    if (state.annualMode === "electric") {
      const stacks = [
        { key: "non_hvac_mwh_e",   name: t("非暖通基础电", "Non-HVAC elec"), color: "#8ba4a8" },
        { key: "hp_heating_mwh_e", name: t("热泵供暖电", "HP heating"),   color: "#0b6e72" },
        { key: "hp_cooling_mwh_e", name: t("热泵制冷电", "HP cooling"),   color: "#b54826" },
      ];
      const maxLoad = Math.max(...months.map((m) => (monthly[m].total_electric_mwh_e) / 1000));
      const maxPV = Math.max(...months.map((m) => monthly[m].pv_50.generation_mwh / 1000));
      const yMax = niceMax(Math.max(maxLoad, maxPV) * 1.12, 10);
      const yScale = (v) => M.t + ch - (v / yMax) * ch;

      // Legend
      [...stacks, { name: t("屋顶光伏 PV (50%)", "Rooftop PV (50%)"), color: "#b87a1c", line: true }].forEach((s, i) => {
        const gx = M.l + i * 134;
        if (s.line) {
          svg.appendChild(svgEl("line", { x1: gx, y1: 11, x2: gx + 14, y2: 11, stroke: s.color, "stroke-width": 2.4 }));
        } else {
          svg.appendChild(svgEl("rect", { x: gx, y: 6, width: 9, height: 9, rx: 2, fill: s.color }));
        }
        svg.appendChild(svgEl("text", { x: gx + (s.line ? 18 : 13), y: 14, fill: "#486062", "font-weight": 600, "font-size": 11 }, s.name));
      });

      for (let k = 0; k <= 4; k++) {
        const val = (yMax * k) / 4;
        const y = yScale(val);
        svg.appendChild(svgEl("line", { x1: M.l, y1: y, x2: W - M.r, y2: y, stroke: k === 0 ? "#8da09d" : "#e5ece9" }));
        svg.appendChild(svgEl("text", { x: M.l - 7, y: y + 4, "text-anchor": "end", fill: "#5a6f72" }, `${fmt(val, 0)}`));
      }
      svg.appendChild(svgEl("text", { x: 14, y: M.t + ch / 2, fill: "#5a6f72", transform: `rotate(-90 14 ${M.t + ch / 2})`, "text-anchor": "middle" }, t("月度电量 (GWhₑ)", "Monthly electricity (GWhₑ)")));

      const stepW = cw / 12, barW = stepW * 0.56;
      const pv50Pts = [];
      months.forEach((m, i) => {
        const row = monthly[m];
        const cx = M.l + i * stepW + stepW / 2;
        let acc = 0;
        for (const s of stacks) {
          const v = row[s.key] / 1000;
          const y1 = yScale(acc + v), y0 = yScale(acc);
          svg.appendChild(svgEl("rect", { x: cx - barW / 2, y: y1, width: barW, height: Math.max(0, y0 - y1), fill: s.color }));
          acc += v;
        }
        pv50Pts.push(`${cx},${yScale(row.pv_50.generation_mwh / 1000)}`);

        const hit = svgEl("rect", { x: M.l + i * stepW, y: M.t, width: stepW, height: ch, fill: "transparent", style: "cursor:crosshair" });
        hit.addEventListener("mousemove", (ev) => {
          const pvObj = row.pv_50;
          tip.innerHTML = `
            <div class="tt-title">${t("{0} 月 · 全城电力与光伏平衡", "Month {0} · City electricity and PV balance", m)}</div>
            <div class="tt-row"><span>${t("总用电负荷", "Total electricity demand")}</span><strong>${fmt(row.total_electric_mwh_e / 1000, 2)} GWhₑ</strong></div>
            <div class="tt-row"><span>${t("其中热泵供暖 / 制冷", "Heat pump heating / cooling")}</span><strong>${fmt(row.hp_heating_mwh_e / 1000, 2)} / ${fmt(row.hp_cooling_mwh_e / 1000, 3)}</strong></div>
            <div class="tt-row"><span>${t("屋顶光伏 PV (50%)", "Rooftop PV (50%)")}</span><strong>${fmt(pvObj.generation_mwh / 1000, 2)} GWh</strong></div>
            <div class="tt-row"><span>${t("区域消纳率／单体自用率", "Regional PV use vs. building self-consumption")}</span><strong>${fmtPct(pvObj.regional_self_consumption)} / ${fmtPct(pvObj.private_self_consumption)}</strong></div>
          `;
          positionTooltip(box, tip, ev.clientX, ev.clientY);
        });
        hit.addEventListener("mouseleave", () => { tip.hidden = true; });
        svg.appendChild(hit);
        svg.appendChild(svgEl("text", { x: cx, y: H - 14, "text-anchor": "middle", fill: "#486062", "font-weight": 600 }, t("{0}月", "{0}", m)));
      });
      svg.appendChild(svgEl("polyline", { points: pv50Pts.join(" "), fill: "none", stroke: "#b87a1c", "stroke-width": 2.6 }));

      const pvTot = total.pv_50;
      sum.innerHTML = `
        <span>${t("全年总用电", "Annual electricity use")} <strong>${fmt(total.total_electric_mwh_e / 1000, 1)} GWhₑ</strong>${t("（热泵供暖 {0} · 制冷 {1} · 非暖通 {2}）", " (heat pump heating {0} · cooling {1} · non-HVAC {2})", fmt(total.hp_heating_mwh_e / 1000, 1), fmt(total.hp_cooling_mwh_e / 1000, 2), fmt(total.non_hvac_mwh_e / 1000, 1))}</span>
        <span>${t("PV50 发电", "PV50 generation")} <strong>${fmt(pvTot.generation_mwh / 1000, 1)} GWh</strong> ${t("· 区域消纳率", "· Regional PV use")} <strong>${fmtPct(pvTot.regional_self_consumption)}</strong> ${t("／ 单体自用率", "vs. building self-consumption")} <strong>${fmtPct(pvTot.private_self_consumption)}</strong></span>
      `;
    } else {
      const stacks = [
        { key: "dh_mwh_th",    name: t("区域热网 (GWhₜₕ)", "District heating (GWhₜₕ)"),     color: "#b87a1c" },
        { key: "other_mwh_th", name: t("气/油/木热源 (GWhₜₕ)", "Gas/oil/wood (GWhₜₕ)"), color: "#8b9da0" },
        { key: "hp_heating_mwh_e", name: t("热泵供暖用电 (GWhₑ)", "HP electricity (GWhₑ)"), color: "#0b6e72" },
      ];
      const yMax = niceMax(Math.max(...months.map((m) => (monthly[m].dh_mwh_th + monthly[m].other_mwh_th + monthly[m].hp_heating_mwh_e) / 1000)) * 1.1, 20);
      const yScale = (v) => M.t + ch - (v / yMax) * ch;
      stacks.forEach((s, i) => {
        const gx = M.l + i * 182;
        svg.appendChild(svgEl("rect", { x: gx, y: 6, width: 9, height: 9, rx: 2, fill: s.color }));
        svg.appendChild(svgEl("text", { x: gx + 14, y: 14, fill: "#486062", "font-weight": 600, "font-size": 11 }, s.name));
      });
      for (let k = 0; k <= 4; k++) {
        const val = (yMax * k) / 4;
        const y = yScale(val);
        svg.appendChild(svgEl("line", { x1: M.l, y1: y, x2: W - M.r, y2: y, stroke: k === 0 ? "#8da09d" : "#e5ece9" }));
        svg.appendChild(svgEl("text", { x: M.l - 7, y: y + 4, "text-anchor": "end", fill: "#5a6f72" }, fmt(val, 0)));
      }
      const stepW = cw / 12, barW = stepW * 0.56;
      months.forEach((m, i) => {
        const row = monthly[m];
        const cx = M.l + i * stepW + stepW / 2;
        let acc = 0;
        for (const s of stacks) {
          const v = row[s.key] / 1000;
          svg.appendChild(svgEl("rect", { x: cx - barW / 2, y: yScale(acc + v), width: barW, height: Math.max(0, yScale(acc) - yScale(acc + v)), fill: s.color }));
          acc += v;
        }
        const hit = svgEl("rect", { x: M.l + i * stepW, y: M.t, width: stepW, height: ch, fill: "transparent" });
        hit.addEventListener("mousemove", (ev) => {
          tip.innerHTML = `
            <div class="tt-title">${t("{0} 月 · 分热源供暖量", "Month {0} · Heating by system", m)}</div>
            <div class="tt-row"><span>${t("热泵供暖用电", "Heat pump heating electricity")}</span><strong>${fmt(row.hp_heating_mwh_e / 1000, 2)} GWhₑ</strong></div>
            <div class="tt-row"><span>${t("区域热网供热", "District heat delivered")}</span><strong>${fmt(row.dh_mwh_th / 1000, 2)} GWhₜₕ</strong></div>
            <div class="tt-row"><span>${t("气/油/木供热", "Heat from gas, oil and wood")}</span><strong>${fmt(row.other_mwh_th / 1000, 2)} GWhₜₕ</strong></div>
          `;
          positionTooltip(box, tip, ev.clientX, ev.clientY);
        });
        hit.addEventListener("mouseleave", () => { tip.hidden = true; });
        svg.appendChild(hit);
        svg.appendChild(svgEl("text", { x: cx, y: H - 14, "text-anchor": "middle", fill: "#486062", "font-weight": 600 }, t("{0}月", "{0}", m)));
      });
      sum.innerHTML = `
        <span>${t("全年热泵供暖用电", "Annual heat pump heating electricity")} <strong>${fmt(total.hp_heating_mwh_e / 1000, 1)} GWhₑ</strong></span>
        <span>${t("区域热网", "District heating")} <strong>${fmt(total.dh_mwh_th / 1000, 1)} GWhₜₕ</strong></span>
        <span>${t("化石与木质热源", "Gas, oil and wood heat")} <strong>${fmt(total.other_mwh_th / 1000, 1)} GWhₜₕ</strong>${t("（燃气 {0} · 燃油 {1} · 木质 {2}）", " (gas {0} · oil {1} · wood {2})", fmt(total.other_by_raw_heating_system.Gas / 1000, 1), fmt(total.other_by_raw_heating_system.Oil / 1000, 1), fmt(total.other_by_raw_heating_system.Wood / 1000, 1))}</span>
      `;
    }
    box.appendChild(svg);
  }

  function foldDiurnal(arr) {
    const out = new Array(96).fill(0);
    for (let i = 0; i < arr.length; i++) out[i % 96] += arr[i];
    const days = arr.length / 96;
    return out.map((v) => v / days);
  }

  function renderWeeklyTimeseries() {
    const box = $("#chart-weekly-ts");
    const leg = $("#weekly-ts-legend");
    const wk = state.core.weeks[state.week];
    const isDiurnal = state.tsView === "diurnal";
    const chKey = state.tsChannel;

    const getArr = (arm, field) => {
      const raw = wk.arms[arm].timeseries_15min[field];
      return isDiurnal ? foldDiurnal(raw) : raw;
    };
    const sumArr = (a, b) => a.map((v, i) => v + b[i]);

    let lines = [];
    let yUnit = "MWₑ";
    const isTemp = chKey === "temp";

    if (chKey === "hp_total") {
      yUnit = "MWₑ";
      lines = ARMS.map((arm) => ({
        name: ARM_META[arm].label,
        color: ARM_META[arm].color,
        dash: ARM_META[arm].dash,
        width: arm === state.arm ? 2.6 : 1.7,
        data: sumArr(getArr(arm, "hp_elec_mw"), getArr(arm, "cool_elec_mw")),
      }));
    } else if (chKey === "total_pv") {
      yUnit = "MWₑ";
      lines = [
        { name: t("基准总用电", "Baseline total electricity"), color: "#0b6e72", dash: "5,4", width: 1.8, data: getArr("baseline", "total_elec_mw") },
        { name: t("{0} 总用电", "{0} · Total electricity", ARM_META[state.arm].label), color: "#b54826", dash: "", width: 2.5, data: getArr(state.arm, "total_elec_mw") },
        { name: t("屋顶光伏 PV (50%)", "Rooftop PV (50%)"), color: "#b87a1c", dash: "", width: 2.1, fill: "rgba(199,130,27,0.14)", data: getArr("baseline", "pv_50_mw") },
      ];
    } else if (chKey === "wet") {
      yUnit = "MWₑ";
      lines = ["baseline", "voluntary_dual", "direct_2h_staggered"].map((arm) => ({
        name: ARM_META[arm].label,
        color: ARM_META[arm].color,
        dash: ARM_META[arm].dash,
        width: arm === "direct_2h_staggered" ? 2.4 : 1.9,
        data: getArr(arm, "wet_mw"),
      }));
    } else if (chKey === "dh") {
      yUnit = "MWₜₕ";
      lines = ARMS.map((arm) => ({
        name: ARM_META[arm].label,
        color: ARM_META[arm].color,
        dash: ARM_META[arm].dash,
        width: arm === state.arm ? 2.5 : 1.6,
        data: getArr(arm, "dh_th_mw"),
      }));
    } else {
      yUnit = "°C";
      lines = [
        { name: t("{0} · 热泵均温", "{0} · Heat pump mean temperature", ARM_META[state.arm].label), color: "#0b6e72", dash: "", width: 2.4, data: getArr(state.arm, "mean_t_air_hp") },
        { name: t("{0} · 热网均温", "{0} · District heating mean temperature", ARM_META[state.arm].label), color: "#b87a1c", dash: "", width: 2.0, data: getArr(state.arm, "mean_t_air_dh") },
        { name: t("{0} · 其他热源均温", "{0} · Other heating mean temperature", ARM_META[state.arm].label), color: "#b54826", dash: "", width: 2.0, data: getArr(state.arm, "mean_t_air_other") },
        { name: t("基准 · 热泵均温", "Baseline · Heat pump mean temperature"), color: "#0b6e72", dash: "4,4", width: 1.4, data: getArr("baseline", "mean_t_air_hp") },
      ];
    }

    const n = lines[0].data.length;
    const tOut = getArr("baseline", "t_out_C");
    const timestamps = wk.arms.baseline.timeseries_15min.timestamps;

    const W = 680, H = 310, M = { t: 18, r: 18, b: 36, l: 50 };
    const cw = W - M.l - M.r, ch = H - M.t - M.b;
    const flat = lines.flatMap((l) => l.data);
    const [yMin, yMax] = isTemp ? temperatureRange(flat) : [0, niceMax(Math.max(...flat, 1) * 1.12, 2)];
    const xScale = (i) => M.l + (i / (n - 1)) * cw;
    const yScale = (v) => M.t + ch - ((v - yMin) / Math.max(yMax - yMin, 1e-6)) * ch;

    box.innerHTML = "";
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}` });
    const tip = makeTooltip(box);

    // Highlight PV (10-15) and Evening (17-22) bands
    const nDays = isDiurnal ? 1 : 7;
    for (let d = 0; d < nDays; d++) {
      const sPv = d * 96 + 40, ePv = d * 96 + 60;
      const sEv = d * 96 + 68, eEv = d * 96 + 88;
      svg.appendChild(svgEl("rect", { x: xScale(sPv), y: M.t, width: xScale(ePv) - xScale(sPv), height: ch, fill: "rgba(253, 240, 206, 0.52)" }));
      svg.appendChild(svgEl("rect", { x: xScale(sEv), y: M.t, width: xScale(eEv) - xScale(sEv), height: ch, fill: "rgba(250, 224, 214, 0.48)" }));
    }

    // Y grid
    for (let k = 0; k <= 4; k++) {
      const val = yMin + ((yMax - yMin) * k) / 4;
      const y = yScale(val);
      svg.appendChild(svgEl("line", { x1: M.l, y1: y, x2: W - M.r, y2: y, stroke: k === 0 ? "#8da09d" : "#e5ece9" }));
      svg.appendChild(svgEl("text", { x: M.l - 7, y: y + 4, "text-anchor": "end", fill: "#5a6f72" }, fmt(val, isTemp || yMax < 10 ? 1 : 0)));
    }
    if (isTemp) drawTemperatureReference(svg, yMin, yMax, yScale, M.l, W - M.r);

    // X ticks
    if (isDiurnal) {
      for (let h = 0; h <= 24; h += 3) {
        const idx = Math.min(n - 1, h * 4);
        const x = xScale(idx);
        svg.appendChild(svgEl("line", { x1: x, y1: M.t + ch, x2: x, y2: M.t + ch + 4, stroke: "#8da09d" }));
        svg.appendChild(svgEl("text", { x, y: H - 14, "text-anchor": "middle", fill: "#486062" }, `${String(h).padStart(2, "0")}:00`));
      }
    } else {
      for (let d = 0; d < 7; d++) {
        const x = xScale(d * 96);
        svg.appendChild(svgEl("line", { x1: x, y1: M.t, x2: x, y2: M.t + ch, stroke: "#dce4e1", "stroke-dasharray": "2,3" }));
        svg.appendChild(svgEl("text", { x: x + cw / 14, y: H - 14, "text-anchor": "middle", fill: "#486062" }, timestamps[d * 96].slice(5, 10)));
      }
    }

    // Lines
    for (const l of lines) {
      const pts = l.data.map((v, i) => `${xScale(i).toFixed(1)},${yScale(v).toFixed(1)}`).join(" ");
      if (l.fill) {
        const area = `${xScale(0).toFixed(1)},${yScale(yMin).toFixed(1)} ${pts} ${xScale(n - 1).toFixed(1)},${yScale(yMin).toFixed(1)}`;
        svg.appendChild(svgEl("polygon", { points: area, fill: l.fill }));
      }
      svg.appendChild(svgEl("polyline", { points: pts, fill: "none", stroke: l.color, "stroke-width": l.width, "stroke-dasharray": l.dash || "" }));
    }

    // Interactive crosshair
    const vline = svgEl("line", { x1: M.l, y1: M.t, x2: M.l, y2: M.t + ch, stroke: "#142628", "stroke-width": 1, "stroke-dasharray": "3,2", opacity: 0 });
    svg.appendChild(vline);
    const overlay = svgEl("rect", { x: M.l, y: M.t, width: cw, height: ch, fill: "transparent", style: "cursor:crosshair" });
    overlay.addEventListener("mousemove", (ev) => {
      const rect = svg.getBoundingClientRect();
      const relX = ((ev.clientX - rect.left) / rect.width) * W - M.l;
      const idx = Math.max(0, Math.min(n - 1, Math.round((relX / cw) * (n - 1))));
      const x = xScale(idx);
      vline.setAttribute("x1", x);
      vline.setAttribute("x2", x);
      vline.setAttribute("opacity", 0.85);
      const tLabel = isDiurnal
        ? t("日均 {0}:{1}", "Mean day {0}:{1}", String(Math.floor(idx / 4)).padStart(2, "0"), String((idx % 4) * 15).padStart(2, "0"))
        : timestamps[idx].replace("T", " ").slice(5, 16);
      const rows = lines.map((l) => `<div class="tt-row"><span><i class="tt-dot" style="background:${l.color}"></i>${esc(l.name)}</span><strong>${fmt(l.data[idx], 2)} ${yUnit}</strong></div>`).join("");
      tip.innerHTML = `<div class="tt-title">${t("{0} · 室外 {1}°C", "{0} · Outdoors {1}°C", esc(tLabel), fmt(tOut[idx], 1))}</div>${rows}`;
      positionTooltip(box, tip, ev.clientX, ev.clientY);
    });
    overlay.addEventListener("mouseleave", () => {
      vline.setAttribute("opacity", 0);
      tip.hidden = true;
    });
    svg.appendChild(overlay);
    box.appendChild(svg);

    leg.innerHTML = lines.map((l) =>
      `<span><i class="sw" style="background:${l.dash ? "transparent" : l.color};border-top:${l.dash ? `2px dashed ${l.color}` : "none"};height:${l.dash ? 0 : 3}px"></i>${esc(l.name)}</span>`
    ).join("") + `<span><i class="sw" style="background:rgba(253,240,206,0.9);height:10px"></i>${t("10–15h 光伏窗", "10–15h solar window")}</span><span><i class="sw" style="background:rgba(250,224,214,0.9);height:10px"></i>${t("17–22h 晚峰窗", "17–22h evening window")}</span>`;
  }

  function renderEquity() {
    const dim = state.equityDim;
    const wk = state.week;
    const isSummer = wk === "summer";
    const groups = new Map();

    const labelFor = (val) => {
      if (dim === "heatingSystem") return HEAT_LABELS[val] || val;
      if (dim === "dwelling_class") return CLASS_LABELS[val] || val;
      if (dim === "is_new_build") return val ? t("2050 新建建筑", "New by 2050") : t("存量既有建筑", "Existing stock");
      if (dim === "pvAdopted") return val ? t("已安装屋顶光伏", "With rooftop PV") : t("无光伏建筑", "No rooftop PV");
      return String(val);
    };

    const arms = ["voluntary_dual", state.arm, "direct_5h"];
    const primaryField = isSummer ? "hot_28_K_h_per_dw_day" : "cold_K_h_per_dw_day";
    for (const row of state.core.equity) {
      const key = String(row[dim]);
      if (!groups.has(key)) {
        groups.set(key, {
          label: labelFor(row[dim]), dw: 0,
          exposures: arms.map(() => 0),
          volViol: 0, dirViol: 0, dirWet: 0, dirDelay: 0,
        });
      }
      const g = groups.get(key);
      const dw = row.weighted_dwellings;
      const week = row.weeks[wk];
      g.dw += dw;
      arms.forEach((arm, i) => {
        g.exposures[i] += (week[arm][primaryField] ?? NaN) * dw;
      });
      const selected = week[state.arm];
      g.volViol += week.voluntary_dual.share_willingness_violation * dw;
      g.dirViol += selected.share_willingness_violation * dw;
      g.dirWet += selected.wet_kwh_shifted;
      g.dirDelay += selected.chore_delay_h_per_dw * dw;
    }

    const items = Array.from(groups.values()).map((g) => ({
      ...g,
      exposures: g.exposures.map((value) => value / g.dw),
      volViolShare: g.volViol / g.dw,
      dirViolShare: g.dirViol / g.dw,
      dirDelayAvg: g.dirDelay / g.dw,
    }));

    const cmpArmLabel = ARM_META[state.arm].label;
    const box = $("#chart-equity-bars");
    const W = 560, H = 285, M = { t: 28, r: 18, b: 50, l: 48 };
    const cw = W - M.l - M.r, ch = H - M.t - M.b;
    box.innerHTML = "";
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}` });
    const tip = makeTooltip(box);

    const threshold = isSummer ? ">28°C" : "<19°C";
    const series = [
      { name: t("自愿双窗口", "Voluntary DR"), color: "#4d785e" },
      { name: cmpArmLabel, color: "#b87a1c" },
      { name: t("5h 停机", "5h stop"), color: "#b54826" },
    ].map((item, index) => ({
      ...item, name: `${item.name} · ${threshold}`, index,
      get: (it) => Number.isFinite(it.exposures[index]) ? it.exposures[index] : 0,
    }));
    drawGroupedMiniBars(svg, box, tip, W, H, M, cw, ch, items, items.map((i) => i.label), series, (it, s) => `${fmt(it.exposures[s.index], 2)} ${comfortUnit()}`);
    box.appendChild(svg);

    const exposureHeader = isSummer ? "&gt;28°C" : "&lt;19°C";
    $("#table-equity").innerHTML = `
      <table>
        <caption>${t("在室暴露（{0}）", "Occupied exposure ({0})", comfortUnit())}</caption>
        <thead>
          <tr>
            <th>${t("群体维度 ({0})", "Group ({0})", esc(WEEK_LABELS[wk]))}</th>
            <th>${t("代表住户", "Weighted dwellings")}</th>
            <th>${t("自愿双窗口", "Voluntary DR")}<br>${exposureHeader}</th>
            <th>${esc(cmpArmLabel)}<br>${exposureHeader}</th>
            <th>${t("5h 停机", "5h stop")}<br>${exposureHeader}</th>
            <th>${t("自愿 / 选定臂", "Voluntary / selected case")}<br>${t("意愿违背率", "Willingness conflicts")}</th>
            <th>${t("湿家电转移", "Wet-appliance energy shifted")}<br>(MWh)</th>
            <th>${t("每户家务推迟", "Chore delay per dwelling")}<br>${t("(h/户·周)", "(h/dw·wk)")}</th>
          </tr>
        </thead>
        <tbody>
          ${items.map((it) => `
            <tr>
              <th>${esc(it.label)}</th>
              <td>${fmtInt(it.dw)}</td>
              ${it.exposures.map((value) => `<td><strong>${fmt(value, 2)}</strong></td>`).join("")}
              <td>${fmtPct(it.volViolShare, 1)} / <strong>${fmtPct(it.dirViolShare, 1)}</strong></td>
              <td>${fmt(it.dirWet / 1000, 1)}</td>
              <td>${fmt(it.dirDelayAvg, 2)}</td>
            </tr>
          `).join("")}
        </tbody>
      </table>
    `;
  }

  /* =========================================================================
   * LAYER 4: SINGLE-BUILDING DEEP INSPECTOR + 480-BUILDING TABLE
   * ========================================================================= */
  function inspectorSelectionLabel(key) {
    if (key.startsWith("near_district:")) {
      return t("邻近街区 {0}", "Near district {0}", key.slice("near_district:".length));
    }
    return {
      stratum: t("分层代表", "Stratum representative"),
      top_summer_overheating: t("夏季高过热", "High summer overheating"),
      top_winter_cold: t("冬季高冷暴露", "High winter cold exposure"),
    }[key] || key;
  }

  function setupInspectorPicker() {
    const idx = state.core.inspector_index;
    const sel = $("#ctrl-insp-egid");
    sel.innerHTML = idx.map((it) => {
      const tag = it.selection.length ? inspectorSelectionLabel(it.selection[0]) : "";
      return `<option value="${esc(it.egid)}">${esc(it.egid)} · ${esc(HEAT_LABELS[it.heatingSystem])} · ${esc(it.era)}${tag ? ` · ${esc(tag)}` : ""}</option>`;
    }).join("");

    const pick = (pred) => idx.find(pred);
    const summerHot = (egid) => state.buildingsByEgid.get(egid)?.summer?.baseline.occupied_hot_28_K_h_per_dw ?? -1;
    const hottest = idx.reduce((best, item) => !best || summerHot(item.egid) > summerHot(best.egid) ? item : best, null);
    const quick = [
      { label: t("冬季冷暴露 · 热泵", "Winter cold exposure · Heat pump"), item: pick((x) => x.selection.includes("top_winter_cold") && x.heatingSystem === "HeatPump") || pick((x) => x.selection.includes("top_winter_cold")) },
      { label: t("冬季冷暴露 · 最高", "Highest winter cold exposure"),      item: pick((x) => x.selection.includes("top_winter_cold")) },
      { label: t("检验建筑中夏季过热最高 (>28°C)", "Highest inspectable summer overheating (>28°C)"), item: hottest },
      { label: t("新建独栋 · 热泵与光伏", "New single-family · Heat pump and PV"), item: pick((x) => x.heatingSystem === "HeatPump" && x.is_new_build && x.pvAdopted && x.dwelling_class === "SFH") },
      { label: t("大型公寓 · 区域热网", "Large apartment building · District heating"),      item: pick((x) => x.heatingSystem === "DistrictHeating" && x.dwelling_class === "MFH_large") },
    ];
    const seen = new Set();
    const dedup = quick.filter((q) => {
      if (!q.item || seen.has(q.item.egid)) return false;
      seen.add(q.item.egid);
      return true;
    });
    $("#inspector-quick-picks").innerHTML = dedup.map((q) =>
      `<button class="pick-chip" data-egid="${esc(q.item.egid)}">${esc(q.label)} (${esc(q.item.egid)})</button>`
    ).join("");
    $$("#inspector-quick-picks .pick-chip").forEach((btn) => {
      btn.addEventListener("click", () => loadAndRenderInspector(btn.dataset.egid));
    });
    state.inspEgid ||= dedup[0]?.item.egid || idx[0]?.egid;
    sel.value = state.inspEgid || "";
    $$("#inspector-quick-picks .pick-chip").forEach((btn) =>
      btn.classList.toggle("active", btn.dataset.egid === state.inspEgid));
  }

  function jumpToInspector(egid) {
    state.inspEgid = egid;
    switchLayer("inspector");
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  function renderInspectorLayer() {
    renderBuildingsTable();
    if (state.inspEgid) loadAndRenderInspector(state.inspEgid);
  }

  async function loadAndRenderInspector(egid) {
    state.inspEgid = egid;
    $("#ctrl-insp-egid").value = egid;
    $$("#inspector-quick-picks .pick-chip").forEach((b) => b.classList.toggle("active", b.dataset.egid === egid));

    const status = $("#inspector-status");
    const setStatus = (message) => {
      status.textContent = message;
      status.hidden = !message;
      for (const id of ["inspector-charts", "inspector-scorecard", "inspector-meta-strip"]) {
        document.getElementById(id).hidden = !!message;
      }
    };
    let request = state.inspCache.get(egid);
    let record;
    try {
      if (!request || !status.hidden) {
        status.classList.remove("inspector-error");
        setStatus(t("正在加载建筑 {0} 的时序…", "Loading profiles for building {0}…", egid));
      }
      if (!request) {
        request = fetch(`data/inspectors/${encodeURIComponent(egid)}.json`).then((response) => {
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          return response.json();
        });
        state.inspCache.set(egid, request);
      }
      record = await request;
    } catch {
      if (state.inspCache.get(egid) === request) state.inspCache.delete(egid);
      if (state.inspEgid === egid && state.layer === "inspector") {
        status.classList.add("inspector-error");
        setStatus(t("建筑数据加载失败，请确认本地 HTTP 服务仍在运行（如 http://127.0.0.1:8890/）。可重新选择建筑以重试。", "Could not load building data. Check that the local HTTP server is running and select a building to retry."));
      }
      return;
    }
    if (state.inspEgid !== egid || state.layer !== "inspector") return;
    status.classList.remove("inspector-error");
    setStatus("");
    renderInspectorDetail(record);
  }

  function renderInspectorDetail(record) {
    const m = record.meta;
    const wkKey = state.week;
    const cmpArm = state.arm;
    const { arms } = record.weeks[wkKey];
    const dr = arms[cmpArm], base = arms.baseline;
    const weather = state.core.weeks[wkKey].arms.baseline.timeseries_15min;
    const isHP = m.heatingSystem === "HeatPump";
    const tags = record.selection.map(inspectorSelectionLabel).join(" · ");
    const emitter = { radiator: t("散热器", "Radiator"), underfloor: t("地暖", "Underfloor") }[m.emitter_kind];
    const orientation = { south: t("南向", "South"), sw: t("西南向", "Southwest"), ew: t("东西向", "East–west") }[m.pv_orientation];
    $("#inspector-meta-strip").innerHTML = `
      <div class="meta-cell"><div class="k">${t("建筑 EGID", "Building EGID")}</div><div class="v" title="${esc(tags)}">${esc(record.egid)}</div></div>
      <div class="meta-cell"><div class="k">${t("热源系统", "Heating system")}</div><div class="v">${heatTag(m.heatingSystem, m.raw_heating_system)}</div></div>
      <div class="meta-cell"><div class="k">${t("住宅类型 · 户数 · 权重 w_h", "Building type · Dwellings · Weight w_h")}</div><div class="v">${t("{0} · {1} 户 · ×{2}", m.dwellings === 1 ? "{0} · {1} dwelling · ×{2}" : "{0} · {1} dwellings · ×{2}", esc(CLASS_LABELS[m.dwelling_class] || m.dwelling_class), m.dwellings, fmt(m.w_h, 1))}</div></div>
      <div class="meta-cell"><div class="k">${t("年代 · 热容 · 末端", "Era · Thermal mass · Emitter")}</div><div class="v">${esc(m.era)} · ${esc(massClassLabel(m.mass_class))} · ${esc(emitter)}</div></div>
      <div class="meta-cell"><div class="k">${t("屋顶光伏装机 (kWp)", "Rooftop PV capacity (kWp)")}</div><div class="v">${m.pvAdopted ? `${fmt(m.installed_kwp_50, 1)} kWp (${esc(orientation)})` : t("未安装", "Not installed")}</div></div>
      <div class="meta-cell"><div class="k">${t("评估周 · 对比机制", "Week · DR case")}</div><div class="v">${esc(WEEK_LABELS[wkKey])} · ${esc(ARM_META[cmpArm].label)}</div></div>
    `;

    const start = state.inspDay === "all" ? 0 : Number(state.inspDay) * DAY_STEPS;
    const stop = state.inspDay === "all" ? DAY_STEPS * WEEK_DAYS : start + DAY_STEPS;
    const slice = (series) => series?.slice(start, stop);
    const timestamps = slice(weather.timestamps);
    const n = timestamps.length;
    const outdoors = slice(weather.t_out_C);
    const occupied = slice(dr.occupied);
    const blinds = slice(dr.blinds_on);
    const dw = m.dwellings || Math.max(1, ...dr.occupied);
    // Older inspector bundles retain thermal heating for DH and Other in carrier-specific channels.
    const heat = (arm) => arm.heat_th_kw ?? (isHP ? undefined : m.heatingSystem === "DistrictHeating" ? arm.dh_th_kw : arm.other_th_kw);

    const buildingSeries = (arm) => {
      const hp = slice(arm.hp_elec_kw).map((v, i) => v + arm.cool_elec_kw[start + i]);
      const total = hp.map((v, i) => v + arm.non_hvac_kw[start + i]);
      const pv = slice(arm.pv_50_kw);
      return {
        air: slice(arm.t_air_C), mass: slice(arm.t_mass_C),
        heat: slice(heat(arm)),
        cool: slice(arm.cool_th_kw), hp, total,
        wet: slice(arm.wet_kw), pv,
        net: total.map((v, i) => Math.max(0, v - pv[i])),
      };
    };
    const current = buildingSeries(dr), reference = buildingSeries(base);
    const negativePv = current.pv.map((v) => v > 0 ? -v : 0);
    const terracotta = "#b54826", slate = "#5a6f72", teal = "#0b6e72", amber = "#b87a1c";
    const pair = (key, label, color, baseOptions = {}) => [
      { label: `DR ${label}`, data: current[key], color },
      { label: t("基准{0}", "Baseline {0}", label), data: reference[key], color: slate, dash: "5 4", ...baseOptions },
    ].filter((item) => item.data);
    const cooling = [dr, base].some((arm) => arm.cool_th_kw?.some((v) => v > 0));
    const heating = !cooling || [dr, base].some((arm) => heat(arm)?.some((v) => v > 0));
    const thermal = [
      ...(heating ? pair("heat", t("热负荷 (kWₜₕ)", "Heating load (kWₜₕ)"), terracotta) : []),
      ...(cooling ? pair("cool", t("制冷热负荷 (kWₜₕ)", "Cooling load (kWₜₕ)"), "#864a3d", { dash: "2 3" }) : []),
    ];
    const electric = [
      { label: t("DR 总用电 (kWₑ)", "DR total electricity (kWₑ)"), data: current.total, color: "#1d3557", width: 2.2 },
      { label: t("基准总用电 (kWₑ)", "Baseline total electricity (kWₑ)"), data: reference.total, color: "#8c999c", dash: "5,3", width: 1.6 },
      ...(isHP ? [
        { label: t("DR 热泵用电 (kWₑ)", "DR heat pump electricity (kWₑ)"), data: current.hp, color: "#c0392b", width: 2.0 },
        { label: t("基准热泵用电 (kWₑ)", "Baseline heat pump electricity (kWₑ)"), data: reference.hp, color: "#e08279", dash: "2,3", width: 1.5 },
      ] : []),
      { label: t("DR 湿家电 (kWₑ)", "DR wet appliances (kWₑ)"), data: current.wet, color: "#1b8a5a", width: 1.9 },
      { label: t("屋顶光伏 PV (kW)", "Rooftop PV (kW)"), data: negativePv, color: "#d98218", width: 1.9, fill: "rgba(217,130,24,0.18)" },
    ];
    const legend = (lines) => lines.map(({ label, color, dash, width = dash ? 1.5 : 1.9 }) =>
      `<span><svg class="sw-line" viewBox="0 0 18 5" aria-hidden="true"><path d="M0 2.5H18" stroke="${color}" stroke-width="${width}" stroke-dasharray="${dash || ""}"/></svg>${esc(label)}</span>`
    ).join("");
    $("#insp-thermal-legend").innerHTML = thermal.length ? legend(thermal) : t("此数据包缺少热力时序", "Thermal profiles are unavailable");
    $("#insp-electric-legend").innerHTML = legend(electric);

    const stack = $("#inspector-charts");
    const tip = $("#inspector-tooltip");
    tip.hidden = true;
    const width = Math.round(stack.clientWidth);
    const compact = width < 450;
    const left = compact ? 35 : 42, right = width - (compact ? 37 : 44);
    const plotWidth = right - left;
    // The final interval ends at n, so all seven days use the same full width.
    const xScale = (i) => left + i * plotWidth / n;
    const crosshairs = [];
    const rangeTicks = (min, max) => Array.from({ length: 5 }, (_, i) => min + i * (max - min) / 4);
    const tooltipRow = (label, value) => `<div class="tt-row"><span>${label}</span><strong>${value}</strong></div>`;
    const comparison = (key, i, unit) => `${fmt(current[key]?.[i], 2)} / ${fmt(reference[key]?.[i], 2)} ${unit}`;
    const showHover = (ev, svg) => {
      const r = svg.getBoundingClientRect();
      const x = (ev.clientX - r.left) * width / r.width;
      const i = Math.min(n - 1, Math.max(0, Math.floor((x - left) / plotWidth * n)));
      for (const line of crosshairs) {
        line.setAttribute("x1", xScale(i));
        line.setAttribute("x2", xScale(i));
        line.setAttribute("visibility", "visible");
      }
      tip.innerHTML = `
        <div class="tt-title">${t("{0} · 室外 {1}°C", "{0} · Outdoors {1}°C", esc(timestamps[i].replace("T", " ").slice(0, 16)), fmt(outdoors[i], 1))}</div>
        ${tooltipRow(t("T<sub>air</sub> · DR / 基准", "T<sub>air</sub> · DR / baseline"), comparison("air", i, "°C"))}
        ${tooltipRow(t("T<sub>mass</sub> · DR / 基准", "T<sub>mass</sub> · DR / baseline"), comparison("mass", i, "°C"))}
        ${tooltipRow(t("在室户数 / 外遮阳", "Occupied dwellings / blinds"), t("{0} 户 / {1}", "{0} dwellings / {1}", occupied[i], blinds[i] ? t("闭合", "Closed") : t("打开", "Open")))}
        ${tooltipRow(t("供暖热负荷 · DR / 基准", "Heating load · DR / baseline"), comparison("heat", i, "kWₜₕ"))}
        ${cooling ? tooltipRow(t("制冷热负荷 · DR / 基准", "Cooling load · DR / baseline"), comparison("cool", i, "kWₜₕ")) : ""}
        ${tooltipRow(t("总用电 · DR / 基准", "Total electricity · DR / baseline"), comparison("total", i, "kWₑ"))}
        ${isHP ? tooltipRow(t("热泵用电 · DR / 基准", "Heat pump electricity · DR / baseline"), comparison("hp", i, "kWₑ")) : ""}
        ${tooltipRow(t("湿家电 · DR / 基准", "Wet appliances · DR / baseline"), comparison("wet", i, "kWₑ"))}
        ${tooltipRow(t("屋顶光伏 PV (kW)", "Rooftop PV (kW)"), fmt(current.pv[i], 2))}
        ${tooltipRow(t("净购电 · DR / 基准", "Net grid import · DR / baseline"), comparison("net", i, "kWₑ"))}
      `;
      positionTooltip(stack, tip, ev.clientX, ev.clientY);
    };

    const bands = [];
    for (let i = 0; i < n; i += DAY_STEPS) {
      bands.push({ from: i + 52, to: i + 60, fill: "var(--precondition-band)" });
      bands.push({ from: i + 68, to: i + 88, fill: "var(--evening-band)" });
    }
    const chart = (id, height, min, max, ticks, lines, { temperature = false, zero = false } = {}) => {
      const top = temperature ? 31 : 12;
      const bottom = height - 24;
      const plotHeight = bottom - top;
      const y = (v) => bottom - (v - min) * plotHeight / (max - min);
      const svg = svgEl("svg", { viewBox: `0 0 ${width} ${height}`, "aria-hidden": "true" });
      for (const { from, to, fill } of bands) {
        svg.appendChild(svgEl("rect", { x: xScale(from), y: top, width: xScale(to) - xScale(from), height: plotHeight, fill }));
      }
      for (const v of ticks) {
        svg.appendChild(svgEl("line", { x1: left, x2: right, y1: y(v), y2: y(v), stroke: "#e5ebe8" }));
        svg.appendChild(svgEl("text", { x: left - 6, y: y(v) + 4, "text-anchor": "end" }, fmt(v, Number.isInteger(v) ? 0 : max - min < 2 ? 2 : 1)));
      }
      if (temperature) {
        drawTemperatureReference(svg, min, max, y, left, right);
        svg.append(
          svgEl("text", { x: left - 6, y: 14, "text-anchor": "end" }, t("遮阳", "Blinds")),
          svgEl("rect", { x: left, y: 7, width: plotWidth, height: 7, fill: "#f3eee5" }),
        );
        for (let i = 0; i < n;) {
          if (blinds[i] !== 1) { i++; continue; }
          const from = i;
          while (i < n && blinds[i] === 1) i++;
          svg.appendChild(svgEl("rect", {
            x: xScale(from), y: 7, width: xScale(i) - xScale(from), height: 7,
            fill: "var(--blind-track)", "shape-rendering": "crispEdges",
          }));
        }
      }
      drawInspXAxis(svg, timestamps, xScale, top, bottom, height, width);
      for (const { data, color, dash, fill, step, width = dash ? 1.5 : 1.9 } of lines) {
        const point = (x, value) => `${x.toFixed(2)} ${y(value).toFixed(2)}`;
        let d = `M ${point(left, data[0])}`;
        for (let i = 1; i < n; i++) {
          if (step) d += ` H ${xScale(i).toFixed(2)}`;
          d += ` L ${point(xScale(i), data[i])}`;
        }
        d += ` H ${right}`;
        if (fill) {
          svg.appendChild(svgEl("path", { d: `${d} V ${y(0)} H ${left} Z`, fill }));
        }
        svg.appendChild(svgEl("path", {
          d, fill: "none", stroke: color, "stroke-width": width,
          "stroke-dasharray": dash || "", "stroke-linecap": "round", "stroke-linejoin": "round",
        }));
      }
      if (zero) {
        svg.appendChild(svgEl("line", { x1: left, x2: right, y1: y(0), y2: y(0), stroke: slate, "stroke-width": 1.25, "data-zero": "true" }));
      }

      const marker = svgEl("line", {
        x1: left, x2: left, y1: top, y2: bottom, stroke: "#223839", "stroke-dasharray": "3 2",
        visibility: "hidden", class: "inspector-crosshair",
      });
      crosshairs.push(marker);
      const overlay = svgEl("rect", { x: left, y: top, width: plotWidth, height: plotHeight, fill: "transparent", class: "inspector-hover" });
      overlay.addEventListener("pointermove", (ev) => showHover(ev, svg));
      overlay.addEventListener("pointerleave", () => {
        for (const line of crosshairs) line.setAttribute("visibility", "hidden");
        tip.hidden = true;
      });
      svg.append(marker, overlay);
      document.getElementById(id).replaceChildren(svg);
    };

    const temperatures = [
      { data: current.air, color: terracotta },
      { data: current.mass, color: amber, dash: "4 3" },
      { data: reference.air, color: slate, dash: "5 4" },
    ];
    const [tMin, tMax] = temperatureRange(temperatures.flatMap(({ data }) => data));
    chart("chart-insp-temp", 239, tMin, tMax, rangeTicks(tMin, tMax), temperatures, { temperature: true });
    chart("chart-insp-occupancy", 115, 0, dw, [...new Set([0, Math.floor(dw / 2), dw])],
      [{ data: occupied, color: teal, fill: "#0b6e7221", step: true }]);
    const thermalMax = niceMax(Math.max(1, ...thermal.flatMap(({ data }) => data)) * 1.05);
    chart("chart-insp-thermal", 185, 0, thermalMax, rangeTicks(0, thermalMax), thermal);

    const eMax = niceMax(Math.max(1, ...electric.flatMap(({ data }) => data)) * 1.05);
    const eMin = -niceMax(Math.max(...current.pv) * 1.05, eMax / 4);
    chart("chart-insp-electric", 205, eMin, eMax, [eMin, 0, eMax / 2, eMax], electric, { zero: true });

    renderInspectorScorecard(dr, base, dw, heat);
  }

  function drawInspXAxis(svg, timestamps, xScale, top, bottom, height, width) {
    const n = timestamps.length;
    const dayWidth = xScale(DAY_STEPS) - xScale(0);
    if (n === DAY_STEPS) {
      const interval = width < 480 ? 6 : 3;
      for (let hour = 0; hour <= 24; hour += interval) {
        const x = xScale(hour * 4);
        svg.appendChild(svgEl("line", { x1: x, x2: x, y1: bottom, y2: bottom + 4, stroke: "#92a3a0" }));
        svg.appendChild(svgEl("text", { x, y: height - 5, "text-anchor": "middle" }, `${String(hour).padStart(2, "0")}:00`));
      }
    } else {
      for (let i = 0; i < n; i += DAY_STEPS) {
        const x = xScale(i);
        svg.appendChild(svgEl("line", { x1: x, x2: x, y1: top, y2: bottom, stroke: "#dde5e2", "stroke-dasharray": "2 3" }));
        const date = timestamps[i].slice(5, 10);
        const label = width < 450 ? date.split("-").map(Number).join("/") : date;
        svg.appendChild(svgEl("text", { x: x + dayWidth / 2, y: height - 5, "text-anchor": "middle" }, label));
      }
    }
  }

  function renderInspectorScorecard(dr, base, dwellings, heat) {
    const dt = (state.core.meta.time_step_minutes || 15) / 60;
    const energy = (series) => series?.reduce((sum, v) => sum + v * dt, 0);
    const exposure = (arm, threshold, direction) => arm.t_air_C.reduce(
      (sum, value, i) => sum + Math.max(0, direction * (value - threshold)) * arm.occupied[i] * dt, 0,
    ) / (dwellings * WEEK_DAYS);
    const comfort = (label, threshold, direction) =>
      `<span>${label} <strong>${fmt(exposure(dr, threshold, direction), 2)}</strong> / ${fmt(exposure(base, threshold, direction), 2)} ${comfortUnit()}</span>`;
    const minMax = (series) => `${fmt(Math.min(...series), 2)} / ${fmt(Math.max(...series), 2)}°C`;
    const pairEnergy = (a, b, unit) => `<strong>${fmt(energy(a), 1)}</strong> / ${fmt(energy(b), 1)} ${unit}`;
    $("#inspector-scorecard").innerHTML = `
      <span>${t("整周（DR / 基准）", "Full week (DR / baseline)")}</span>
      <span>${t("最低 / 最高室温", "Min / max indoor temperature")} <strong>${minMax(dr.t_air_C)}</strong>${t("（基准 {0}）", " (baseline {0})", minMax(base.t_air_C))}</span>
      ${state.week === "summer" ? comfort(t("过热 &gt;28°C", "Overheating &gt;28°C"), 28, 1) : comfort(t("冷暴露 &lt;19°C", "Cold exposure &lt;19°C"), 19, -1)}
      <span>${t("供暖 {0}", "Heating {0}", pairEnergy(heat(dr), heat(base), "kWhₜₕ"))}</span>
      ${state.week === "summer" ? `<span>${t("制冷 {0}", "Cooling {0}", pairEnergy(dr.cool_th_kw, base.cool_th_kw, "kWhₜₕ"))}</span>` : ""}
      <span>${t("光伏发电", "PV generation")} <strong>${fmt(energy(dr.pv_50_kw), 1)} kWh</strong></span>
      <span>${t("外遮阳闭合", "Blinds closed")} <strong>${fmt(energy(dr.blinds_on), 1)} h</strong></span>
    `;
  }

  function renderBuildingsTable() {
    const q = $("#flt-search").value.trim().toLowerCase();
    const heat = $("#flt-heat").value;
    const cls = $("#flt-class").value;
    const sortBy = $("#flt-sort").value;
    const inspOnly = $("#flt-insp-only").checked;

    let rows = state.core.buildings_table.filter((r) => {
      if (heat !== "all" && r.heatingSystem !== heat) return false;
      if (cls !== "all" && r.dwelling_class !== cls) return false;
      if (inspOnly && !state.inspectorSet.has(r.egid)) return false;
      if (q && !(r.egid.toLowerCase().includes(q) || String(r.era).toLowerCase().includes(q) || String(r.raw_heating_system).toLowerCase().includes(q))) return false;
      return true;
    });

    rows.sort((a, b) => {
      if (sortBy === "winter_cold") return b.winter.direct_5h.occupied_cold_K_h_per_dw - a.winter.direct_5h.occupied_cold_K_h_per_dw;
      if (sortBy === "summer_hot") return (b.summer.baseline.occupied_hot_28_K_h_per_dw ?? -1) - (a.summer.baseline.occupied_hot_28_K_h_per_dw ?? -1);
      if (sortBy === "pv_annual") return b.pv_50_annual_mwh - a.pv_50_annual_mwh;
      if (sortBy === "dwellings") return b.dwellings - a.dwellings;
      return a.egid.localeCompare(b.egid);
    });

    $("#buildings-table-count").textContent = t("当前筛选匹配 {0} / {1} 栋抽样建筑（含 {2} 栋支持 15 分钟深度检验）", "{0} of {1} sampled buildings match ({2} have 15-minute profiles)", rows.length, state.core.buildings_table.length, rows.filter((r) => state.inspectorSet.has(r.egid)).length);
    const body = rows.map((r) => {
      const hasDeep = state.inspectorSet.has(r.egid);
      const sel = r.egid === state.inspEgid ? "selected-row" : "";
      return `
        <tr class="${hasDeep ? "clickable" : ""} ${sel}" data-egid="${esc(r.egid)}">
          <th>${esc(r.egid)} ${hasDeep ? `<span class="tag tag-insp">${t("深度检验", "Inspectable")}</span>` : ""}</th>
          <td>${heatTag(r.heatingSystem, r.raw_heating_system)}</td>
          <td>${esc(CLASS_LABELS[r.dwelling_class] || r.dwelling_class)}</td>
          <td>${r.dwellings}</td>
          <td>${esc(r.era)} · ${esc(massClassLabel(r.mass_class))}</td>
          <td>${r.pvAdopted ? `${fmt(r.installed_kwp_50, 1)} kWp` : "—"}</td>
          <td>${fmt(r.pv_50_annual_mwh, 1)}</td>
          <td>${fmt(r.winter.direct_5h.min_t_air_C, 1)}°C</td>
          <td><strong>${fmt(r.winter.direct_5h.occupied_cold_K_h_per_dw / WEEK_DAYS, 2)}</strong></td>
          <td>${fmt(r.summer.baseline.max_t_air_C, 1)}°C</td>
          <td><strong>${fmt((r.summer.baseline.occupied_hot_28_K_h_per_dw ?? NaN) / WEEK_DAYS, 2)}</strong></td>
          <td>×${fmt(r.w_h, 1)}</td>
        </tr>
      `;
    }).join("");

    $("#table-buildings-480").innerHTML = `
      <table>
        <thead>
          <tr>
            <th>${t("建筑 EGID", "Building EGID")}</th>
            <th>${t("热源系统", "Heating system")}</th>
            <th>${t("规模类别", "Building size")}</th>
            <th>${t("户数", "Dwellings")}</th>
            <th>${t("年代 · 热容", "Era · Thermal mass")}</th>
            <th>${t("屋顶光伏装机 (kWp)", "Rooftop PV capacity (kWp)")}</th>
            <th>${t("年发电", "Annual PV output")}<br>(MWh)</th>
            <th>${t("冬 5h 最低温", "Winter 5h min. temperature")}</th>
            <th>${t("冬 5h 冷暴露 &lt;19°C", "Winter 5h cold exposure &lt;19°C")}<br>${t("(K·h/户·日)", "(K·h/dw·d)")}</th>
            <th>${t("夏基准最高温", "Summer baseline max. temperature")}</th>
            <th>${t("夏基准显著过热 &gt;28°C", "Summer baseline overheating &gt;28°C")}<br>${t("(K·h/户·日)", "(K·h/dw·d)")}</th>
            <th>${t("扩样权重", "Sample weight")}<br>w_h</th>
          </tr>
        </thead>
        <tbody>${body}</tbody>
      </table>
    `;
    $$("#table-buildings-480 tbody tr.clickable").forEach((tr) => {
      tr.addEventListener("click", () => {
        loadAndRenderInspector(tr.dataset.egid);
        renderBuildingsTable();
        window.scrollTo({ top: 80, behavior: "smooth" });
      });
    });
  }

  /* Methodology and architecture */
  const MASS_CLASSES = [
    { key: "heavy", get name() { return t("重型", "Heavy"); }, color: "#284744" },
    { key: "medium", get name() { return t("中型", "Medium"); }, color: "#648a83" },
    { key: "light", get name() { return t("轻型", "Light"); }, color: "#b8c8b8" },
    { key: "very_light", get name() { return t("极轻型", "Very light"); }, color: "#ebdfbe" },
  ];
  const massClassLabel = (key) => MASS_CLASSES.find((item) => item.key === key)?.name || key;
  const ALPHAS = [
    { key: "0.0", get name() { return t("α = 0.0 · 纯气候补偿", "α = 0.0 · Weather compensation"); }, color: "#5a6f72", dash: "5,4" },
    { key: "0.25", get name() { return t("α = 0.25 · 部分室温反馈", "α = 0.25 · Partial room feedback"); }, color: "#0b6e72" },
    { key: "1.0", get name() { return t("α = 1.0 · 完全阀门反馈", "α = 1.0 · Full room feedback"); }, color: "#b54826" },
  ];
  const METHOD_WINDOWS = {
    solar: { from: 40, to: 60, color: "#faf3de", get name() { return t("10:00–15:00 光伏消纳", "10:00–15:00 solar window"); } },
    precondition: { from: 52, to: 60, color: "#f5e4c0", get name() { return t("13:00–15:00 预热 / 预冷", "13:00–15:00 preheat / precool"); } },
    evening: { from: 68, to: 88, color: "#f8ece7", get name() { return t("17:00–22:00 晚峰停机与错峰反弹", "17:00–22:00 evening DR window"); } },
  };
  const DEVICES = [
    { key: "dishwasher", get name() { return t("洗碗机", "Dishwasher"); } },
    { key: "washer", get name() { return t("洗衣机", "Washer"); } },
    { key: "dryer", get name() { return t("干衣机", "Dryer"); } },
  ];

  function renderMethodLayer() {
    const ref = state.core.method_reference;
    const page = state.layer.slice("method-".length);
    renderMethodFlow(page, ref.flowcharts[page]);
    if (page === "thermal") {
      renderSample(ref.thermal_sample);
      renderGeak();
      renderThermalLookups(ref);
      renderWcc();
      renderThermalMap();
      renderTauComparison();
    } else if (page === "dr") {
      renderDrDay();
      renderWetDay(ref.single_day_demo.non_hvac_day);
      renderSurvey(ref.survey_stats);
      renderWetSurvey();
    } else {
      renderReplaySummary();
    }
  }

  function renderMethodFlow(page, graph) {
    const box = $(`#method-${page}-flow`);
    if (box.dataset.lang === language) return;
    const langIndex = language === "en" ? 1 : 0;
    const marker = `method-arrow-${page}`;
    const svg = svgEl("svg", {
      viewBox: `0 0 ${graph.width} ${graph.height}`, role: "img", "aria-label": graph.title[langIndex],
    });
    const defs = svgEl("defs");
    const arrow = svgEl("marker", { id: marker, viewBox: "0 0 8 8", refX: 8, refY: 4, markerWidth: 7, markerHeight: 7, orient: "auto" });
    arrow.appendChild(svgEl("path", { d: "M0 0 L8 4 L0 8 Z", fill: "#657b77" }));
    defs.appendChild(arrow);
    svg.appendChild(defs);

    const byId = new Map(graph.nodes.map((node) => [node.id, node]));
    const ports = { left: [0, 0.5], right: [1, 0.5], top: [0.5, 0], bottom: [0.5, 1] };
    const port = (node, side) => {
      const [x, y] = ports[side];
      return [node.x + node.w * x, node.y + node.h * y];
    };
    for (const edge of graph.edges) {
      const [x, y] = port(byId.get(edge.source), edge.exit);
      const [ex, ey] = port(byId.get(edge.target), edge.entry);
      const mid = (y + ey) / 2;
      const points = (x === ex || y === ey) ? `L${ex} ${ey}`
        : edge.exit === "bottom" && edge.entry === "top" ? `V${mid} H${ex} V${ey}`
        : edge.exit === "bottom" ? `V${ey} H${ex}` : `H${ex} V${ey}`;
      svg.appendChild(svgEl("path", { d: `M${x} ${y} ${points}`, stroke: "#657b77", fill: "none", "marker-end": `url(#${marker})` }));
    }
    for (const { x, y, w, h, title, detail } of graph.nodes) {
      const group = svgEl("g", { class: "flow-node" });
      const cx = x + w / 2;
      const titleY = y + h / 2 + 5 - 9 * detail.length;
      group.append(svgEl("rect", { x, y, width: w, height: h }),
        svgEl("text", { x: cx, y: titleY }, title[langIndex]));
      detail.forEach((line, i) => group.appendChild(svgEl("text", { x: cx, y: titleY + (i + 1) * 18, class: "flow-detail" }, line[langIndex])));
      svg.appendChild(group);
    }
    box.replaceChildren(svg);
    box.dataset.lang = language;
  }

  function methodLegend(id, items) {
    $(`#${id}`).innerHTML = items.map(({ name, color, dash, key, to, fill }) => {
      const swatch = dash ? `border-top:2px dashed ${color};height:0`
        : `background:${fill || color};height:${key || to || fill ? 9 : 3}px`;
      return `<span><i class="sw" style="${swatch}"></i>${esc(name)}</span>`;
    }).join("");
  }

  function methodTable(headers, rows) {
    const cells = (values, tag) => values.map((value) => `<${tag}>${esc(value)}</${tag}>`).join("");
    return `<div class="table-wrap method-table"><table>
      <thead><tr>${cells(headers, "th")}</tr></thead>
      <tbody>${rows.map(([label, ...values]) => `<tr><th scope="row">${esc(label)}</th>${cells(values, "td")}</tr>`).join("")}</tbody>
    </table></div>`;
  }

  function methodFrame(id, label, height, xMax, yMax, margin = {}) {
    const box = $(`#${id}`);
    const width = Math.max(280, Math.round(box.clientWidth));
    const { left = 44, right = 21, top = 28, bottom = 44 } = margin;
    const x = (value) => left + value / xMax * (width - left - right);
    const y = (value) => height - bottom - value / yMax * (height - top - bottom);
    const svg = svgEl("svg", { viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": label });
    box.replaceChildren(svg);
    return { box, svg, x, y, xMax, yMax, width, height };
  }

  function methodGrid({ svg, x, y, xMax, yMax, height }, ticks, unit, formatY) {
    for (let j = 0; j <= 4; j++) {
      const value = j * yMax / 4;
      svg.append(
        svgEl("line", { x1: x(0), x2: x(xMax), y1: y(value), y2: y(value), stroke: j ? "#e5ebe8" : "#8da09d" }),
        svgEl("text", { x: x(0) - 7, y: y(value) + 4, "text-anchor": "end", fill: "#5a6f72" }, formatY(value)),
      );
    }
    for (const [value, label] of ticks) {
      svg.appendChild(svgEl("text", { x: x(value), y: y(0) + 17, "text-anchor": "middle", fill: "#486062" }, label));
    }
    svg.appendChild(svgEl("text", { x: (x(0) + x(xMax)) / 2, y: height - 6, "text-anchor": "middle", fill: "#5a6f72", "font-size": 11 }, unit));
  }

  function renderSample(sample) {
    $("#method-sample-title").textContent = t("{0} 栋建筑 · 比热损 H/A", "Heat loss H/A · {0} buildings", fmtInt(sample.n));
    const hist = sample.h_over_a_W_m2_K;
    if (hist) {
      const cats = hist.counts.map((_, i) => `${hist.edges[i]}–${hist.edges[i + 1]}`);
      const frame = methodFrame("method-histogram", t("建筑样本 H/A 直方图", "Sampled building H/A histogram"), 174, cats.length, niceMax(Math.max(...hist.counts)));
      methodGrid(frame, cats.map((label, i) => [i + 0.5, label]), "H/A · W/(m²·K)", fmtInt);
      const { svg, x, y } = frame;
      hist.counts.forEach((count, i) => {
        const bar = svgEl("rect", { x: x(i + 0.16), y: y(count), width: x(0.68) - x(0), height: y(0) - y(count), fill: "#648a83" });
        bar.appendChild(svgEl("title", {}, t("{0} W/(m²·K) · {1} 栋", "{0} W/(m²·K) · {1} buildings", cats[i], count)));
        svg.appendChild(bar);
      });
    }
    const area = sample.area_m2;
    $("#method-area-summary").textContent = t("能源参考面积 (ERA) {0}–{1} m² · 中位数 {2} m² · 四分位区间 {3}–{4} m² · 均值 {5} m²", "Energy reference area (ERA) {0}–{1} m² · Median {2} m² · Interquartile range {3}–{4} m² · Mean {5} m²", fmt(area.min, 0), fmt(area.max, 0), fmt(area.median, 0), fmt(area.q1, 0), fmt(area.q3, 0), fmt(area.mean, 0));
  }

  function renderGeak() {
    const rows = state.core.method_reference.geak_priors.filter((row) => row.building_type === state.method.housing);
    const { box, svg, x, width } = methodFrame("method-geak-chart", t("GEAK 热容类别占比 · {0}", "GEAK thermal mass classes · {0}", state.method.housing), 310, 1, 1, { left: 84 });
    const tip = makeTooltip(box);
    const rowHeight = 28;
    for (let i = 0; i <= 4; i++) {
      const cx = x(i / 4);
      svg.append(svgEl("line", { x1: cx, x2: cx, y1: 14, y2: 266, stroke: "#dbe3df" }),
        svgEl("text", { x: cx, y: 288, "text-anchor": "middle", fill: "#5a6f72" }, fmtPct(i / 4, 0)));
    }
    rows.forEach((row, index) => {
      const period = row.construction_period.replace("Before 1919", "<1919").replace("-", "–");
      const y = 16 + rowHeight * index;
      svg.appendChild(svgEl("text", { x: x(0) - 9, y: y + 13, "text-anchor": "end", fill: "#486062" }, period));
      let start = 0;
      for (const { key, color } of MASS_CLASSES) {
        const share = row[`${key}_p`];
        svg.appendChild(svgEl("rect", { x: x(start), y, width: x(share) - x(0), height: 18, fill: color }));
        start += share;
      }
      const description = MASS_CLASSES.map(({ key, name }) => `${name} ${fmtPct(row[`${key}_p`], 4)}`).join(" · ");
      const hit = svgEl("rect", { x: 0, y, width, height: 18, fill: "transparent", tabindex: 0, "aria-label": `${period}, n = ${row.n}. ${description}` });
      const show = (clientX, clientY) => {
        tip.innerHTML = `<div class="tt-title">${esc(period)} · n = ${fmtInt(row.n)}</div>` + MASS_CLASSES.map(({ key, name, color }) =>
          `<div class="tt-row"><span><i class="tt-dot" style="background:${color}"></i>${name}</span><strong>${fmtPct(row[`${key}_p`], 4)}</strong></div>`).join("");
        positionTooltip(box, tip, clientX, clientY);
      };
      hit.addEventListener("pointermove", (e) => show(e.clientX, e.clientY));
      hit.addEventListener("pointerleave", () => { tip.hidden = true; });
      hit.addEventListener("focus", () => {
        const bounds = hit.getBoundingClientRect();
        show(bounds.left + bounds.width / 2, bounds.top);
      });
      hit.addEventListener("blur", () => { tip.hidden = true; });
      svg.appendChild(hit);
    });
    methodLegend("method-geak-legend", MASS_CLASSES);
  }

  function renderThermalLookups(ref) {
    const sample = ref.thermal_sample;
    const capacity = MASS_CLASSES.map(({ key, name }) => {
      const { MJ_m2_K, Wh_m2_K } = ref.sia_380_1_2009[key];
      return [name, fmt(MJ_m2_K, 2), fmt(Wh_m2_K, 1), fmtInt(sample.mass_class_counts[key] || 0)];
    });
    const eras = Object.entries(ref.qb_era_h_signature_kW_m2_K).map(([era, value]) => [
      era.replace("-", "–"), fmt(value * 1000, 2), fmtInt(sample.era_counts[era] || 0),
    ]);
    $("#method-thermal-lookups").innerHTML =
      methodTable(["SIA 380/1:2009", "MJ/(m²·K)", "Wh/(m²·K)", t("样本栋数", "Sampled buildings")], capacity)
      + methodTable([t("QBuildings 年代", "QBuildings construction era"), "H/A · W/(m²·K)", t("样本栋数", "Sampled buildings")], eras);
  }

  const thermalMapView = { cells: [], hovered: null, spec: null, min: 0, max: 0 };
  const THERMAL_LAYERS = {
    h_mean: ["W/m²·K", "terra", 2],
    c_geak_mean: ["Wh/m²·K", "teal", 1],
    c_orig_mean: ["Wh/m²·K", "teal", 1],
    tau_geak_mean: ["h", "slate", 1],
    tau_orig_mean: ["h", "slate", 1],
  };

  function setupThermalMap() {
    const canvas = $("#thermal-canvas");
    const tip = $("#thermal-tooltip");
    const stage = $("#thermal-map-stage");
    $("#ctrl-thermal-layer").addEventListener("change", (event) => {
      state.method.thermalLayer = event.target.value;
      renderThermalMap();
    });
    canvas.addEventListener("mousemove", (event) => {
      const grid = hitTestGrid(canvas, thermalMapView.cells, event);
      if (grid !== thermalMapView.hovered) {
        thermalMapView.hovered = grid;
        drawThermalCanvas();
      }
      tip.hidden = !grid;
      if (!grid) return;
      const spec = thermalMapView.spec;
      tip.innerHTML = `
        <div class="tt-title">${t("网格 ({0}, {1}) · {2}°N, {3}°E", "Cell ({0}, {1}) · {2}°N, {3}°E", grid.grid_x, grid.grid_y, fmt(grid.lat, 4), fmt(grid.lon, 4))}</div>
        <div class="tt-row"><span>${esc(spec.label)}</span><strong>${esc(spec.fmt(spec.get(grid)))}</strong></div>
        <div class="tt-row"><span>${t("配对建筑", "Paired buildings")}</span><strong>${fmtInt(grid.n)}</strong></div>`;
      positionTooltip(stage, tip, event.clientX, event.clientY);
    });
    canvas.addEventListener("mouseleave", () => {
      if (!thermalMapView.hovered) return;
      thermalMapView.hovered = null;
      tip.hidden = true;
      drawThermalCanvas();
    });
  }

  function drawThermalCanvas() {
    const grids = state.core.method_reference.thermal_map.grids;
    const { spec, min, max, hovered } = thermalMapView;
    thermalMapView.cells = drawGridMap($("#thermal-map-stage"), $("#thermal-canvas"), grids, spec, { min, max, hovered });
  }

  function renderThermalMap() {
    const grids = state.core.method_reference.thermal_map.grids;
    const key = state.method.thermalLayer;
    const label = $("#ctrl-thermal-layer").selectedOptions[0].textContent;
    const spec = spatialSpec(label, key, ...THERMAL_LAYERS[key]);
    const values = grids.map(spec.get).sort((a, b) => a - b);
    const min = values[0];
    const max = values[Math.floor((values.length - 1) * 0.96)];
    Object.assign(thermalMapView, { spec, min, max, hovered: null });
    $("#thermal-tooltip").hidden = true;
    drawThermalCanvas();
    const stats = $("#thermal-stats");
    if (!grids.length) {
      $("#thermal-legend").replaceChildren();
      stats.textContent = t("热物理空间数据不可用。", "Thermal map data are unavailable.");
      return;
    }
    gridColorLegend("#thermal-legend", spec, min, max, max < values[values.length - 1]);
    stats.textContent = t("{0} 个网格 · {1} 栋配对建筑", "{0} cells · {1} paired buildings",
      fmtInt(grids.length), fmtInt(grids.reduce((n, grid) => n + grid.n, 0)));
  }

  function renderTauComparison() {
    const comparison = state.core.method_reference.thermal_map.tau_comparison;
    const data = comparison[state.method.tauGroup];
    const series = [
      { name: t("QBuildings 原始热容", "QBuildings original capacity"), key: "tau_orig", color: "#5a6f72" },
      { name: t("GEAK 2009 抽样热容", "GEAK 2009 sampled capacity"), key: "tau_geak", color: "#0b6e72" },
    ];
    const labels = data.edges.slice(0, -1).map((edge, i, edges) => (
      i === edges.length - 1 ? `${edge}+` : `${edge}–${edges[i + 1]}`
    ));
    const counts = series.map(({ key }) => data[`${key}_counts`]);
    const cutoff = niceMax(Math.max(...counts.flat()), 4);
    const frame = methodFrame("method-tau-chart", t("时间常数 τ 配对直方图", "Paired time constant τ histogram"),
      250, labels.length, cutoff, { left: 52 });
    methodGrid(frame, labels.map((label, i) => [i + 0.5, label]), "τ = C/H (h)", fmtInt);
    const { svg, x, y } = frame;
    svg.appendChild(svgEl("text", { x: x(0), y: 15, fill: "#5a6f72" }, t("建筑栋数", "Buildings")));
    labels.forEach((label, bin) => series.forEach(({ color, name }, i) => {
      const n = counts[i][bin];
      const bar = svgEl("rect", {
        x: x(bin + 0.14 + i * 0.38), y: y(n), width: x(0.34) - x(0), height: y(0) - y(n), fill: color,
      });
      bar.appendChild(svgEl("title", {}, t("{0} · {1} 小时 · {2} 栋", "{0} · {1} h · {2} buildings", name, label, fmtInt(n))));
      svg.appendChild(bar);
    }));
    methodLegend("method-tau-legend", series);

    const quantiles = (values, precision) => ["p10", "p50", "p90"].map((key) => fmt(values[key], precision)).join(" / ");
    const summary = [
      ...series.map(({ name, key }) => [name, data.n ? quantiles(data[key], 1) : "—"]),
      [t("ISO 2R2C 空气快时间常数 τ_fast（480 栋样本）", "ISO 2R2C fast air mode τ_fast (480-building sample)"),
        quantiles(comparison.sample_480.tau_fast, 3)],
    ];
    $("#method-tau-summary").innerHTML = `
      <strong>${t("P10 / P50 / P90（小时）", "P10 / P50 / P90 (h)")}</strong>
      ${summary.map(([name, values]) => `<span>${esc(name)} <strong>${esc(values)}</strong></span>`).join("")}`;
  }

  function renderWcc() {
    const p = state.core.method_reference.wcc;
    const results = state.core.sensitivities.alpha_winter;
    const setpoint = Number(state.method.setpoint);
    const stepsPerDegree = 4;
    const maxTemperature = 36;
    $("#method-wcc-formulas").innerHTML = `
      <code>T_supply = clip(${p.wcc_supply_ref_C} + ${fmt(p.wcc_slope, 1)}·(${p.wcc_outdoor_ref_C} − T_out) + offset, ${p.wcc_supply_min_C}, ${p.wcc_supply_max_C})</code>
      <code>T_eff = ${p.feedback_reference_C} + α·(T_room − ${p.feedback_reference_C})</code>
      <code>valve = clip((T_set + ${fmt(p.close_offset_K, 1)} − T_eff) / ${fmt(p.proportional_band_K, 1)}, 0, 1)</code>
      <p class="sub">${t("室外温度达到 {0}°C 时停止供暖。研究主设定为 α = {1}。α = 0 时，阀门开度不随室温变化。",
        "Heating stops at {0}°C outdoors. The study uses α = {1}. At α = 0, valve opening is independent of room temperature.",
        p.wcc_outdoor_cutoff_C, p.alpha)}</p>`;
    const lines = [...ALPHAS].reverse().map(({ key, ...style }) => ({
      ...style,
      data: Array.from({ length: maxTemperature * stepsPerDegree + 1 }, (_, i) => {
        const indoor = i / stepsPerDegree;
        const effective = p.feedback_reference_C + Number(key) * (indoor - p.feedback_reference_C);
        return Math.min(1, Math.max(0, (setpoint + p.close_offset_K - effective) / p.proportional_band_K));
      }),
    }));
    const ticks = Array.from({ length: 7 }, (_, i) => [i * 6 * stepsPerDegree, String(i * 6)]);
    methodLineChart("method-wcc-chart", t("室内温度与阀门开度", "Valve opening by room temperature"), lines, {
      height: 227, ticks, yMax: 1, unit: t("室内温度 · °C", "Indoor temperature · °C"), formatY: (v) => fmtPct(v, 0),
      reference: { index: setpoint * stepsPerDegree, label: `${setpoint}°C` },
      tooltipTitle: (i) => t("室内温度 {0}°C", "Indoor temperature {0}°C", fmt(i / stepsPerDegree, 2)),
      formatValue: (v) => fmtPct(v),
    });
    methodLegend("method-wcc-legend", ALPHAS);
    if (results) {
      const rows = ALPHAS.map(({ key }) => {
        const run = results[key].direct_5h;
        return [key, fmt(run.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day, 2),
          fmt(run.HeatPump.restart_first_slot_peak_mw_e, 2)];
      });
      $("#method-wcc-results").innerHTML = methodTable([t("α · 冬季 5h 停机", "α · Winter 5h stop"), t("冷暴露 <19°C · K·h/户·日", "Cold exposure <19°C · K·h/dw·d"), t("22:00 热泵重启峰 · MWₑ", "22:00 heat pump restart peak · MWₑ")], rows);
    }
  }

  function methodLineChart(id, label, lines, {
    height = 295, ticks, unit, yMax, windows = [], holdLast = false,
    formatY = fmtInt, tooltipTitle, formatValue, reference,
  }) {
    const n = lines[0].data.length;
    const xMax = holdLast ? n : n - 1;
    const max = yMax ?? niceMax(Math.max(...lines.flatMap(({ data }) => data)) * 1.06, 0.1);
    const frame = methodFrame(id, label, height, xMax, max);
    const { box, svg, x, y, width } = frame;
    for (const window of windows) {
      svg.appendChild(svgEl("rect", {
        x: x(window.from), y: y(max), width: x(window.to) - x(window.from),
        height: y(0) - y(max), fill: window.color,
      }));
    }
    const visibleTicks = holdLast && width < 440 ? ticks.filter((_, i) => i % 2 === 0) : ticks;
    methodGrid(frame, visibleTicks, unit, formatY);
    if (reference) {
      const cx = x(reference.index);
      svg.append(
        svgEl("line", { x1: cx, x2: cx, y1: y(max), y2: y(0), stroke: "#899c98",
          "stroke-dasharray": "2 4", "data-setpoint-reference": reference.index }),
        svgEl("text", { x: cx, y: y(max) - 8, "text-anchor": "middle", fill: "#486062" }, reference.label),
      );
    }
    const points = (data) => {
      const trace = data.map((v, i) => `${x(i).toFixed(2)},${y(v).toFixed(2)}`);
      if (holdLast) trace.push(`${x(n)},${y(data[n - 1])}`);
      return trace;
    };
    for (const line of lines) {
      if (!line.fill) continue;
      const lower = line.lower || Array(n).fill(0);
      svg.appendChild(svgEl("polygon", {
        points: points(line.data).concat(points(lower).reverse()).join(" "), fill: line.fill,
      }));
    }
    for (const line of lines) {
      svg.appendChild(svgEl("polyline", {
        points: points(line.data).join(" "), fill: "none", stroke: line.color,
        "stroke-width": line.dash ? 1.7 : 2, "stroke-dasharray": line.dash || "",
      }));
    }
    const tip = makeTooltip(box);
    const crosshair = svgEl("line", {
      x1: x(0), x2: x(0), y1: y(max), y2: y(0), stroke: "#657b77",
      "stroke-dasharray": "3 3", visibility: "hidden",
    });
    const hit = svgEl("rect", {
      x: x(0), y: y(max), width: x(xMax) - x(0), height: y(0) - y(max),
      fill: "transparent", class: "inspector-hover",
    });
    hit.addEventListener("pointermove", (e) => {
      const bounds = svg.getBoundingClientRect();
      const cursor = (e.clientX - bounds.left) * width / bounds.width;
      const index = Math.max(0, Math.min(n - 1, Math.round((cursor - x(0)) / (x(1) - x(0)))));
      crosshair.setAttribute("x1", x(index));
      crosshair.setAttribute("x2", x(index));
      crosshair.setAttribute("visibility", "visible");
      tip.innerHTML = `<div class="tt-title">${esc(tooltipTitle(index))}</div>` + lines.map((line) =>
        `<div class="tt-row"><span><i class="tt-dot" style="background:${line.color}"></i>${esc(line.tooltipName || line.name)}</span><strong>${esc(formatValue((line.tooltipData || line.data)[index]))}</strong></div>`
      ).join("");
      positionTooltip(box, tip, e.clientX, e.clientY);
    });
    hit.addEventListener("pointerleave", () => {
      crosshair.setAttribute("visibility", "hidden");
      tip.hidden = true;
    });
    svg.append(crosshair, hit);
  }

  function methodDayOptions(day, windows) {
    return {
      ticks: Array.from({ length: 9 }, (_, i) => [i * 12, `${String(i * 3).padStart(2, "0")}:00`]),
      unit: t("当地标准时 · 功率 (MWₑ)", "Local standard time · Power (MWₑ)"), windows, holdLast: true,
      tooltipTitle: (i) => day.timestamps[i].replace("T", " ").slice(0, 16),
      formatY: (v) => fmt(v, Number.isInteger(v) ? 0 : 1),
      formatValue: (v) => `${fmt(v, 2)} MWₑ`,
    };
  }

  function renderDrDay() {
    const season = state.method.season;
    const day = state.core.method_reference.single_day_demo[`${season}_day`];
    if (!day) return;
    const winter = season === "winter";
    const field = winter ? "hp_elec_mw" : "cool_elec_mw";
    const description = winter ? t("热泵供暖用电", "Heat pump heating electricity") : t("热泵制冷用电", "Heat pump cooling electricity");
    const pv = { name: t("屋顶光伏 PV (50%)", "Rooftop PV (50%)"), color: "#b87a1c", fill: "#b87a1c1c", data: day.arms.baseline.pv_50_mw };
    const colors = ["#647279", "#1b8a5a", "#b54826", "#40648c", "#713348"];
    const lines = ARMS.map((arm, i) => ({
      name: ARM_META[arm].label, dash: ARM_META[arm].dash, color: colors[i], data: day.arms[arm][field],
    }));
    const windows = Object.values(METHOD_WINDOWS);
    $("#method-day-caption").textContent = t("{0} · {1} · {2}°C · {3}与光伏发电", "{0} · {1} ({2}°C) · {3} and PV generation", day.date, winter ? t("评估周日均室外温度最低日", "Lowest daily mean outdoor temperature in the week") : t("评估周日均室外温度最高日", "Highest daily mean outdoor temperature in the week"), fmt(day.mean_t_out_C, 1), description);
    const options = methodDayOptions(day, windows);
    methodLineChart("method-day-chart", t("五类 DR · {0}与光伏发电", "Five DR cases · {0} and PV generation", description),
      [pv, ...lines.slice(1), lines[0]], {
        ...options, tooltipTitle: (i) => t("{0} · 室外 {1}°C", "{0} · Outdoors {1}°C", options.tooltipTitle(i), fmt(day.arms.baseline.t_out_C[i], 1)),
      });
    methodLegend("method-day-legend", [...lines, pv, ...windows]);
  }

  function methodSurveyBars(id, label, categories, series) {
    const frame = methodFrame(id, label, 201, categories.length, 1, { left: 42, right: 10, top: 16, bottom: 27 });
    methodGrid(frame, categories.map((name, i) => [i + 0.5, name]), "", (v) => fmtPct(v, 0));
    const { svg, x, y } = frame;
    const bw = Math.min(27, (x(1) - x(0) - 16) / series.length);
    for (let i = 0; i < categories.length; i++) {
      series.forEach(({ data, color, name }, j) => {
        const value = data[i];
        if (!Number.isFinite(value)) return;
        const bar = svgEl("rect", {
          x: x(i + 0.5) + (j - series.length / 2) * bw, y: y(value),
          width: bw - 2, height: Math.max(1, y(0) - y(value)), fill: color,
        });
        bar.appendChild(svgEl("title", {}, `${categories[i]} · ${name} · ${fmtPct(value)}`));
        svg.appendChild(bar);
      });
    }
    const legend = document.createElement("div");
    legend.id = `${id}-legend`;
    legend.className = "legend-row";
    frame.box.appendChild(legend);
    methodLegend(legend.id, series);
  }

  function renderSurvey(stats) {
    const groups = stats.by_housing;
    $("#method-survey-summary").textContent =
      t("{0} 份问卷，{1} 份进入住宅类型采样池（独栋 SFH {2}，多户 MFH {3}）。每户按住宅类型从对应池抽取。", "Of {0} survey respondents, {1} enter the sampling pools ({2} single-family and {3} multi-family). Households draw from their housing type’s pool.", fmtInt(stats.total_respondents), fmtInt(stats.matched_respondents), fmtInt(groups.SFH.n), fmtInt(groups.MFH.n));
    const groupsOrder = [
      { key: "SFH", name: t("独栋 SFH", "Single-family (SFH)"), color: "#486863" },
      { key: "MFH", name: t("多户 MFH", "Multi-family (MFH)"), color: "#97b1a9" },
    ];
    methodSurveyBars("method-survey-thermal", t("独栋和多户住宅的温控容忍度与晚间拒参率", "Temperature tolerance and evening refusal by housing type"),
      ["0 K", "1.5 K", "3.0 K", t("晚间拒参", "Evening refusal")], groupsOrder.map(({ key, ...style }) => {
        const group = groups[key];
        return { key, ...style, data: [...["0.0", "1.5", "3.0"].map((k) => group.tolerance_K[k]), group.never_evening] };
      }));
    const rows = groupsOrder.map(({ key, name }) => {
      const group = groups[key];
      const prob = group.voluntary_accept_prob;
      return [name, fmtPct(prob.mean), fmtPct(prob.median), `${fmtPct(prob.q1)}–${fmtPct(prob.q3)}`,
        ...prob.histogram.counts.map(fmtInt), fmtPct(group.hems_consent.overall)];
    });
    $("#method-survey-probabilities").innerHTML = methodTable(
      [t("自愿参加概率", "Voluntary enrollment"), t("均值", "Mean"), t("中位数", "Median"), t("四分位区间", "IQR"), "0–20%", "20–40%", "40–60%", "60–80%", "80–100%", t("至少一台同意托管", "Any HEMS consent")],
      rows,
    );
  }

  function renderWetSurvey() {
    const group = state.core.method_reference.survey_stats.by_housing[state.method.wetHousing];
    const series = [
      { key: "consent", name: t("同意 HEMS 托管", "HEMS consent"), color: "#286a65", data: DEVICES.map(({ key }) => group.hems_consent[key]) },
      ...[
        ["1", "#748c87"], ["4", "#a8bdb5"], ["24", "#c6a96f"],
      ].map(([delay, color]) => ({
        key: delay, name: `${delay} h`, color, data: DEVICES.map(({ key }) => group.wet_delay_max_h[key][delay]),
      })),
    ];
    methodSurveyBars("method-survey-wet", t("{0} 湿家电 HEMS 托管与可接受推迟时长", "{0} wet-appliance HEMS consent and delay limits", state.method.wetHousing),
      DEVICES.map(({ name }) => name), series);
  }

  function renderReplaySummary() {
    const trajectories = state.core.meta.appliance_trajectories_per_season || {};
    $("#method-replay-summary").textContent =
      t("GMM 读取 13 项社会人口学输入，下游加入聚类标签形成 14 项。16 户洛桑住户各生成 10 条随机轨迹，冬季 {0} 条、春季 {1} 条。夏季采用对齐星期的春季回放。", "The GMM takes 13 demographic features. The occupancy and appliance models also receive the derived cluster label. Each of 16 Lausanne households has 10 stochastic profiles, with {0} winter and {1} spring profiles. Summer uses spring profiles aligned by weekday.", fmtInt(trajectories.winter), fmtInt(trajectories.spring));
  }

  function renderWetDay(day) {
    if (!day) return;
    const base = day.arms.baseline;
    const dry = { name: t("非湿家电基础负荷（照明 / 常载 / 厨电）", "Base load (lighting, continuous loads, cooking)"), data: base.base_dry_mw, color: "#69847f", fill: "#69847f34" };
    const wetLines = [
      ["baseline", t("基准 + 湿家电", "Baseline + wet appliances"), "#5a6f72", "5,4"],
      ["voluntary_dual", t("自愿 + 湿家电", "Voluntary + wet appliances"), "#1b8a5a", "2,3"],
      ["direct_2h_staggered", t("直控 + 湿家电", "Direct + wet appliances"), "#b54826", ""],
    ].map(([key, name, color, dash]) => ({
      key, name, color, dash, data: day.arms[key].non_hvac_mw,
      tooltipData: day.arms[key].wet_mw, tooltipName: name.replace(" + ", " · "),
    }));
    const [baseline, voluntary, direct] = wetLines;
    baseline.fill = "#a0beb670";
    baseline.lower = dry.data;
    const windows = [METHOD_WINDOWS.solar, { ...METHOD_WINDOWS.evening, name: t("17:00–22:00 晚峰移峰窗", "17:00–22:00 evening shifting window") }];
    $("#method-nonhvac-caption").textContent =
      t("{0} · 春季评估周直控湿家电曲线变动最大日。各总负荷曲线为基础负荷叠加对应的湿家电负荷。", "{0} · Spring evaluation day with the largest change in wet-appliance load under direct control. Each total combines the same base load with its wet-appliance profile.", day.date);
    methodLineChart("method-nonhvac-chart", t("非暖通基础负荷与三种湿家电移峰情景", "Non-HVAC base load and three wet-appliance schedules"),
      [dry, direct, voluntary, baseline], methodDayOptions(day, windows));
    methodLegend("method-nonhvac-legend", [dry, baseline, voluntary, direct, ...windows]);
  }

  init();
})();
