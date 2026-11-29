(() => {
  "use strict";

  const ARMS = ["baseline", "voluntary_dual", "direct_2h_sync", "direct_2h_staggered", "direct_5h"];
  const ARM_META = {
    baseline:            { label: "基准无干预",     short: "Baseline",    color: "#0b6e72", dash: "5,4" },
    voluntary_dual:      { label: "自愿双窗口",     short: "Voluntary",   color: "#2f7d5b", dash: "" },
    direct_2h_sync:      { label: "直控 2h 同步",   short: "2h Sync",     color: "#b84a27", dash: "" },
    direct_2h_staggered: { label: "直控 2h 错峰",   short: "2h Stagger",  color: "#c7821b", dash: "" },
    direct_5h:           { label: "直控 5h 停机",   short: "5h Stop",     color: "#8f2431", dash: "" },
  };
  const WEEK_LABELS = {
    winter: "冬季峰值周 (Jan 15–21)",
    spring: "春季高光周 (Apr 16–22)",
    summer: "夏季热浪周 (Aug 7–13)",
  };
  const HEAT_LABELS = {
    HeatPump: "热泵 HeatPump",
    DistrictHeating: "区域热网 DH",
    Other: "其他燃料 (气/油/木)",
  };
  const CLASS_LABELS = {
    SFH: "独栋 SFH",
    MFH_small: "小型多户 (2–6)",
    MFH_medium: "中型多户 (7–15)",
    MFH_large: "大型多户 (16+)",
  };

  // Stylized Lac Léman northern shoreline (lon, lat) & key Lausanne landmarks for spatial map context.
  const LAKE_SHORELINE = [
    [6.500, 46.508], [6.535, 46.507], [6.565, 46.506], [6.588, 46.512],
    [6.605, 46.512], [6.628, 46.506], [6.648, 46.507], [6.666, 46.506],
    [6.688, 46.501], [6.715, 46.495], [6.745, 46.489], [6.805, 46.485],
  ];
  const LANDMARKS = [
    { name: "EPFL / Ecublens", lon: 6.566, lat: 46.520 },
    { name: "Renens / Malley", lon: 6.592, lat: 46.534 },
    { name: "Ouchy",           lon: 6.628, lat: 46.508 },
    { name: "Lausanne Centre", lon: 6.633, lat: 46.521 },
    { name: "Blécherette",     lon: 6.614, lat: 46.544 },
    { name: "Sallaz / Vennes", lon: 6.655, lat: 46.544 },
    { name: "Pully",           lon: 6.662, lat: 46.511 },
    { name: "Épalinges",       lon: 6.671, lat: 46.550 },
    { name: "Lutry",           lon: 6.687, lat: 46.505 },
    { name: "Crissier",        lon: 6.578, lat: 46.552 },
  ];

  const state = {
    core: null,
    layer: "overview",
    week: "winter",
    arm: "direct_2h_staggered",
    pv: "pv_50",
    tradeoffMode: "grid",
    sensMode: "alpha",
    spatialLayer: "hp_share",
    spatialHighlightInsp: false,
    pinnedGrid: null,
    annualMode: "electric",
    tsView: "diurnal",
    tsChannel: "hp_total",
    equityDim: "heatingSystem",
    inspEgid: null,
    inspDay: "all",
    inspCache: new Map(),
    inspectorSet: new Set(),
    inspectorIndexByEgid: new Map(),
    buildingsByEgid: new Map(),
    spatialCellsGeom: [],
    hoveredGrid: null,
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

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
    const label = sys === "Other" && raw ? `${raw} (基准)` : (sys === "HeatPump" ? "热泵 HP" : sys === "DistrictHeating" ? "区域热网 DH" : sys);
    return `<span class="tag ${cls}">${esc(label)}</span>`;
  }

  function niceMax(val, minFloor = 1) {
    const m = Math.max(val, minFloor);
    const pow = Math.pow(10, Math.floor(Math.log10(m)));
    const frac = m / pow;
    const step = frac <= 1.2 ? 1.2 : frac <= 1.5 ? 1.5 : frac <= 2 ? 2 : frac <= 2.5 ? 2.5 : frac <= 3 ? 3 : frac <= 4 ? 4 : frac <= 5 ? 5 : frac <= 6 ? 6 : frac <= 8 ? 8 : 10;
    return step * pow;
  }

  /* =========================================================================
   * BOOTSTRAP & EVENT WIRING
   * ========================================================================= */
  async function init() {
    try {
      const resp = await fetch("data/core.json");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      state.core = await resp.json();
      $("#loading-banner").hidden = true;

      for (const row of state.core.buildings_table) state.buildingsByEgid.set(row.egid, row);
      for (const item of state.core.inspector_index) {
        state.inspectorSet.add(item.egid);
        state.inspectorIndexByEgid.set(item.egid, item);
      }

      renderHeader();
      setupControls();
      setupInspectorPicker();
      renderActiveLayer();
    } catch (err) {
      $("#loading-banner").textContent = `加载数据失败：${err.message}（请通过本地 HTTP 服务打开本页面）`;
      $("#loading-banner").style.background = "#fbece7";
      $("#loading-banner").style.color = "#b84a27";
    }
  }

  function renderHeader() {
    const m = state.core.meta;
    $("#header-badges").innerHTML = `
      <span class="badge accent">${fmtInt(m.population_buildings)} 栋总存量 · ${fmtInt(m.population_dwellings)} 户</span>
      <span class="badge">${fmtInt(m.sample_buildings)} 栋分层抽样 · ${state.core.spatial_grids.length} 网格</span>
      <span class="badge">2R2C 校验 &lt; 10⁻¹⁴ K</span>
      <span class="badge">可逆热泵制冷 · 变 COP</span>
    `;
    $("#footer-provenance").innerHTML = `
      <span>情景：${esc(m.scenario)} · 全年 8,760h 仿真 ${fmt(m.annual_runtime_s, 1)}s · 问卷 ${m.survey_rows} 户 · 湿家电池 ${m.appliance_trajectories_per_season.winter} 轨迹/季</span>
      <span>单位约定：热泵与全城用电以 MWₑ / MWhₑ 计，区域热网与其他热源以 MWₜₕ / MWhₜₕ 独立核算</span>
    `;
  }

  function setupControls() {
    $$(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchLayer(btn.dataset.layer));
    });
    $("#ctrl-week").addEventListener("change", (e) => {
      state.week = e.target.value;
      renderActiveLayer();
    });
    $("#ctrl-arm").addEventListener("change", (e) => {
      state.arm = e.target.value;
      renderActiveLayer();
    });
    $("#ctrl-pv").addEventListener("change", (e) => {
      state.pv = e.target.value;
      renderActiveLayer();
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
      if (state.inspEgid && state.inspCache.has(state.inspEgid)) {
        renderInspectorDetail(state.inspCache.get(state.inspEgid));
      }
    });
    ["#flt-search", "#flt-heat", "#flt-class", "#flt-sort", "#flt-insp-only"].forEach((sel) => {
      $(sel).addEventListener("input", renderBuildingsTable);
      $(sel).addEventListener("change", renderBuildingsTable);
    });

    window.addEventListener("resize", () => {
      if (state.layer === "spatial") renderSpatial();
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
    renderActiveLayer();
  }

  function renderActiveLayer() {
    if (!state.core) return;
    if (state.layer === "overview") renderOverview();
    else if (state.layer === "spatial") renderSpatial();
    else if (state.layer === "temporal") renderTemporal();
    else if (state.layer === "inspector") renderInspectorLayer();
  }

  /* =========================================================================
   * LAYER 1: OVERVIEW & MECHANISM COMPARISON
   * ========================================================================= */
  function renderOverview() {
    const wk = state.core.weeks[state.week];
    const base = wk.arms.baseline.kpis;
    const cur = wk.arms[state.arm].kpis;
    const pv = cur[state.pv];
    const isSummer = state.week === "summer";
    const armLabel = ARM_META[state.arm].label;

    const evRed = cur.HeatPump.evening_peak_reduction_mw_e;
    const ramp = cur.HeatPump.restart_max_15min_ramp_mw_e;
    const syncRamp = wk.arms.direct_2h_sync.kpis.HeatPump.restart_max_15min_ramp_mw_e;
    const rampPill = state.arm === "direct_2h_staggered"
      ? `<span class="kpi-pill good">较同步 2h 降爬坡 ${fmt((1 - ramp / Math.max(syncRamp, 1e-6)) * 100, 0)}%</span>`
      : ramp > 15 ? `<span class="kpi-pill bad">存在集中反弹冲击</span>`
      : `<span class="kpi-pill good">爬坡平稳</span>`;

    const coldAll = cur.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day;
    const hotAll = cur.comfort.all.occupied_hot_dwelling_K_h_per_dwelling_day;
    const hotHP = cur.comfort.HeatPump.occupied_hot_dwelling_K_h_per_dwelling_day;
    const hotOther = cur.comfort.Other.occupied_hot_dwelling_K_h_per_dwelling_day;
    const viol = cur.willingness_violations.share_any_violation;

    $("#overview-kpis").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">热泵晚高峰负荷 · ${esc(armLabel)}</div>
        <div class="kpi-val">${fmt(cur.HeatPump.evening_peak_mw_e, 2)}<small>MWₑ</small></div>
        <div class="kpi-sub">基准 ${fmt(base.HeatPump.evening_peak_mw_e, 2)} MWₑ · 削减 <strong>${fmtSign(evRed, 2)} MWₑ</strong><br>重启最大 15min 爬坡 <strong>${fmt(ramp, 2)} MWₑ</strong></div>
        ${rampPill}
      </div>
      <div class="kpi-card amber">
        <div class="kpi-label">区域光伏新增消纳 ΔE_reg (${state.pv === "pv_50" ? "PV50" : "PV70"})</div>
        <div class="kpi-val">${fmtSign(pv.delta_E_reg_mwh, 1)}<small>MWh/周</small></div>
        <div class="kpi-sub">区域消纳率 <strong>${fmtPct(pv.regional_self_consumption)}</strong> vs 单体自用率 <strong>${fmtPct(pv.private_self_consumption)}</strong><br>净购电节省 ${fmtSign(pv.grid_net_import_savings_mwh, 1)} MWh</div>
        <span class="kpi-pill good">区域协同显著优于单体自用</span>
      </div>
      <div class="kpi-card slate">
        <div class="kpi-label">热网 CAD 与其他热源（热力单列）</div>
        <div class="kpi-val">${fmt(cur.DistrictHeating.energy_mwh_th, 0)}<small>MWhₜₕ</small></div>
        <div class="kpi-sub">区域热网晚峰 <strong>${fmt(cur.DistrictHeating.evening_peak_mw_th, 2)} MWₜₕ</strong>（削减 ${fmtSign(cur.DistrictHeating.evening_peak_reduction_mw_th, 2)}）<br>气/油/木基准周耗热 ${fmt(cur.Other.energy_mwh_th, 0)} MWhₜₕ</div>
        <span class="kpi-pill warn">电热单位严格解耦汇报</span>
      </div>
      <div class="kpi-card terra">
        <div class="kpi-label">${isSummer ? "夏季在室过热暴露 (>26°C)" : "冬季/春在室冷暴露 (<19°C)"}</div>
        <div class="kpi-val">${fmt(isSummer ? hotAll : coldAll, 2)}<small>K·h/户·日</small></div>
        <div class="kpi-sub">${
          isSummer
            ? `热泵房 (可逆制冷) <strong>${fmt(hotHP, 3)}</strong> vs 非热泵房 <strong>${fmt(hotOther, 2)}</strong><br>全城最高室温 ${fmt(cur.comfort.all.maximum_t_air_C, 1)}°C`
            : `全城最低室温 <strong>${fmt(cur.comfort.all.minimum_t_air_C, 1)}°C</strong>（基准 ${fmt(base.comfort.all.minimum_t_air_C, 1)}°C）<br>在室均温 ${fmt(cur.comfort.all.occupied_mean_t_air_C, 2)}°C`
        }</div>
        <span class="kpi-pill ${(isSummer ? hotOther : coldAll) > 1.0 ? "bad" : "good"}">${isSummer ? "无冷源建筑过热公平缺口显著" : (coldAll > 1 ? "轻质老宅出现明显冷暴露" : "整体维持热舒适区间")}</span>
      </div>
      <div class="kpi-card sage">
        <div class="kpi-label">居民意愿违背率 &amp; 湿家电转移</div>
        <div class="kpi-val">${fmtPct(viol, 1)}<small>住户</small></div>
        <div class="kpi-sub">湿家电转移 <strong>${fmt(cur.appliances.wet_kwh_shifted / 1000, 1)} MWh</strong>（中位推迟 ${fmt(cur.appliances.chore_delay_median_h, 2)} h）<br>P90 推迟 ${fmt(cur.appliances.chore_delay_p90_h, 1)} h · 任务数 ${fmtInt(cur.appliances.moved_tasks)}</div>
        <span class="kpi-pill ${viol < 0.05 ? "good" : viol < 0.4 ? "warn" : "bad"}">${viol < 0.05 ? "零强制违背" : "强制控温触发高意愿冲突"}</span>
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
    let unit = "";
    if (mode === "grid") {
      unit = "MWₑ";
      series = [
        { key: "evPk",  name: "晚高峰热泵峰值 (17–22h)", color: "#0b6e72", get: (a) => wk.arms[a].kpis.HeatPump.evening_peak_mw_e },
        { key: "rstPk", name: "重启窗口峰值 (MWₑ)",      color: "#c7821b", get: (a) => wk.arms[a].kpis.HeatPump.restart_peak_mw_e },
        { key: "ramp",  name: "最大 15min 爬坡冲击",     color: "#b84a27", get: (a) => wk.arms[a].kpis.HeatPump.restart_max_15min_ramp_mw_e },
      ];
    } else if (mode === "pv") {
      unit = "% / MWh";
      series = [
        { key: "privSc", name: "单体光伏自用率 (%)", color: "#5c7378", get: (a) => wk.arms[a].kpis[state.pv].private_self_consumption * 100 },
        { key: "regSc",  name: "区域光伏消纳率 (%)", color: "#0b6e72", get: (a) => wk.arms[a].kpis[state.pv].regional_self_consumption * 100 },
        { key: "dE",     name: "区域新增消纳 ΔE (×0.2 MWh)", color: "#c7821b", get: (a) => Math.max(0, wk.arms[a].kpis[state.pv].delta_E_reg_mwh * 0.2), raw: (a) => wk.arms[a].kpis[state.pv].delta_E_reg_mwh },
      ];
    } else {
      unit = "";
      const isSummer = state.week === "summer";
      series = [
        { key: "viol", name: "意愿/容忍度违背率 (%)", color: "#8f2431", get: (a) => wk.arms[a].kpis.willingness_violations.share_any_violation * 100 },
        { key: "comf", name: isSummer ? "过热暴露 ×10 (K·h/户·日)" : "冷暴露 ×10 (K·h/户·日)", color: "#b84a27",
          get: (a) => (isSummer ? wk.arms[a].kpis.comfort.all.occupied_hot_dwelling_K_h_per_dwelling_day : wk.arms[a].kpis.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day) * 10,
          raw: (a) => isSummer ? wk.arms[a].kpis.comfort.all.occupied_hot_dwelling_K_h_per_dwelling_day : wk.arms[a].kpis.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day },
        { key: "wet",  name: "湿家电转移量 (×0.3 MWh)", color: "#2f7d5b", get: (a) => (wk.arms[a].kpis.appliances.wet_kwh_shifted / 1000) * 0.3, raw: (a) => wk.arms[a].kpis.appliances.wet_kwh_shifted / 1000 },
      ];
    }

    const W = 680, H = 290, M = { t: 28, r: 20, b: 56, l: 54 };
    const cw = W - M.l - M.r, ch = H - M.t - M.b;
    const allVals = ARMS.flatMap((a) => series.map((s) => s.get(a)));
    const yMax = niceMax(Math.max(...allVals, 1) * 1.12, 10);
    const yScale = (v) => M.t + ch - (Math.max(0, v) / yMax) * ch;

    box.innerHTML = "";
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}` });
    const tip = makeTooltip(box);

    // Legend top
    series.forEach((s, i) => {
      const gx = M.l + i * 205;
      svg.appendChild(svgEl("rect", { x: gx, y: 6, width: 10, height: 10, rx: 2, fill: s.color }));
      svg.appendChild(svgEl("text", { x: gx + 15, y: 15, fill: "#486062", "font-size": 11.5, "font-weight": 600 }, s.name));
    });

    // Y grid
    for (let k = 0; k <= 4; k++) {
      const val = (yMax * k) / 4;
      const y = yScale(val);
      svg.appendChild(svgEl("line", { x1: M.l, y1: y, x2: W - M.r, y2: y, stroke: k === 0 ? "#8da09d" : "#e5ece9", "stroke-width": 1 }));
      svg.appendChild(svgEl("text", { x: M.l - 8, y: y + 4, "text-anchor": "end", fill: "#6c8082", "font-size": 11 }, fmt(val, yMax < 10 ? 1 : 0)));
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
            const u = mode === "grid" ? "MWₑ" : (ss.key === "dE" ? "MWh" : ss.key === "wet" ? "MWh" : ss.key === "comf" ? "K·h/户·日" : "%");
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
            x: bx + barW / 2, y: y - 4, "text-anchor": "middle", fill: "#364c4e", "font-size": 9.8, "font-weight": 650,
          }, mode === "social" && s.key === "comf" ? fmt(labelVal, 2) : fmt(labelVal, labelVal >= 100 ? 0 : 1)));
        }
      });

      svg.appendChild(svgEl("text", {
        x: cx, y: H - 30, "text-anchor": "middle",
        fill: isSelected ? "#0b6e72" : "#3a5153", "font-size": 11.5, "font-weight": isSelected ? 750 : 600,
      }, ARM_META[arm].label));
      svg.appendChild(svgEl("text", {
        x: cx, y: H - 15, "text-anchor": "middle", fill: "#7a8f91", "font-size": 10,
      }, ARM_META[arm].short));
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
      const labels = ["α = 0.0 (纯气候补偿)", "α = 0.25 (主基准)", "α = 1.0 (全温控阀)"];
      const series = [
        { name: "5h 停机冷暴露 (K·h/户·日)", color: "#b84a27", get: (a) => sens.alpha_winter[a].direct_5h.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day },
        { name: "2h 错峰冷暴露 (K·h/户·日)", color: "#c7821b", get: (a) => sens.alpha_winter[a].direct_2h_staggered.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day },
        { name: "5h 重启峰值 (÷5 MWₑ)",      color: "#0b6e72", get: (a) => sens.alpha_winter[a].direct_5h.HeatPump.restart_peak_mw_e / 5, raw: (a) => sens.alpha_winter[a].direct_5h.HeatPump.restart_peak_mw_e },
      ];
      drawGroupedMiniBars(svg, box, tip, W, H, M, cw, ch, alphas, labels, series, (a, s) => s.raw ? `${fmt(s.raw(a), 2)} MWₑ` : `${fmt(s.get(a), 2)} K·h/户·日`);
      const c0 = sens.alpha_winter["0.0"].direct_5h.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day;
      const c25 = sens.alpha_winter["0.25"].direct_5h.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day;
      const c1 = sens.alpha_winter["1.0"].direct_5h.comfort.all.occupied_cold_dwelling_K_h_per_dwelling_day;
      const r0 = sens.alpha_winter["0.0"].direct_5h.HeatPump.restart_peak_mw_e;
      const r1 = sens.alpha_winter["1.0"].direct_5h.HeatPump.restart_peak_mw_e;
      sum.innerHTML = `<span><strong>核心机制：</strong>增强室温反馈 α 从 0→0.25→1.0 将 5h 停机冷暴露从 <strong>${fmt(c0, 2)}</strong> 降至 <strong>${fmt(c25, 2)}</strong> / <strong>${fmt(c1, 2)} K·h/户·日</strong>，同时将 22:00 重启峰值从 <strong>${fmt(r0, 1)}</strong> 推高至 <strong>${fmt(r1, 1)} MWₑ</strong>。</span>`;
    } else if (state.sensMode === "weekend") {
      const ws = sens.weekend_spring;
      const cats = ["voluntary_dual", "direct_2h_staggered"];
      const labels = ["自愿双窗口 (Voluntary)", "直接控制 2h 错峰"];
      const series = [
        { name: "关闭周末在家 · 日间湿家电转移 (MWh)", color: "#6c8082", get: (c) => ws.false[c].appliances.daytime_pv_wet_kwh_shifted / 1000 },
        { name: "开启周末在家 · 日间湿家电转移 (MWh)", color: "#0b6e72", get: (c) => ws.true[c].appliances.daytime_pv_wet_kwh_shifted / 1000 },
        { name: "区域光伏新增吸收 (MWh)",             color: "#c7821b", get: (c) => ws.true[c].appliances.daytime_regional_wet_pv_gain_kwh / 1000 },
      ];
      drawGroupedMiniBars(svg, box, tip, W, H, M, cw, ch, cats, labels, series, (c, s) => `${fmt(s.get(c), 2)} MWh`);
      const d = ws.enabled_minus_disabled.direct_2h_staggered;
      sum.innerHTML = `<span><strong>周末效应（春季）：</strong>开启周末白日在家情景后，直控日间湿家电转移增加 <strong>+${fmt(d.daytime_pv_wet_kwh_shifted / 1000, 2)} MWh</strong>，其中区域光伏吸收增加 <strong>+${fmt(d.daytime_regional_wet_pv_gain_kwh / 1000, 2)} MWh</strong>（是单体自用增量 +${fmt(d.daytime_private_wet_pv_gain_kwh / 1000, 2)} MWh 的 <strong>${fmt(d.daytime_regional_wet_pv_gain_kwh / Math.max(d.daytime_private_wet_pv_gain_kwh, 1e-6), 1)} 倍</strong>）。</span>`;
    } else {
      const pc = sens.pv_coverage;
      const cats = ["winter", "spring", "summer"];
      const labels = ["冬季周", "春季周", "夏季周"];
      const series = [
        { name: "PV50 区域消纳率 (%)", color: "#0b6e72", get: (w) => pc.pv_50[w][state.arm].regional_self_consumption * 100 },
        { name: "PV70 区域消纳率 (%)", color: "#52a3a6", get: (w) => pc.pv_70[w][state.arm].regional_self_consumption * 100 },
        { name: "PV50 单体自用率 (%)", color: "#c7821b", get: (w) => pc.pv_50[w][state.arm].private_self_consumption * 100 },
        { name: "PV70 单体自用率 (%)", color: "#e3b262", get: (w) => pc.pv_70[w][state.arm].private_self_consumption * 100 },
      ];
      drawGroupedMiniBars(svg, box, tip, W, H, M, cw, ch, cats, labels, series, (w, s) => `${fmt(s.get(w), 1)}%`);
      const a50 = state.core.annual_baseline.total.pv_50;
      const a70 = state.core.annual_baseline.total.pv_70;
      sum.innerHTML = `<span><strong>全年屋顶口径：</strong>50% 覆盖发电 <strong>${fmt(a50.generation_mwh / 1000, 1)} GWh/年</strong>（区域消纳 ${fmtPct(a50.regional_self_consumption)}）；70% 上限发电 <strong>${fmt(a70.generation_mwh / 1000, 1)} GWh/年</strong>（区域消纳 ${fmtPct(a70.regional_self_consumption)}，自给率提升至 ${fmtPct(a70.regional_self_sufficiency)}）。</span>`;
    }
    box.appendChild(svg);
  }

  function drawGroupedMiniBars(svg, box, tip, W, H, M, cw, ch, cats, labels, series, fmtTip) {
    const vals = cats.flatMap((c) => series.map((s) => s.get(c)));
    const yMax = niceMax(Math.max(...vals, 1) * 1.15, 1);
    const yScale = (v) => M.t + ch - (Math.max(0, v) / yMax) * ch;

    series.forEach((s, i) => {
      const col = i % 2, row = Math.floor(i / 2);
      const gx = M.l + col * 245, gy = 4 + row * 14;
      svg.appendChild(svgEl("rect", { x: gx, y: gy, width: 9, height: 9, rx: 2, fill: s.color }));
      svg.appendChild(svgEl("text", { x: gx + 13, y: gy + 8.5, fill: "#486062", "font-size": 10.5, "font-weight": 600 }, s.name));
    });

    const topShift = series.length > 2 ? 12 : 0;
    const effT = M.t + topShift, effCh = ch - topShift;
    const ys = (v) => effT + effCh - (Math.max(0, v) / yMax) * effCh;

    for (let k = 0; k <= 4; k++) {
      const val = (yMax * k) / 4;
      const y = ys(val);
      svg.appendChild(svgEl("line", { x1: M.l, y1: y, x2: W - M.r, y2: y, stroke: k === 0 ? "#8da09d" : "#e5ece9" }));
      svg.appendChild(svgEl("text", { x: M.l - 7, y: y + 4, "text-anchor": "end", fill: "#6c8082", "font-size": 10.5 }, fmt(val, yMax < 10 ? 1 : 0)));
    }

    const gw = cw / cats.length;
    const bw = Math.min(26, (gw - 26) / series.length);
    cats.forEach((cat, ci) => {
      const cx = M.l + ci * gw + gw / 2;
      const sx = cx - (series.length * (bw + 4) - 4) / 2;
      series.forEach((s, si) => {
        const val = s.get(cat);
        const y = ys(val);
        const h = Math.max(1, effT + effCh - y);
        const bx = sx + si * (bw + 4);
        const r = svgEl("rect", { x: bx, y, width: bw, height: h, rx: 3, fill: s.color });
        r.addEventListener("mousemove", (ev) => {
          const rows = series.map((ss) => `<div class="tt-row"><span><i class="tt-dot" style="background:${ss.color}"></i>${esc(ss.name)}</span><strong>${esc(fmtTip(cat, ss))}</strong></div>`).join("");
          tip.innerHTML = `<div class="tt-title">${esc(labels[ci])}</div>${rows}`;
          positionTooltip(box, tip, ev.clientX, ev.clientY);
        });
        r.addEventListener("mouseleave", () => { tip.hidden = true; });
        svg.appendChild(r);
        svg.appendChild(svgEl("text", { x: bx + bw / 2, y: y - 3, "text-anchor": "middle", fill: "#364c4e", "font-size": 9.5, "font-weight": 650 }, fmt(s.raw ? s.raw(cat) : val, (s.raw ? s.raw(cat) : val) >= 100 ? 0 : 1)));
      });
      svg.appendChild(svgEl("text", { x: cx, y: H - 14, "text-anchor": "middle", fill: "#3a5153", "font-size": 11, "font-weight": 650 }, labels[ci]));
    });
  }

  function renderOverviewScorecard() {
    const wk = state.core.weeks[state.week];
    const rows = ARMS.map((arm) => {
      const k = wk.arms[arm].kpis;
      const pv = k[state.pv];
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
          <td>${fmt(k.comfort.all.occupied_hot_dwelling_K_h_per_dwelling_day, 2)}</td>
          <td>${fmt(k.appliances.wet_kwh_shifted / 1000, 1)}</td>
          <td>${fmtPct(k.willingness_violations.share_any_violation, 1)}</td>
        </tr>
      `;
    }).join("");
    $("#table-overview-scorecard").innerHTML = `
      <table>
        <thead>
          <tr>
            <th>DR 机制 (${esc(WEEK_LABELS[state.week])})</th>
            <th>热泵周用电<br>(MWhₑ)</th>
            <th>热泵晚峰<br>(MWₑ)</th>
            <th>热泵重启峰<br>(MWₑ)</th>
            <th>重启 15m 爬坡<br>(MWₑ)</th>
            <th>区域热网晚峰<br>(MWₜₕ)</th>
            <th>区域 PV 增量<br>ΔE_reg (MWh)</th>
            <th>区域 / 单体<br>光伏消纳率</th>
            <th>在室冷暴露<br>(K·h/户·日)</th>
            <th>在室过热<br>(K·h/户·日)</th>
            <th>湿家电转移<br>(MWh)</th>
            <th>意愿违背<br>(% 住户)</th>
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
  const SPATIAL_SPECS = {
    hp_share:                     { label: "热泵渗透率", unit: "%",           get: (g) => g.hp_share * 100,                 palette: "teal",  fmt: (v) => `${fmt(v, 0)}%` },
    pv_share:                     { label: "屋顶光伏渗透率", unit: "%",       get: (g) => g.pv_share * 100,                 palette: "amber", fmt: (v) => `${fmt(v, 0)}%` },
    dh_share:                     { label: "区域热网渗透率", unit: "%",       get: (g) => g.dh_share * 100,                 palette: "slate", fmt: (v) => `${fmt(v, 0)}%` },
    winter_peak_shed_kw:          { label: "冬季错峰热泵削峰潜力", unit: "kWₑ", get: (g) => Math.max(0, g.winter_peak_shed_kw || 0), palette: "teal", fmt: (v) => `${fmt(v, 1)} kWₑ` },
    winter_cold_kh_per_dw_day:    { label: "冬季 5h 断供在室冷暴露", unit: "K·h/户·日", get: (g) => (g.winter_cold_kh_per_dw || 0) / 7, palette: "terra", fmt: (v) => `${fmt(v, 2)} K·h/户·日` },
    summer_overheat_kh_per_dw_day:{ label: "夏季基准在室过热暴露", unit: "K·h/户·日", get: (g) => (g.summer_overheat_kh_per_dw || 0) / 7, palette: "terra", fmt: (v) => `${fmt(v, 2)} K·h/户·日` },
    pv_50_annual_mwh:             { label: "屋顶光伏年发电量 (PV50)", unit: "MWh", get: (g) => g.pv_50_annual_mwh || 0,     palette: "amber", fmt: (v) => `${fmt(v, 1)} MWh` },
  };

  function colorForPalette(palette, t) {
    const u = Math.max(0, Math.min(1, t));
    const stops = {
      teal:  [[234, 244, 243], [134, 198, 198], [11, 110, 114], [10, 58, 66]],
      amber: [[253, 248, 232], [244, 206, 118], [204, 128, 22], [128, 66, 8]],
      terra: [[249, 241, 236], [239, 174, 138], [190, 76, 40],  [112, 24, 28]],
      slate: [[238, 241, 243], [164, 184, 194], [69, 102, 118], [26, 48, 60]],
    }[palette];
    const scaled = u * (stops.length - 1);
    const idx = Math.min(stops.length - 2, Math.floor(scaled));
    const f = scaled - idx;
    const a = stops[idx], b = stops[idx + 1];
    return `rgb(${Math.round(a[0] + (b[0] - a[0]) * f)},${Math.round(a[1] + (b[1] - a[1]) * f)},${Math.round(a[2] + (b[2] - a[2]) * f)})`;
  }

  let spatialWired = false;

  function renderSpatial() {
    drawSpatialCanvas();
    if (!spatialWired) {
      spatialWired = true;
      const canvas = $("#spatial-canvas");
      const tip = $("#spatial-tooltip");
      canvas.addEventListener("mousemove", (ev) => {
        const g = hitTestGrid(ev);
        if (g !== state.hoveredGrid) {
          state.hoveredGrid = g;
          drawSpatialCanvas();
        }
        if (!g) { tip.hidden = true; return; }
        const spec = SPATIAL_SPECS[state.spatialLayer];
        const inspHits = g.sampled_egids.filter((id) => state.inspectorSet.has(id)).length;
        tip.innerHTML = `
          <div class="tt-title">网格 (${g.grid_x}, ${g.grid_y}) · ${fmt(g.lat, 4)}°N, ${fmt(g.lon, 4)}°E</div>
          <div class="tt-row"><span>${esc(spec.label)}</span><strong>${esc(spec.fmt(spec.get(g)))}</strong></div>
          <div class="tt-row"><span>存量建筑 / 住户</span><strong>${g.n_buildings} 栋 / ${g.n_dwellings} 户</strong></div>
          <div class="tt-row"><span>热泵 / 光伏 / 热网</span><strong>${fmtPct(g.hp_share, 0)} / ${fmtPct(g.pv_share, 0)} / ${fmtPct(g.dh_share, 0)}</strong></div>
          <div class="tt-row"><span>抽样建筑 / 深度检验</span><strong>${g.sampled_egids.length} 栋 / ${inspHits} 栋</strong></div>
        `;
        positionTooltip($("#spatial-map-stage"), tip, ev.clientX, ev.clientY);
      });
      canvas.addEventListener("mouseleave", () => {
        state.hoveredGrid = null;
        $("#spatial-tooltip").hidden = true;
        drawSpatialCanvas();
      });
      canvas.addEventListener("click", (ev) => {
        const g = hitTestGrid(ev);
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
    renderSpatialDetail(state.pinnedGrid);
  }

  function hitTestGrid(ev) {
    const rect = $("#spatial-canvas").getBoundingClientRect();
    const mx = ev.clientX - rect.left, my = ev.clientY - rect.top;
    for (let i = state.spatialCellsGeom.length - 1; i >= 0; i--) {
      const c = state.spatialCellsGeom[i];
      if (mx >= c.x && mx <= c.x + c.w && my >= c.y && my <= c.y + c.h) return c.grid;
    }
    return null;
  }

  function drawSpatialCanvas() {
    const stage = $("#spatial-map-stage");
    const canvas = $("#spatial-canvas");
    const W = stage.clientWidth || 820;
    const H = stage.clientHeight || 540;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    const grids = state.core.spatial_grids;
    const spec = SPATIAL_SPECS[state.spatialLayer];
    const values = grids.map(spec.get).filter((v) => Number.isFinite(v));
    const sorted = [...values].sort((a, b) => a - b);
    const p96 = sorted[Math.floor(sorted.length * 0.96)] || 1;
    const maxV = state.spatialLayer.endsWith("_share") ? 100 : Math.max(p96, 1e-4);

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

    // Approximate WGS84 -> LV95 for shoreline & landmarks (accurate to ~20m around Lausanne)
    const lonLatToPx = (lon, lat) => {
      const lp = (lat * 3600 - 169028.66) / 10000;
      const bp = (lon * 3600 - 26782.5) / 10000;
      const e = 2600072.37 + 211455.93 * bp - 10938.51 * bp * lp - 0.36 * bp * lp * lp - 44.54 * bp * bp * bp;
      const n = 1200147.07 + 308807.95 * lp + 3745.25 * bp * bp + 76.63 * lp * lp - 194.56 * bp * bp * lp + 119.79 * lp * lp * lp;
      const gx = e / 250, gy = n / 250;
      return [offX + (gx - minGx) * cellPx, offY + (maxGy + 1 - gy) * cellPx];
    };

    ctx.clearRect(0, 0, W, H);

    // Draw stylized Lac Léman water polygon south of shoreline
    ctx.save();
    ctx.beginPath();
    LAKE_SHORELINE.forEach(([lon, lat], i) => {
      const [px, py] = lonLatToPx(lon, lat);
      if (i === 0) ctx.moveTo(0, py);
      ctx.lineTo(px, py);
    });
    ctx.lineTo(W, H);
    ctx.lineTo(0, H);
    ctx.closePath();
    ctx.fillStyle = "rgba(181, 217, 232, 0.55)";
    ctx.fill();
    ctx.strokeStyle = "rgba(86, 148, 174, 0.65)";
    ctx.lineWidth = 1.5;
    ctx.stroke();
    ctx.fillStyle = "rgba(44, 102, 126, 0.72)";
    ctx.font = "italic 600 13px system-ui, sans-serif";
    const [lx, ly] = lonLatToPx(6.62, 46.498);
    ctx.fillText("Lac Léman (日内瓦湖)", Math.max(20, lx - 55), Math.min(H - 14, ly + 12));
    ctx.restore();

    // Draw all 1,464 grid cells
    const geom = [];
    const gap = cellPx > 6 ? 0.6 : 0.2;
    for (const g of grids) {
      const x = offX + (g.grid_x - minGx) * cellPx;
      const y = offY + (maxGy - g.grid_y) * cellPx;
      const val = spec.get(g);
      const t = val / maxV;
      const hasInsp = g.sampled_egids.some((id) => state.inspectorSet.has(id));
      ctx.fillStyle = colorForPalette(spec.palette, t);
      ctx.globalAlpha = (state.spatialHighlightInsp && !hasInsp) ? 0.22 : 0.94;
      ctx.fillRect(x, y, Math.max(1.5, cellPx - gap), Math.max(1.5, cellPx - gap));
      if (state.spatialHighlightInsp && hasInsp) {
        ctx.globalAlpha = 1;
        ctx.strokeStyle = "#142628";
        ctx.lineWidth = 1.4;
        ctx.strokeRect(x, y, Math.max(1.5, cellPx - gap), Math.max(1.5, cellPx - gap));
      }
      geom.push({ x, y, w: cellPx, h: cellPx, grid: g });
    }
    ctx.globalAlpha = 1;
    state.spatialCellsGeom = geom;

    // Highlight pinned & hovered cells
    const drawOutline = (g, stroke, lw) => {
      if (!g) return;
      const x = offX + (g.grid_x - minGx) * cellPx;
      const y = offY + (maxGy - g.grid_y) * cellPx;
      ctx.strokeStyle = stroke;
      ctx.lineWidth = lw;
      ctx.strokeRect(x - 1, y - 1, cellPx + 2, cellPx + 2);
    };
    drawOutline(state.pinnedGrid, "#142628", 2.4);
    drawOutline(state.hoveredGrid, "#b84a27", 2.0);

    // Draw landmark reference labels cleanly
    ctx.font = "600 10.5px system-ui, sans-serif";
    for (const lm of LANDMARKS) {
      const [px, py] = lonLatToPx(lm.lon, lm.lat);
      if (px < 10 || px > W - 60 || py < 14 || py > H - 14) continue;
      ctx.beginPath();
      ctx.arc(px, py, 2.8, 0, Math.PI * 2);
      ctx.fillStyle = "#142628";
      ctx.fill();
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 1.2;
      ctx.stroke();
      ctx.lineWidth = 3;
      ctx.strokeStyle = "rgba(255,255,255,0.88)";
      ctx.strokeText(lm.name, px + 6, py + 3.5);
      ctx.fillStyle = "#142628";
      ctx.fillText(lm.name, px + 6, py + 3.5);
    }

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
    ctx.font = "600 10.5px system-ui, sans-serif";
    ctx.fillText("2 km", W - barPx / 2 - 28, H - 22);

    // Legend & summary
    const grad = [0, 0.33, 0.67, 1].map((u) => colorForPalette(spec.palette, u)).join(",");
    $("#spatial-legend").innerHTML = `
      <span>0</span>
      <span class="legend-bar" style="background:linear-gradient(90deg, ${grad})"></span>
      <span>${esc(spec.fmt(maxV))}${state.spatialLayer.endsWith("_share") ? "" : " (P96+)"}</span>
    `;
    const median = sorted[Math.floor(sorted.length / 2)] || 0;
    const mean = values.reduce((a, b) => a + b, 0) / Math.max(values.length, 1);
    $("#spatial-stats").textContent = `全部 ${grids.length} 个网格 · 中位数 ${spec.fmt(median)} · 均值 ${spec.fmt(mean)} · 最大 ${spec.fmt(sorted[sorted.length - 1] || 0)}`;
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
              <span style="color:#6c8082">${esc(CLASS_LABELS[b.dwelling_class] || b.dwelling_class)} · ${b.dwellings} 户 · ${esc(b.era)} · ${b.pvAdopted ? "有PV" : "无PV"}</span>
            </div>
            ${hasDeep ? `<button class="btn-jump" data-egid="${esc(b.egid)}">深度检验 →</button>` : `<span class="tag tag-other">在 480 表中</span>`}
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
      listHtml = `<p style="font-size:12px;color:#6c8082">该网格指标由 480 栋同分层均值回填（无直接抽样建筑）。邻近可深度检验建筑：</p>` +
        nearest.map(({ b, dist }) => `
          <div class="bldg-mini">
            <div>
              <strong>EGID ${esc(b.egid)}</strong> (${fmt(dist, 0)}m) ${heatTag(b.heatingSystem, b.raw_heating_system)}<br>
              <span style="color:#6c8082">${esc(CLASS_LABELS[b.dwelling_class] || b.dwelling_class)} · ${b.dwellings} 户 · ${esc(b.era)}</span>
            </div>
            <button class="btn-jump" data-egid="${esc(b.egid)}">深度检验 →</button>
          </div>
        `).join("");
    }

    $("#spatial-detail-body").innerHTML = `
      <div style="font-size:13px;font-weight:700;color:#0b6e72">网格 (${g.grid_x}, ${g.grid_y}) · ${fmt(g.lat, 4)}°N, ${fmt(g.lon, 4)}°E</div>
      <div class="side-kv-grid">
        <div class="side-kv"><div class="k">存量建筑 / 住户</div><div class="v">${g.n_buildings} 栋 · ${g.n_dwellings} 户</div></div>
        <div class="side-kv"><div class="k">新建建筑比例 (2050)</div><div class="v">${fmtPct(g.new_share, 0)}</div></div>
        <div class="side-kv"><div class="k">热泵渗透率 (HP)</div><div class="v">${fmtPct(g.hp_share, 1)}</div></div>
        <div class="side-kv"><div class="k">屋顶光伏渗透率 (PV)</div><div class="v">${fmtPct(g.pv_share, 1)}</div></div>
        <div class="side-kv"><div class="k">区域热网渗透率 (DH)</div><div class="v">${fmtPct(g.dh_share, 1)}</div></div>
        <div class="side-kv"><div class="k">冬季错峰热泵削峰</div><div class="v">${fmt(g.winter_peak_shed_kw, 1)} kWₑ</div></div>
        <div class="side-kv"><div class="k">冬季 5h 冷暴露</div><div class="v">${fmt((g.winter_cold_kh_per_dw || 0) / 7, 2)} K·h/户·日</div></div>
        <div class="side-kv"><div class="k">夏季基准过热暴露</div><div class="v">${fmt((g.summer_overheat_kh_per_dw || 0) / 7, 2)} K·h/户·日</div></div>
      </div>
      <div style="font-size:12.5px;font-weight:700;margin-top:4px">网格抽样与钻取检验</div>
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
        { key: "non_hvac_mwh_e",   name: "非暖通基础电", color: "#8ba4a8" },
        { key: "hp_heating_mwh_e", name: "热泵供暖电",   color: "#0b6e72" },
        { key: "hp_cooling_mwh_e", name: "热泵制冷电",   color: "#b84a27" },
      ];
      const maxLoad = Math.max(...months.map((m) => (monthly[m].total_electric_mwh_e) / 1000));
      const maxPV = Math.max(...months.map((m) => monthly[m].pv_70.generation_mwh / 1000));
      const yMax = niceMax(Math.max(maxLoad, maxPV) * 1.12, 10);
      const yScale = (v) => M.t + ch - (v / yMax) * ch;

      // Legend
      [...stacks, { name: "PV 50% 发电", color: "#c7821b", line: true }, { name: "PV 70% 上限", color: "#d99d3b", dash: true }].forEach((s, i) => {
        const gx = M.l + i * 104;
        if (s.line || s.dash) {
          svg.appendChild(svgEl("line", { x1: gx, y1: 11, x2: gx + 14, y2: 11, stroke: s.color, "stroke-width": 2.4, "stroke-dasharray": s.dash ? "4,3" : "" }));
        } else {
          svg.appendChild(svgEl("rect", { x: gx, y: 6, width: 9, height: 9, rx: 2, fill: s.color }));
        }
        svg.appendChild(svgEl("text", { x: gx + (s.line || s.dash ? 18 : 13), y: 14, fill: "#486062", "font-size": 10.2, "font-weight": 600 }, s.name));
      });

      for (let k = 0; k <= 4; k++) {
        const val = (yMax * k) / 4;
        const y = yScale(val);
        svg.appendChild(svgEl("line", { x1: M.l, y1: y, x2: W - M.r, y2: y, stroke: k === 0 ? "#8da09d" : "#e5ece9" }));
        svg.appendChild(svgEl("text", { x: M.l - 7, y: y + 4, "text-anchor": "end", fill: "#6c8082", "font-size": 10.5 }, `${fmt(val, 0)}`));
      }
      svg.appendChild(svgEl("text", { x: 14, y: M.t + ch / 2, fill: "#6c8082", "font-size": 10.5, transform: `rotate(-90 14 ${M.t + ch / 2})`, "text-anchor": "middle" }, "月度电量 (GWhₑ)"));

      const stepW = cw / 12, barW = stepW * 0.56;
      const pv50Pts = [], pv70Pts = [];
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
        pv70Pts.push(`${cx},${yScale(row.pv_70.generation_mwh / 1000)}`);

        const hit = svgEl("rect", { x: M.l + i * stepW, y: M.t, width: stepW, height: ch, fill: "transparent", style: "cursor:crosshair" });
        hit.addEventListener("mousemove", (ev) => {
          const pvObj = row[state.pv];
          tip.innerHTML = `
            <div class="tt-title">${m} 月 · 全城电力与光伏平衡</div>
            <div class="tt-row"><span>总用电负荷</span><strong>${fmt(row.total_electric_mwh_e / 1000, 2)} GWhₑ</strong></div>
            <div class="tt-row"><span>其中热泵供暖 / 制冷</span><strong>${fmt(row.hp_heating_mwh_e / 1000, 2)} / ${fmt(row.hp_cooling_mwh_e / 1000, 3)}</strong></div>
            <div class="tt-row"><span>PV 50% / 70% 发电</span><strong>${fmt(row.pv_50.generation_mwh / 1000, 2)} / ${fmt(row.pv_70.generation_mwh / 1000, 2)} GWh</strong></div>
            <div class="tt-row"><span>区域消纳率 vs 单体自用</span><strong>${fmtPct(pvObj.regional_self_consumption)} vs ${fmtPct(pvObj.private_self_consumption)}</strong></div>
          `;
          positionTooltip(box, tip, ev.clientX, ev.clientY);
        });
        hit.addEventListener("mouseleave", () => { tip.hidden = true; });
        svg.appendChild(hit);
        svg.appendChild(svgEl("text", { x: cx, y: H - 14, "text-anchor": "middle", fill: "#486062", "font-size": 10.8, "font-weight": 600 }, `${m}月`));
      });
      svg.appendChild(svgEl("polyline", { points: pv70Pts.join(" "), fill: "none", stroke: "#d99d3b", "stroke-width": 2, "stroke-dasharray": "4,3" }));
      svg.appendChild(svgEl("polyline", { points: pv50Pts.join(" "), fill: "none", stroke: "#c7821b", "stroke-width": 2.6 }));

      const pvTot = total[state.pv];
      sum.innerHTML = `
        <span>全年总用电 <strong>${fmt(total.total_electric_mwh_e / 1000, 1)} GWhₑ</strong>（热泵供暖 ${fmt(total.hp_heating_mwh_e / 1000, 1)} · 制冷 ${fmt(total.hp_cooling_mwh_e / 1000, 2)} · 非暖通 ${fmt(total.non_hvac_mwh_e / 1000, 1)}）</span>
        <span>${state.pv === "pv_50" ? "PV50" : "PV70"} 发电 <strong>${fmt(pvTot.generation_mwh / 1000, 1)} GWh</strong> · 区域消纳率 <strong>${fmtPct(pvTot.regional_self_consumption)}</strong> vs 单体自用率 <strong>${fmtPct(pvTot.private_self_consumption)}</strong></span>
      `;
    } else {
      const stacks = [
        { key: "dh_mwh_th",    name: "区域热网 (GWhₜₕ)",     color: "#c7821b" },
        { key: "other_mwh_th", name: "气/油/木热源 (GWhₜₕ)", color: "#8b9da0" },
        { key: "hp_heating_mwh_e", name: "热泵供暖用电 (GWhₑ)", color: "#0b6e72" },
      ];
      const yMax = niceMax(Math.max(...months.map((m) => (monthly[m].dh_mwh_th + monthly[m].other_mwh_th + monthly[m].hp_heating_mwh_e) / 1000)) * 1.1, 20);
      const yScale = (v) => M.t + ch - (v / yMax) * ch;
      stacks.forEach((s, i) => {
        const gx = M.l + i * 172;
        svg.appendChild(svgEl("rect", { x: gx, y: 6, width: 9, height: 9, rx: 2, fill: s.color }));
        svg.appendChild(svgEl("text", { x: gx + 14, y: 14, fill: "#486062", "font-size": 10.5, "font-weight": 600 }, s.name));
      });
      for (let k = 0; k <= 4; k++) {
        const val = (yMax * k) / 4;
        const y = yScale(val);
        svg.appendChild(svgEl("line", { x1: M.l, y1: y, x2: W - M.r, y2: y, stroke: k === 0 ? "#8da09d" : "#e5ece9" }));
        svg.appendChild(svgEl("text", { x: M.l - 7, y: y + 4, "text-anchor": "end", fill: "#6c8082", "font-size": 10.5 }, fmt(val, 0)));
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
            <div class="tt-title">${m} 月 · 分热源供暖量</div>
            <div class="tt-row"><span>热泵供暖用电</span><strong>${fmt(row.hp_heating_mwh_e / 1000, 2)} GWhₑ</strong></div>
            <div class="tt-row"><span>区域热网供热</span><strong>${fmt(row.dh_mwh_th / 1000, 2)} GWhₜₕ</strong></div>
            <div class="tt-row"><span>气/油/木供热</span><strong>${fmt(row.other_mwh_th / 1000, 2)} GWhₜₕ</strong></div>
          `;
          positionTooltip(box, tip, ev.clientX, ev.clientY);
        });
        hit.addEventListener("mouseleave", () => { tip.hidden = true; });
        svg.appendChild(hit);
        svg.appendChild(svgEl("text", { x: cx, y: H - 14, "text-anchor": "middle", fill: "#486062", "font-size": 10.8, "font-weight": 600 }, `${m}月`));
      });
      sum.innerHTML = `
        <span>全年热泵供暖用电 <strong>${fmt(total.hp_heating_mwh_e / 1000, 1)} GWhₑ</strong></span>
        <span>区域热网 <strong>${fmt(total.dh_mwh_th / 1000, 1)} GWhₜₕ</strong></span>
        <span>化石与木质热源 <strong>${fmt(total.other_mwh_th / 1000, 1)} GWhₜₕ</strong>（燃气 ${fmt(total.other_by_raw_heating_system.Gas / 1000, 1)} · 燃油 ${fmt(total.other_by_raw_heating_system.Oil / 1000, 1)} · 木质 ${fmt(total.other_by_raw_heating_system.Wood / 1000, 1)}）</span>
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
    let yMinFixed = 0;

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
        { name: "基准总用电", color: "#0b6e72", dash: "5,4", width: 1.8, data: getArr("baseline", "total_elec_mw") },
        { name: `${ARM_META[state.arm].label} 总用电`, color: "#b84a27", dash: "", width: 2.5, data: getArr(state.arm, "total_elec_mw") },
        { name: `屋顶光伏 ${state.pv === "pv_50" ? "PV50" : "PV70"}`, color: "#c7821b", dash: "", width: 2.1, fill: "rgba(199,130,27,0.14)", data: getArr("baseline", state.pv === "pv_50" ? "pv_50_mw" : "pv_70_mw") },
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
      yMinFixed = null;
      lines = [
        { name: `${ARM_META[state.arm].label} · 热泵均温`, color: "#0b6e72", dash: "", width: 2.4, data: getArr(state.arm, "mean_t_air_hp") },
        { name: `${ARM_META[state.arm].label} · 热网均温`, color: "#c7821b", dash: "", width: 2.0, data: getArr(state.arm, "mean_t_air_dh") },
        { name: `${ARM_META[state.arm].label} · 其他热源均温`, color: "#b84a27", dash: "", width: 2.0, data: getArr(state.arm, "mean_t_air_other") },
        { name: "基准 · 热泵均温", color: "#0b6e72", dash: "4,4", width: 1.4, data: getArr("baseline", "mean_t_air_hp") },
      ];
    }

    const n = lines[0].data.length;
    const tOut = getArr("baseline", "t_out_C");
    const timestamps = wk.arms.baseline.timeseries_15min.timestamps;

    const W = 680, H = 310, M = { t: 18, r: 18, b: 36, l: 50 };
    const cw = W - M.l - M.r, ch = H - M.t - M.b;
    const flat = lines.flatMap((l) => l.data);
    const yMin = yMinFixed !== null ? yMinFixed : Math.floor(Math.min(...flat, 18.5) - 0.5);
    const yMax = yMinFixed !== null ? niceMax(Math.max(...flat, 1) * 1.12, 2) : Math.ceil(Math.max(...flat, 26.5) + 0.5);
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
      svg.appendChild(svgEl("text", { x: M.l - 7, y: y + 4, "text-anchor": "end", fill: "#6c8082", "font-size": 10.5 }, fmt(val, yMax < 10 ? 1 : 0)));
    }
    if (chKey === "temp") {
      [19, 26].forEach((ref) => {
        if (ref >= yMin && ref <= yMax) {
          svg.appendChild(svgEl("line", { x1: M.l, y1: yScale(ref), x2: W - M.r, y2: yScale(ref), stroke: "#6c8082", "stroke-dasharray": "3,3", "stroke-width": 1.1 }));
        }
      });
    }

    // X ticks
    if (isDiurnal) {
      for (let h = 0; h <= 24; h += 3) {
        const idx = Math.min(n - 1, h * 4);
        const x = xScale(idx);
        svg.appendChild(svgEl("line", { x1: x, y1: M.t + ch, x2: x, y2: M.t + ch + 4, stroke: "#8da09d" }));
        svg.appendChild(svgEl("text", { x, y: H - 14, "text-anchor": "middle", fill: "#486062", "font-size": 10.5 }, `${String(h).padStart(2, "0")}:00`));
      }
    } else {
      for (let d = 0; d < 7; d++) {
        const x = xScale(d * 96);
        svg.appendChild(svgEl("line", { x1: x, y1: M.t, x2: x, y2: M.t + ch, stroke: "#dce4e1", "stroke-dasharray": "2,3" }));
        svg.appendChild(svgEl("text", { x: x + cw / 14, y: H - 14, "text-anchor": "middle", fill: "#486062", "font-size": 10.5 }, timestamps[d * 96].slice(5, 10)));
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
        ? `日均 ${String(Math.floor(idx / 4)).padStart(2, "0")}:${String((idx % 4) * 15).padStart(2, "0")}`
        : timestamps[idx].replace("T", " ").slice(5, 16);
      const rows = lines.map((l) => `<div class="tt-row"><span><i class="tt-dot" style="background:${l.color}"></i>${esc(l.name)}</span><strong>${fmt(l.data[idx], 2)} ${yUnit}</strong></div>`).join("");
      tip.innerHTML = `<div class="tt-title">${esc(tLabel)} · 室外 ${fmt(tOut[idx], 1)}°C</div>${rows}`;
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
    ).join("") + `<span><i class="sw" style="background:rgba(253,240,206,0.9);height:10px"></i>10–15h 光伏窗</span><span><i class="sw" style="background:rgba(250,224,214,0.9);height:10px"></i>17–22h 晚峰窗</span>`;
  }

  function renderEquity() {
    const dim = state.equityDim;
    const wk = state.week;
    const isSummer = wk === "summer";
    const groups = new Map();

    const labelFor = (val) => {
      if (dim === "heatingSystem") return HEAT_LABELS[val] || val;
      if (dim === "dwelling_class") return CLASS_LABELS[val] || val;
      if (dim === "is_new_build") return val ? "2050 新建建筑" : "存量既有建筑";
      if (dim === "pvAdopted") return val ? "已安装屋顶光伏" : "无光伏建筑";
      return String(val);
    };

    for (const row of state.core.equity) {
      const key = String(row[dim]);
      if (!groups.has(key)) {
        groups.set(key, {
          key, label: labelFor(row[dim]), dw: 0, bldg: 0,
          volCold: 0, volHot: 0, volViol: 0, volWet: 0, volDelay: 0,
          dirCold: 0, dirHot: 0, dirViol: 0, dirWet: 0, dirDelay: 0,
          d5Cold: 0, d5Hot: 0,
        });
      }
      const g = groups.get(key);
      const dw = row.weighted_dwellings;
      const v = row.weeks[wk].voluntary_dual;
      const d = row.weeks[wk][state.arm === "baseline" ? "direct_2h_staggered" : state.arm];
      const d5 = row.weeks[wk].direct_5h;
      g.dw += dw;
      g.bldg += row.weighted_buildings;
      g.volCold += v.cold_K_h_per_dw_day * dw;
      g.volHot  += v.hot_K_h_per_dw_day * dw;
      g.volViol += v.share_willingness_violation * dw;
      g.volWet  += v.wet_kwh_shifted;
      g.volDelay += v.chore_delay_h_per_dw * dw;
      g.dirCold += d.cold_K_h_per_dw_day * dw;
      g.dirHot  += d.hot_K_h_per_dw_day * dw;
      g.dirViol += d.share_willingness_violation * dw;
      g.dirWet  += d.wet_kwh_shifted;
      g.dirDelay += d.chore_delay_h_per_dw * dw;
      g.d5Cold  += d5.cold_K_h_per_dw_day * dw;
      g.d5Hot   += d5.hot_K_h_per_dw_day * dw;
    }

    const items = Array.from(groups.values()).map((g) => ({
      ...g,
      volComf: (isSummer ? g.volHot : g.volCold) / g.dw,
      dirComf: (isSummer ? g.dirHot : g.dirCold) / g.dw,
      d5Comf:  (isSummer ? g.d5Hot  : g.d5Cold) / g.dw,
      volViolShare: g.volViol / g.dw,
      dirViolShare: g.dirViol / g.dw,
      dirDelayAvg:  g.dirDelay / g.dw,
    }));

    const cmpArmLabel = ARM_META[state.arm === "baseline" ? "direct_2h_staggered" : state.arm].label;
    const box = $("#chart-equity-bars");
    const W = 560, H = 285, M = { t: 28, r: 18, b: 50, l: 48 };
    const cw = W - M.l - M.r, ch = H - M.t - M.b;
    box.innerHTML = "";
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}` });
    const tip = makeTooltip(box);

    const series = [
      { name: `自愿双窗口 ${isSummer ? "过热" : "冷"}暴露`, color: "#2f7d5b", get: (it) => it.volComf },
      { name: `${cmpArmLabel} ${isSummer ? "过热" : "冷"}暴露`, color: "#c7821b", get: (it) => it.dirComf },
      { name: `5h 停机 ${isSummer ? "过热" : "冷"}暴露`, color: "#b84a27", get: (it) => it.d5Comf },
    ];
    drawGroupedMiniBars(svg, box, tip, W, H, M, cw, ch, items, items.map((i) => i.label), series, (it, s) => `${fmt(s.get(it), 2)} K·h/户·日`);
    box.appendChild(svg);

    $("#table-equity").innerHTML = `
      <table>
        <thead>
          <tr>
            <th>群体维度 (${esc(WEEK_LABELS[wk])})</th>
            <th>代表住户</th>
            <th>自愿暴露<br>(K·h/户·日)</th>
            <th>${esc(cmpArmLabel)}<br>暴露</th>
            <th>5h 停机<br>暴露</th>
            <th>自愿 / 选定臂<br>意愿违背率</th>
            <th>湿家电转移<br>(MWh)</th>
            <th>人均家务推迟<br>(h/户·周)</th>
          </tr>
        </thead>
        <tbody>
          ${items.map((it) => `
            <tr>
              <th>${esc(it.label)}</th>
              <td>${fmtInt(it.dw)}</td>
              <td>${fmt(it.volComf, 2)}</td>
              <td><strong>${fmt(it.dirComf, 2)}</strong></td>
              <td>${fmt(it.d5Comf, 2)}</td>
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
  function setupInspectorPicker() {
    const idx = state.core.inspector_index;
    const sel = $("#ctrl-insp-egid");
    sel.innerHTML = idx.map((it) => {
      const tags = it.selection.map((s) => s.replace("near_district:", "")).slice(0, 2).join(", ");
      return `<option value="${esc(it.egid)}">${esc(it.egid)} · ${esc(it.heatingSystem)} · ${esc(it.dwelling_class)} · ${esc(it.era)} [${esc(tags)}]</option>`;
    }).join("");

    // Dynamically pick 4 iconic storytelling cases from the 54 inspector roster
    const pick = (pred) => idx.find(pred) || idx[0];
    const quick = [
      { label: "❄️ 冬季极寒轻质独栋 (HP+PV)", item: pick((x) => x.selection.includes("top_winter_cold") && x.heatingSystem === "HeatPump") || pick((x) => x.selection.includes("top_winter_cold")) },
      { label: "🥶 全城最冷 1950s 老独栋",      item: pick((x) => x.selection.includes("top_winter_cold")) },
      { label: "🔥 夏季最热新建无冷源公寓",     item: pick((x) => x.selection.includes("top_summer_overheating")) },
      { label: "⚡ 典型 2050 新建热泵+光伏独栋", item: pick((x) => x.heatingSystem === "HeatPump" && x.is_new_build && x.pvAdopted && x.dwelling_class === "SFH") },
      { label: "🏢 大型区域热网公寓 (CAD)",      item: pick((x) => x.heatingSystem === "DistrictHeating" && x.dwelling_class === "MFH_large") },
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
    state.inspEgid = dedup[0]?.item.egid || idx[0]?.egid;
  }

  function jumpToInspector(egid) {
    state.inspEgid = egid;
    switchLayer("inspector");
    loadAndRenderInspector(egid);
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

    if (!state.inspCache.has(egid)) {
      $("#chart-insp-temp").innerHTML = `<div style="padding:36px;text-align:center;color:#6c8082">正在加载建筑 ${esc(egid)} 的 15 分钟物理轨迹…</div>`;
      const resp = await fetch(`data/inspectors/${encodeURIComponent(egid)}.json`);
      if (!resp.ok) throw new Error(`无法加载建筑 ${egid}`);
      state.inspCache.set(egid, await resp.json());
    }
    renderInspectorDetail(state.inspCache.get(egid));
  }

  function renderInspectorDetail(record) {
    const m = record.meta;
    const wkKey = state.week;
    const cmpArm = state.arm === "baseline" ? "direct_2h_staggered" : state.arm;
    const wkData = record.weeks[wkKey];
    const base = wkData.arms.baseline;
    const dr = wkData.arms[cmpArm];
    const stamps = state.core.weeks[wkKey].arms.baseline.timeseries_15min.timestamps;
    const tOutFull = state.core.weeks[wkKey].arms.baseline.timeseries_15min.t_out_C;

    // Slice by day zoom
    const s0 = state.inspDay === "all" ? 0 : Number(state.inspDay) * 96;
    const s1 = state.inspDay === "all" ? 672 : s0 + 96;
    const sl = (arr) => arr.slice(s0, s1);

    const tags = record.selection.map((s) => s.replace("near_district:", "街区:")).join(" · ");
    $("#inspector-meta-strip").innerHTML = `
      <div class="meta-cell"><div class="k">建筑 EGID · 选入标签</div><div class="v">${esc(record.egid)} <span style="font-size:11px;color:#0b6e72">(${esc(tags)})</span></div></div>
      <div class="meta-cell"><div class="k">热源系统</div><div class="v">${heatTag(m.heatingSystem, m.raw_heating_system)}</div></div>
      <div class="meta-cell"><div class="k">住宅类型 · 户数 · 权重 w_h</div><div class="v">${esc(CLASS_LABELS[m.dwelling_class] || m.dwelling_class)} · ${m.dwellings} 户 · ×${fmt(m.w_h, 1)}</div></div>
      <div class="meta-cell"><div class="k">年代 · 热容 · 末端</div><div class="v">${esc(m.era)} · ${esc(m.mass_class)} · ${esc(m.emitter_kind)}</div></div>
      <div class="meta-cell"><div class="k">屋顶光伏 (50% / 70%)</div><div class="v">${m.pvAdopted ? `${fmt(m.installed_kwp_50, 1)} / ${fmt(m.installed_kwp_70, 1)} kWp (${esc(m.pv_orientation)})` : "未安装 (0 kWp)"}</div></div>
      <div class="meta-cell"><div class="k">对比周与 DR 臂</div><div class="v">${esc(WEEK_LABELS[wkKey].split(" ")[0])} · ${esc(ARM_META[cmpArm].label)}</div></div>
    `;

    const tAirDR = sl(dr.t_air_C), tMassDR = sl(dr.t_mass_C), tAirB = sl(base.t_air_C);
    const occ = sl(dr.occupied), blinds = sl(dr.blinds_on);
    const tOut = sl(tOutFull), ts = sl(stamps);
    const n = tAirDR.length;

    const isHP = m.heatingSystem === "HeatPump";
    const isDH = m.heatingSystem === "DistrictHeating";
    const hvacDR = isHP ? sl(dr.hp_elec_kw).map((v, i) => v + sl(dr.cool_elec_kw)[i])
                 : isDH ? sl(dr.dh_th_kw) : sl(dr.other_th_kw);
    const hvacB  = isHP ? sl(base.hp_elec_kw).map((v, i) => v + sl(base.cool_elec_kw)[i])
                 : isDH ? sl(base.dh_th_kw) : sl(base.other_th_kw);
    const wetDR = sl(dr.wet_kw), wetB = sl(base.wet_kw);
    const nonHvacDR = sl(dr.non_hvac_kw);
    const pvSeries = sl(state.pv === "pv_50" ? dr.pv_50_kw : dr.pv_70_kw);
    const hvacUnit = isHP ? "kWₑ" : "kWₜₕ";
    const hvacLabel = isHP ? "热泵电功率 (供暖+制冷)" : isDH ? "区域热网热功率" : "其他燃料热功率";

    $("#insp-power-title").textContent = `B. 单栋功率分解（${hvacLabel} [${hvacUnit}] · 湿家电转移 [kWₑ] · 基础用电 [kWₑ] · 屋顶光伏 [kW]）`;
    $("#insp-power-legend").innerHTML = `
      <span><i class="sw" style="background:#b84a27"></i>DR ${esc(hvacLabel)} (${hvacUnit})</span>
      <span><i class="sw" style="border-top:2px dashed #0b6e72;height:0"></i>基准暖通 (${hvacUnit})</span>
      <span><i class="sw" style="background:#2f7d5b"></i>DR 湿家电 (kWₑ)</span>
      <span><i class="sw" style="background:#8aa1a4"></i>非暖通总电 (kWₑ)</span>
      <span><i class="sw" style="background:#c7821b"></i>屋顶光伏 ${state.pv === "pv_50" ? "PV50" : "PV70"} (kW)</span>
    `;

    // Render BOTH synchronized SVG charts with shared crosshair!
    const W = 1120, H1 = 272, H2 = 235;
    const M1 = { t: 40, r: 22, b: 30, l: 54 };
    const M2 = { t: 18, r: 22, b: 30, l: 54 };
    const cw = W - M1.l - M1.r, ch1 = H1 - M1.t - M1.b, ch2 = H2 - M2.t - M2.b;
    const xScale = (i) => M1.l + (i / Math.max(n - 1, 1)) * cw;

    // Chart A: Temperature + Occ/Blinds strips
    const box1 = $("#chart-insp-temp");
    box1.innerHTML = "";
    const svg1 = svgEl("svg", { viewBox: `0 0 ${W} ${H1}` });
    const tip1 = makeTooltip(box1);

    const tMin = Math.floor(Math.min(...tAirDR, ...tMassDR, ...tAirB, 18.5) - 0.5);
    const tMax = Math.ceil(Math.max(...tAirDR, ...tMassDR, ...tAirB, 26.5) + 0.5);
    const y1 = (v) => M1.t + ch1 - ((v - tMin) / Math.max(tMax - tMin, 1)) * ch1;

    drawWindowBands(svg1, s0, n, xScale, M1.t, ch1);
    for (let k = 0; k <= 4; k++) {
      const val = tMin + ((tMax - tMin) * k) / 4;
      const y = y1(val);
      svg1.appendChild(svgEl("line", { x1: M1.l, y1: y, x2: W - M1.r, y2: y, stroke: k === 0 ? "#8da09d" : "#e5ece9" }));
      svg1.appendChild(svgEl("text", { x: M1.l - 7, y: y + 4, "text-anchor": "end", fill: "#6c8082", "font-size": 10.5 }, `${fmt(val, 1)}°`));
    }
    [19, 26].forEach((ref) => {
      if (ref >= tMin && ref <= tMax) {
        svg1.appendChild(svgEl("line", { x1: M1.l, y1: y1(ref), x2: W - M1.r, y2: y1(ref), stroke: ref === 19 ? "#0b6e72" : "#b84a27", "stroke-dasharray": "4,3", "stroke-width": 1.1, opacity: 0.75 }));
        svg1.appendChild(svgEl("text", { x: W - M1.r - 4, y: y1(ref) - 3, "text-anchor": "end", fill: ref === 19 ? "#0b6e72" : "#b84a27", "font-size": 9.8, "font-weight": 650 }, `${ref}°C`));
      }
    });

    // Top indicator strips (occupied & blinds) with clear vertical separation from Y-axis
    svg1.appendChild(svgEl("rect", { x: M1.l, y: 5, width: cw, height: 8, rx: 2, fill: "#edf3f2" }));
    svg1.appendChild(svgEl("rect", { x: M1.l, y: 18, width: cw, height: 8, rx: 2, fill: "#f7f3eb" }));
    const stepPx = cw / Math.max(n - 1, 1);
    for (let i = 0; i < n; i++) {
      if (occ[i] > 0) svg1.appendChild(svgEl("rect", { x: xScale(i), y: 5, width: Math.max(1.2, stepPx), height: 8, fill: "#3b7c7e", opacity: 0.88 }));
      if (blinds[i] > 0) svg1.appendChild(svgEl("rect", { x: xScale(i), y: 18, width: Math.max(1.2, stepPx), height: 8, fill: "#c7821b", opacity: 0.92 }));
    }
    svg1.appendChild(svgEl("text", { x: M1.l - 7, y: 12, "text-anchor": "end", fill: "#3b7c7e", "font-size": 10, "font-weight": 600 }, "在室"));
    svg1.appendChild(svgEl("text", { x: M1.l - 7, y: 25, "text-anchor": "end", fill: "#b07014", "font-size": 10, "font-weight": 600 }, "遮阳"));

    svg1.appendChild(svgEl("polyline", { points: tAirB.map((v, i) => `${xScale(i).toFixed(1)},${y1(v).toFixed(1)}`).join(" "), fill: "none", stroke: "#0b6e72", "stroke-width": 1.7, "stroke-dasharray": "5,3" }));
    svg1.appendChild(svgEl("polyline", { points: tMassDR.map((v, i) => `${xScale(i).toFixed(1)},${y1(v).toFixed(1)}`).join(" "), fill: "none", stroke: "#c7821b", "stroke-width": 1.7, "stroke-dasharray": "4,3" }));
    svg1.appendChild(svgEl("polyline", { points: tAirDR.map((v, i) => `${xScale(i).toFixed(1)},${y1(v).toFixed(1)}`).join(" "), fill: "none", stroke: "#b84a27", "stroke-width": 2.3 }));
    drawInspXAxis(svg1, ts, n, xScale, M1.t, ch1, H1);

    // Chart B: Power
    const box2 = $("#chart-insp-power");
    box2.innerHTML = "";
    const svg2 = svgEl("svg", { viewBox: `0 0 ${W} ${H2}` });
    const tip2 = makeTooltip(box2);

    const pMax = niceMax(Math.max(...hvacDR, ...hvacB, ...nonHvacDR, ...pvSeries, 1) * 1.12, 2);
    const y2 = (v) => M2.t + ch2 - (Math.max(0, v) / pMax) * ch2;
    drawWindowBands(svg2, s0, n, xScale, M2.t, ch2);
    for (let k = 0; k <= 4; k++) {
      const val = (pMax * k) / 4;
      const y = y2(val);
      svg2.appendChild(svgEl("line", { x1: M2.l, y1: y, x2: W - M2.r, y2: y, stroke: k === 0 ? "#8da09d" : "#e5ece9" }));
      svg2.appendChild(svgEl("text", { x: M2.l - 7, y: y + 4, "text-anchor": "end", fill: "#6c8082", "font-size": 10.5 }, fmt(val, pMax < 10 ? 1 : 0)));
    }
    const pvPts = pvSeries.map((v, i) => `${xScale(i).toFixed(1)},${y2(v).toFixed(1)}`).join(" ");
    svg2.appendChild(svgEl("polygon", { points: `${xScale(0)},${y2(0)} ${pvPts} ${xScale(n - 1)},${y2(0)}`, fill: "rgba(199,130,27,0.16)" }));
    svg2.appendChild(svgEl("polyline", { points: pvPts, fill: "none", stroke: "#c7821b", "stroke-width": 1.8 }));
    svg2.appendChild(svgEl("polyline", { points: nonHvacDR.map((v, i) => `${xScale(i).toFixed(1)},${y2(v).toFixed(1)}`).join(" "), fill: "none", stroke: "#8aa1a4", "stroke-width": 1.4 }));
    svg2.appendChild(svgEl("polyline", { points: wetDR.map((v, i) => `${xScale(i).toFixed(1)},${y2(v).toFixed(1)}`).join(" "), fill: "none", stroke: "#2f7d5b", "stroke-width": 1.8 }));
    svg2.appendChild(svgEl("polyline", { points: hvacB.map((v, i) => `${xScale(i).toFixed(1)},${y2(v).toFixed(1)}`).join(" "), fill: "none", stroke: "#0b6e72", "stroke-width": 1.6, "stroke-dasharray": "5,3" }));
    svg2.appendChild(svgEl("polyline", { points: hvacDR.map((v, i) => `${xScale(i).toFixed(1)},${y2(v).toFixed(1)}`).join(" "), fill: "none", stroke: "#b84a27", "stroke-width": 2.2 }));
    drawInspXAxis(svg2, ts, n, xScale, M2.t, ch2, H2);

    // Synchronized crosshair on BOTH charts
    const v1 = svgEl("line", { x1: M1.l, y1: M1.t, x2: M1.l, y2: M1.t + ch1, stroke: "#142628", "stroke-width": 1, "stroke-dasharray": "3,2", opacity: 0 });
    const v2 = svgEl("line", { x1: M2.l, y1: M2.t, x2: M2.l, y2: M2.t + ch2, stroke: "#142628", "stroke-width": 1, "stroke-dasharray": "3,2", opacity: 0 });
    svg1.appendChild(v1);
    svg2.appendChild(v2);

    const bindSync = (svg, box, tip) => {
      const mTop = box === box1 ? M1.t : M2.t;
      const ov = svgEl("rect", { x: M1.l, y: mTop, width: cw, height: box === box1 ? ch1 : ch2, fill: "transparent", style: "cursor:crosshair" });
      ov.addEventListener("mousemove", (ev) => {
        const rect = svg.getBoundingClientRect();
        const relX = ((ev.clientX - rect.left) / rect.width) * W - M1.l;
        const idx = Math.max(0, Math.min(n - 1, Math.round((relX / cw) * (n - 1))));
        const x = xScale(idx);
        [v1, v2].forEach((v) => { v.setAttribute("x1", x); v.setAttribute("x2", x); v.setAttribute("opacity", 0.85); });
        tip.innerHTML = `
          <div class="tt-title">${esc(ts[idx].replace("T", " ").slice(0, 16))} · 室外 ${fmt(tOut[idx], 1)}°C</div>
          <div class="tt-row"><span>DR T_air / T_mass</span><strong>${fmt(tAirDR[idx], 2)}°C / ${fmt(tMassDR[idx], 2)}°C</strong></div>
          <div class="tt-row"><span>基准 T_air (温差)</span><strong>${fmt(tAirB[idx], 2)}°C (${fmtSign(tAirDR[idx] - tAirB[idx], 2)} K)</strong></div>
          <div class="tt-row"><span>在室户数 / 外遮阳</span><strong>${occ[idx]} 户 / ${blinds[idx] ? "闭合 (×0.30)" : "打开"}</strong></div>
          <div class="tt-row"><span>暖通 DR / 基准</span><strong>${fmt(hvacDR[idx], 2)} / ${fmt(hvacB[idx], 2)} ${hvacUnit}</strong></div>
          <div class="tt-row"><span>湿家电 DR / 基准</span><strong>${fmt(wetDR[idx], 2)} / ${fmt(wetB[idx], 2)} kWₑ</strong></div>
          <div class="tt-row"><span>基础电 / 屋顶光伏</span><strong>${fmt(nonHvacDR[idx], 2)} kWₑ / ${fmt(pvSeries[idx], 2)} kW</strong></div>
        `;
        positionTooltip(box, tip, ev.clientX, ev.clientY);
      });
      ov.addEventListener("mouseleave", () => {
        v1.setAttribute("opacity", 0);
        v2.setAttribute("opacity", 0);
        tip1.hidden = true;
        tip2.hidden = true;
      });
      svg.appendChild(ov);
    };
    bindSync(svg1, box1, tip1);
    bindSync(svg2, box2, tip2);
    box1.appendChild(svg1);
    box2.appendChild(svg2);

    // Single-week event scorecard computed directly from full 672-step week
    const minDR = Math.min(...dr.t_air_C), maxDR = Math.max(...dr.t_air_C);
    const minB = Math.min(...base.t_air_C), maxB = Math.max(...base.t_air_C);
    const maxDrop = Math.max(0, ...dr.t_air_C.map((v, i) => base.t_air_C[i] - v));
    const blindsHours = dr.blinds_on.reduce((a, b) => a + b, 0) * 0.25;
    const hvacWeekDR = (isHP ? dr.hp_elec_kw.map((v, i) => v + dr.cool_elec_kw[i]) : isDH ? dr.dh_th_kw : dr.other_th_kw).reduce((a, b) => a + b, 0) * 0.25;
    const hvacWeekB  = (isHP ? base.hp_elec_kw.map((v, i) => v + base.cool_elec_kw[i]) : isDH ? base.dh_th_kw : base.other_th_kw).reduce((a, b) => a + b, 0) * 0.25;
    const pvWeek = (state.pv === "pv_50" ? dr.pv_50_kw : dr.pv_70_kw).reduce((a, b) => a + b, 0) * 0.25;
    $("#inspector-scorecard").innerHTML = `
      <span>整周最低 / 最高 T<sub>air</sub>：<strong>${fmt(minDR, 2)}°C / ${fmt(maxDR, 2)}°C</strong>（基准 ${fmt(minB, 2)} / ${fmt(maxB, 2)}°C）</span>
      <span>最大同刻温降：<strong>${fmt(maxDrop, 2)} K</strong></span>
      <span>整周暖通能耗：<strong>${fmt(hvacWeekDR, 1)} ${isHP ? "kWhₑ" : "kWhₜₕ"}</strong>（基准 ${fmt(hvacWeekB, 1)}）</span>
      <span>整周光伏发电：<strong>${fmt(pvWeek, 1)} kWh</strong></span>
      <span>外遮阳闭合时长：<strong>${fmt(blindsHours, 1)} h</strong></span>
    `;
  }

  function drawWindowBands(svg, s0, n, xScale, top, h) {
    for (let i = 0; i < n; i++) {
      const slot = (s0 + i) % 96;
      if (slot === 52) {
        const end = Math.min(n - 1, i + 8);
        svg.appendChild(svgEl("rect", { x: xScale(i), y: top, width: Math.max(1, xScale(end) - xScale(i)), height: h, fill: "rgba(253, 240, 206, 0.56)" }));
      } else if (slot === 68) {
        const end = Math.min(n - 1, i + 20);
        svg.appendChild(svgEl("rect", { x: xScale(i), y: top, width: Math.max(1, xScale(end) - xScale(i)), height: h, fill: "rgba(250, 224, 214, 0.50)" }));
      }
    }
  }

  function drawInspXAxis(svg, ts, n, xScale, top, ch, H) {
    if (n <= 96) {
      for (let h = 0; h <= 24; h += 3) {
        const idx = Math.min(n - 1, h * 4);
        const x = xScale(idx);
        svg.appendChild(svgEl("line", { x1: x, y1: top + ch, x2: x, y2: top + ch + 4, stroke: "#8da09d" }));
        svg.appendChild(svgEl("text", { x, y: H - 10, "text-anchor": "middle", fill: "#486062", "font-size": 10.5 }, `${String(h).padStart(2, "0")}:00`));
      }
    } else {
      const dayWidth = xScale(96) - xScale(0);
      for (let d = 0; d < 7; d++) {
        const x = xScale(d * 96);
        svg.appendChild(svgEl("line", { x1: x, y1: top, x2: x, y2: top + ch, stroke: "#dde5e2", "stroke-dasharray": "2,3" }));
        svg.appendChild(svgEl("text", { x: x + dayWidth / 2, y: H - 10, "text-anchor": "middle", fill: "#486062", "font-size": 10.5 }, ts[d * 96].slice(5, 10)));
      }
    }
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
      if (sortBy === "summer_hot") return b.summer.baseline.occupied_hot_K_h_per_dw - a.summer.baseline.occupied_hot_K_h_per_dw;
      if (sortBy === "pv_annual") return b.pv_50_annual_mwh - a.pv_50_annual_mwh;
      if (sortBy === "dwellings") return b.dwellings - a.dwellings;
      return a.egid.localeCompare(b.egid);
    });

    $("#buildings-table-count").textContent = `当前筛选匹配 ${rows.length} / ${state.core.buildings_table.length} 栋抽样建筑（含 ${rows.filter((r) => state.inspectorSet.has(r.egid)).length} 栋支持 15 分钟深度检验）`;
    const body = rows.map((r) => {
      const hasDeep = state.inspectorSet.has(r.egid);
      const sel = r.egid === state.inspEgid ? "selected-row" : "";
      return `
        <tr class="${hasDeep ? "clickable" : ""} ${sel}" data-egid="${esc(r.egid)}">
          <th>${esc(r.egid)} ${hasDeep ? `<span class="tag tag-insp">深度检验</span>` : ""}</th>
          <td>${heatTag(r.heatingSystem, r.raw_heating_system)}</td>
          <td>${esc(CLASS_LABELS[r.dwelling_class] || r.dwelling_class)}</td>
          <td>${r.dwellings}</td>
          <td>${esc(r.era)} · ${esc(r.mass_class)}</td>
          <td>${r.pvAdopted ? `${fmt(r.installed_kwp_50, 1)} kWp` : "—"}</td>
          <td>${fmt(r.pv_50_annual_mwh, 1)}</td>
          <td>${fmt(r.winter.direct_5h.min_t_air_C, 1)}°C</td>
          <td><strong>${fmt(r.winter.direct_5h.occupied_cold_K_h_per_dw / 7, 2)}</strong></td>
          <td>${fmt(r.summer.baseline.max_t_air_C, 1)}°C</td>
          <td><strong>${fmt(r.summer.baseline.occupied_hot_K_h_per_dw / 7, 2)}</strong></td>
          <td>×${fmt(r.w_h, 1)}</td>
        </tr>
      `;
    }).join("");

    $("#table-buildings-480").innerHTML = `
      <table>
        <thead>
          <tr>
            <th>建筑 EGID</th>
            <th>热源系统</th>
            <th>规模类别</th>
            <th>户数</th>
            <th>年代 · 热容</th>
            <th>PV50 装机</th>
            <th>年发电<br>(MWh)</th>
            <th>冬 5h 最低温</th>
            <th>冬 5h 冷暴露<br>(K·h/户·日)</th>
            <th>夏基准最高温</th>
            <th>夏基准过热<br>(K·h/户·日)</th>
            <th>扩样权重<br>w_h</th>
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

  init();
})();
