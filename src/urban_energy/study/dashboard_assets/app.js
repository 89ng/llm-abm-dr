(() => {
  "use strict";

  let language = "zh";
  const t = (zh, en, ...values) => {
    const message = language === "en" ? en : zh;
    return values.length ? message.replace(/\{(\d+)\}/g, (_, index) => values[index]) : message;
  };

  const ARMS = ["baseline", "voluntary_dual", "direct_2h_sync", "direct_2h_staggered", "direct_5h"];
  const OVERVIEW_ARMS = ["baseline", "voluntary_dual", "direct_2h_staggered"];
  const ARM_META = {
    baseline:            { get label() { return t("无干预基准", "No-DR Baseline"); },    color: "#5a6f72", dash: "5,4" },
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
  const DETAIL_LAYERS = new Set(["summary", "spatial", "temporal", "inspector"]);
  const BASE_SCENARIO = "1pct_base";
  const WFH_SCENARIO = "2pct_wfh";
  const STAGGERED = "direct_2h_staggered";
  const HOT28 = "occupied_hot_28_dwelling_K_h_per_dwelling_day";

  const state = {
    core: null,
    scenario: BASE_SCENARIO,
    scenario2: null,
    scenario2Request: null,
    scenarioError: false,
    comparison: { energy: "electric", week: "winter", spatial: "winter_peak_shed_kw" },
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
    locationRollup: "three",
    expandedLocationTiers: new Set(),
    inspEgid: null,
    inspDay: "all",
    inspCache: new Map(),
    inspRequests: new Map(),
    inspectorSet: new Set(),
    buildingsByEgid: new Map(),
    spatialCellsGeom: [],
    hoveredGrid: null,
    visitedLayers: new Set(),
    inspectorRecord: null,
    validation: { meter: "electricity", heating: "eui", ekz: "winter_djf", sion: "fig9_1h_cut_2h_rest" },
    method: {
      housing: "MFH", setpoint: 20, season: "winter", wetHousing: "MFH",
      thermalLayer: "h_mean", tauGroup: "region_42k",
      wetBasis: "stacked", wetMode: "direct", hvacMode: "direct_2h_staggered",
    },
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  const isPublic = () => document.documentElement.classList.contains("public") || state.core?.release === "public";

  function setupLanguage() {
    if (isPublic()) {
      state.lang = language = document.documentElement.lang = "en";
      return;
    }
    // @internal-begin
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
      state.lang = language = lang === "en" ? "en" : "zh";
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
          const current = new URL(window.location.href);
          current.searchParams.set("lang", language);
          if (current.protocol !== "file:") window.history.replaceState(null, "", current);
        }
        if (state.core) {
          if (isPortal()) { hideMetricHelp(); renderPortalControls(); }
          renderStudySetup();
          if (activeScenarioData() && state.visitedLayers.has("inspector")) setupInspectorPicker();
          renderScenarioStatus();
          $$(".chart-tooltip, .map-tooltip").forEach((tip) => {
            tip.hidden = true;
            tip.replaceChildren();
          });
          for (const layer of state.visitedLayers) renderLayer(layer);
        } else if (state.loadError) {
          renderLoadError();
        }
      });
    }
    // @internal-end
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
  const fmtExact = (value) => Number.isFinite(value)
    ? value.toLocaleString("en-US", { maximumFractionDigits: 10 }) : "—";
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
  const isPortal = () => state.core?.schema_version === 2;
  const needsDetail = (layer) => DETAIL_LAYERS.has(layer) && !(isPortal() && layer === "spatial");
  const localized = (record, key) => record[`${key}_${language}`];
  const scenarioLabel = (id) => localized(state.core.scenarios[id], "label");
  const cellKey = (g) => `${g.grid_x}:${g.grid_y}`;
  const portal = {
    details: new Map(), pending: new Map(), errors: new Set(), grids: new Map(),
    comparison: { energy: "electric", week: "winter", spatial: "winter_peak_shed_kw" },
    matrixLayout: isPublic() ? "quad-2x3" : "quad-3x2",
    contexts: ["1pct_routine", "2pct_wfh"], techMetric: "hp_share",
    pinned: null, hovered: null, spatial: null,
  };

  function getSpatialGrids(scenarioId) {
    if (portal.grids.has(scenarioId)) return portal.grids.get(scenarioId);
    if (!portal.spatial) return [];
    const { growth, technology } = state.core.scenarios[scenarioId];
    const { geo, growth: frames, stock, outcomes } = portal.spatial;
    const frame = frames[growth], counts = stock[`${growth}_${technology}`];
    const fields = Object.entries(outcomes[scenarioId]);
    const grids = [];
    frame.n_buildings.forEach((n, i) => {
      if (!n) return;
      const grid = {
        grid_x: geo.grid_x[i], grid_y: geo.grid_y[i], lat: geo.lat[i], lon: geo.lon[i],
        n_buildings: n, n_dwellings: frame.n_dwellings[i], new_share: frame.new_n[i] / n,
        sampled_egids: frame.sampled_egids[i] || [], n_fallback_imputed: counts.fallback_n[i],
      };
      for (const key of ["hp", "pv", "dh", "renovated", "lr", "hr"]) {
        grid[`${key}_share`] = counts[`${key}_n`][i] / n;
      }
      for (const [key, values] of fields) grid[key] = values[i];
      grids.push(grid);
    });
    portal.grids.set(scenarioId, grids);
    return grids;
  }

  function missingResource(layer) {
    if (needsDetail(layer) && !activeScenarioData()) return state.scenario;
    if (layer.startsWith("method-") && !state.core.method_reference) return "methods";
    if (layer === "validation" && !("validation_summary" in state.core)) return "validation";
    if (layer === "spatial" && !portal.spatial) return "spatial";
    return null;
  }

  function loadResource(key) {
    if (isPublic() && key !== "spatial") return;
    if (portal.pending.has(key)) return portal.pending.get(key);
    const url = state.core.scenarios[key]?.detail_url || state.core[`${key}_url`];
    portal.errors.delete(key);
    const request = fetch(url).then((response) => {
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return response.json();
    }).then((data) => {
      if (key === "spatial") {
        portal.spatial = data;
        portal.extent = data.geo.grid_x.map((grid_x, i) => ({ grid_x, grid_y: data.geo.grid_y[i] }));
      } else if (key === "methods") Object.assign(state.core, data);
      else if (key === "validation") state.core.validation_summary = data;
      else portal.details.set(key, data);
    }).catch(() => portal.errors.add(key)).finally(() => portal.pending.delete(key)).then(() => {
      // Cache late responses, but only refresh the view that still owns this request.
      if (key === "spatial") {
        if (state.layer === "project-overview") {
          renderComparisonMaps(comparisonScope(true));
          renderTechMaps();
        } else if (state.layer === "overview") renderComparisonMaps();
        else if (state.layer === "spatial") renderActiveLayer();
      } else if (key === state.scenario && needsDetail(state.layer)) {
        indexScenarioBuildings();
        renderActiveLayer();
      } else if ((key === "methods" && state.layer.startsWith("method-")) ||
                 (key === "validation" && state.layer === "validation")) renderActiveLayer();
    });
    portal.pending.set(key, request);
    return request;
  }

  function resourceMessage(node, key) {
    const failed = portal.errors.has(key);
    const name = state.core.scenarios[key] ? scenarioLabel(key) : {
      methods: t("研究方法", "methods"), validation: t("验证数据", "validation data"), spatial: t("空间数据", "map data"),
    }[key];
    node.textContent = failed ? t("无法加载{0}。", "Could not load {0}.", name) : t("正在加载{0}…", "Loading {0}…", name);
    if (failed) {
      const retry = document.createElement("button");
      retry.className = "seg-btn";
      retry.textContent = t("重试", "Retry");
      retry.addEventListener("click", () => { loadResource(key); resourceMessage(node, key); });
      node.appendChild(retry);
    }
  }

  function fillSelect(id, options, value, disabled) {
    const select = $(`#${id}`);
    select.innerHTML = options.map(([key, label]) =>
      `<option value="${esc(key)}"${key === disabled ? " disabled" : ""}>${esc(label)}</option>`).join("");
    select.value = value;
    if (isPublic()) updateSelectionLabel(select, options.find(([key]) => key === value)?.[1]);
  }

  // Native selects truncate long labels on phones. The public template provides a wrapping caption.
  function updateSelectionLabel(select, text) {
    const caption = select.nextElementSibling;
    if (caption?.classList.contains("scenario-caption")) caption.textContent = text;
    select.title = text;
  }

  const scenarioOptions = () => state.core.scenario_order.map((id) =>
    [id, isPublic() ? localized(state.core.scenarios[id], "short") : scenarioLabel(id)]);
  const pairControls = () => [
    ["pair", "po-pair-a", "po-pair-b", "po-pair-swap", () => renderOverview(comparisonScope(true))],
    ["contexts", "tech-ctx-left", "tech-ctx-right", "tech-ctx-swap", () => renderTechnology()],
    ["waterPair", "water-pair-a", "water-pair-b", "water-pair-swap", renderWater],
    ["mapPair", "ctrl-spatial-a", "ctrl-spatial-b", "ctrl-spatial-swap", () => renderSpatial()],
  ].filter(([, left, right, swap]) => $(`#${left}`) && $(`#${right}`) && $(`#${swap}`));

  function renderPortalControls() {
    const options = scenarioOptions();
    if (!isPublic()) fillSelect("ctrl-scenario", options, state.scenario);
    for (const [key, left, right] of pairControls()) {
      const [a, b] = portal[key];
      const choices = key === "contexts" ? contextOptions() : options;
      fillSelect(left, choices, a, b);
      fillSelect(right, choices, b, a);
    }
  }

  function selectScenario(value) {
    const id = isPortal() ? ({ [BASE_SCENARIO]: state.core.legacy_pair[0], [WFH_SCENARIO]: state.core.legacy_pair[1] }[value] || value) : value;
    if (isPortal() && !state.core.scenarios[id]) return;
    if (state.scenario !== id) {
      state.scenario = id;
      state.pinnedGrid = state.hoveredGrid = state.inspEgid = state.inspectorRecord = null;
      indexScenarioBuildings();
    }
    if (!isPublic()) $("#ctrl-scenario").value = id;
  }

  function setupPortal() {
    document.documentElement.classList.add("portal");
    portal.pair = [...state.core.legacy_pair];
    portal.mapPair = [...portal.pair];
    portal.waterPair = [...portal.pair];
    selectScenario(state.core.default_id);
    renderPortalControls();
    for (const [key, left, right, swap, render] of pairControls()) {
      const update = () => { renderPortalControls(); render(); };
      [left, right].forEach((id, i) => $(`#${id}`).addEventListener("change", (event) => {
        const next = event.target.value;
        if (next !== portal[key][1 - i]) portal[key][i] = next;
        update();
      }));
      $(`#${swap}`).addEventListener("click", () => { portal[key].reverse(); update(); });
    }
    const parseRoute = () => {
      if (isPublic()) return switchLayer("project-overview");
      const url = new URL(window.location.href);
      selectScenario(url.searchParams.get("scenario") || state.scenario);
      const layer = url.hash.slice(1).replace(/^layer-/, "");
      switchLayer($$(".tab-btn").some((tab) => tab.dataset.layer === layer) ? layer : "project-overview");
    };
    window.addEventListener("hashchange", parseRoute);
    setupMetricHelp();
    const header = $(".topbar");
    const offset = () => document.documentElement.style.setProperty("--topbar-h", `${header.offsetHeight}px`);
    if (window.ResizeObserver) new window.ResizeObserver(offset).observe(header);
    else window.addEventListener("resize", offset);
    window.matchMedia?.("(max-width: 679px)").addEventListener("change", () => {
      if (portal.matrixLayout.startsWith("occ-")) renderMatrix();
    });
    window.matchMedia?.("(max-width: 959px)").addEventListener("change", renderScenarioTree);
    offset();
    loadResource("spatial");
    parseRoute();
  }

  function updateRoute() {
    if (!isPortal()) return;
    const url = new URL(window.location.href);
    url.hash = state.layer;
    if (!isPublic() && url.protocol !== "file:") url.searchParams.set("scenario", state.scenario);
    window.history.replaceState(null, "", url);
  }

  async function init() {
    // Copy the four bilingual cards before setupLanguage captures their original Chinese text.
    const legacy = $("#layer-overview");
    if (legacy) $("#po-cards").innerHTML = legacy.innerHTML.replaceAll('id="comparison-', 'id="po-comparison-');
    setupLanguage();
    try {
      const resp = await fetch("data/core.json");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      state.core = await resp.json();
      if (isPublic() && !document.documentElement.classList.contains("public")) {
        document.documentElement.classList.add("public");
        setupLanguage();
        portal.matrixLayout = "quad-2x3";
      }
      $("#loading-banner").hidden = true;

      setupControls();
      if (isPortal()) setupPortal();
      else {
        $('[data-layer="project-overview"]').hidden = true;
        indexScenarioBuildings();
        $("#ctrl-scenario").value = state.scenario;
        $("#ctrl-scenario").disabled = !state.core.overview_compare;
        switchLayer("overview");
      }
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
    if (isPublic()) return; // The release drawer is static.
    // @internal-begin
    if (isPortal() && !needsDetail(state.layer)) {
      const frames = ["1pct", "2pct"].map((growth) => {
        const entry = Object.values(state.core.scenarios).find((s) => s.growth === growth);
        const { population_buildings, population_dwellings, sample_buildings } = entry.summary.meta;
        return [climateLabel(growth === "2pct"), t("{0} 栋建筑 · {1} 户 · 抽样 {2} 栋", "{0} buildings · {1} dwellings · Sample n = {2}",
          fmtInt(population_buildings), fmtInt(population_dwellings), fmtInt(sample_buildings))];
      });
      frames.push([t("气象与统计口径", "Weather and weighting"),
        t("CH2025 采用 Pully 在全球升温 2.5°C 时的气候变化量调整洛桑 TMYx。技术普及率按 HERUS 全部建筑计算，用能和需求响应按抽样权重估算。",
          "CH2025 applies Pully climate changes at 2.5°C global warming to Lausanne TMYx. Adoption uses the full HERUS stock. Energy and demand response use sampling weights.")],
        [t("方法参考情景", "Reference for methods"), scenarioLabel(state.core.default_id)]);
      $("#study-setup").innerHTML = frames.map(([title, text]) =>
        `<div><dt>${esc(title)}</dt><dd>${esc(text)}</dd></div>`).join("");
      return;
    }
    const data = needsDetail(state.layer) ? activeScenarioData() : state.core;
    if (!data) {
      $("#study-setup").replaceChildren();
      return;
    }
    const m = data.meta;
    const growth = m.scenario?.match(/\b\d+pct\b/)?.[0];
    const inventory = growth ? `HERUS synthetic_buildings_final_growth${growth}.csv` : "HERUS";
    const parity = m.propagator_parity || {};
    const error = (v) => Number.isFinite(v) ? v.toExponential(2) + " K" : "—";
    const items = [
      [t("建筑存量与分层抽样", "Building stock and stratified sample"), t("{0} · {1} 栋 · {2} 户 · {3} 栋分层抽样", "{0} · {1} buildings · {2} dwellings · {3} sampled buildings", inventory, fmtInt(m.population_buildings), fmtInt(m.population_dwellings), fmtInt(m.sample_buildings))],
      [t("热工与设备", "Thermal model and equipment"), t("ISO 13790 2R2C · WCC α={0} · 随室外与供水温度变化的 Carnot COP", "ISO 13790 2R2C · WCC α={0} · Carnot COP varies with outdoor and supply temperatures", fmt(m.alpha, 2))],
      [t("PV50 装机口径", "PV50 capacity"), t("适宜屋顶面积 × 50% × 0.20 kWp/m²，折合 0.10 kWp/m²，与 HERUS REAL 口径一致。洛桑 HERUS 输入中 9,509 条有屋顶面积与装机记录的样本，反算平均覆盖率为 48.5%。", "Suitable roof area × 50% × 0.20 kWp/m² gives 0.10 kWp/m², following HERUS REAL. In the 9,509 Lausanne HERUS records with roof area and installed capacity, the implied mean coverage is 48.5%.")],
      [t("2R2C 数值校验误差", "2R2C numerical check"), t("空气节点 {0} · 蓄热体 {1}", "Air node {0} · Thermal mass node {1}", error(parity.t_air_K), error(parity.t_mass_K))],
      [t("在室舒适阈值", "Occupied comfort thresholds"), t("冬季在室冷暴露按 <19°C 计算，夏季在室过热按 >28°C 计算。", "Occupied exposure is counted below 19°C in winter and above 28°C in summer.")],
    ];
    $("#study-setup").innerHTML = items.map(([title, text]) =>
      `<div><dt>${esc(title)}</dt><dd>${esc(text)}</dd></div>`
    ).join("");
    // @internal-end
  }

  function activeScenarioData() {
    if (isPortal()) return portal.details.get(state.scenario);
    return state.scenario === WFH_SCENARIO ? state.scenario2 : state.core;
  }

  function indexScenarioBuildings() {
    const data = activeScenarioData();
    state.buildingsByEgid = new Map((data?.buildings_table || []).map((row) => [row.egid, row]));
    state.inspectorSet = new Set((data?.inspector_index || []).map((item) => item.egid));
  }

  function renderScenarioStatus() {
    const banner = $("#scenario-status");
    if (isPortal()) {
      const key = missingResource(state.layer);
      banner.hidden = !key;
      banner.replaceChildren();
      banner.classList.toggle("loading-error", portal.errors.has(key));
      if (key) resourceMessage(banner, key);
      return;
    }
    const pending = DETAIL_LAYERS.has(state.layer) && !activeScenarioData();
    banner.hidden = !pending;
    banner.classList.toggle("loading-error", pending && state.scenarioError);
    banner.replaceChildren();
    if (!pending) return;
    const scenario = comparisonScenarios().find(({ id }) => id === "b");
    banner.textContent = state.scenarioError
      ? t("无法加载{0}。", "Could not load {0}.", scenario.title)
      : t("正在加载{0}…", "Loading {0}…", scenario.title);
    if (state.scenarioError) {
      const retry = document.createElement("button");
      retry.className = "seg-btn";
      retry.textContent = t("重试", "Retry");
      retry.addEventListener("click", loadScenario2);
      banner.appendChild(retry);
    }
  }

  async function loadScenario2() {
    if (state.scenario2 || state.scenario2Request || !state.core.overview_compare) return;
    state.scenarioError = false;
    renderScenarioStatus();
    const url = state.core.overview_compare.scenario2_url;
    try {
      state.scenario2Request = fetch(url).then((response) => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
      });
      state.scenario2 = await state.scenario2Request;
    } catch {
      state.scenarioError = true;
    } finally {
      state.scenario2Request = null;
    }
    if (state.scenario !== WFH_SCENARIO) return;
    indexScenarioBuildings();
    renderActiveLayer();
  }

  function setupControls() {
    // @internal-begin
    if (!isPublic()) setupInternalControls();
    // @internal-end
    for (const project of isPortal() ? [false, true] : [false]) {
      const prefix = project ? "po-" : "";
      const controls = project ? portal.comparison : state.comparison;
      for (const [group, key, draw] of [
        ["energy", "energy", renderComparisonEnergy],
        ["season", "week", (scope) => { renderComparisonWeek(scope); renderComparisonLocation(scope); }],
        ["map", "spatial", renderComparisonMaps],
      ]) {
        const buttons = $$(`#${prefix}comparison-${group}-tabs .seg-btn`);
        for (const button of buttons) button.addEventListener("click", () => {
          for (const other of buttons) {
            other.classList.toggle("active", other === button);
            other.setAttribute("aria-pressed", String(other === button));
          }
          controls[key] = button.dataset.value;
          draw(comparisonScope(project));
        });
      }
    }
    [
      ["po-matrix-layout", (value) => {
        portal.matrixLayout = value;
        hideMetricHelp();
        renderMatrix();
      }],
      ["equity-location-tabs", (value) => {
        state.locationRollup = value;
        state.expandedLocationTiers.clear();
        renderEquity();
      }],
    ].forEach(([id, select]) => {
      const buttons = $$(`#${id} .seg-btn`);
      buttons.forEach((button) => button.addEventListener("click", () => {
        buttons.forEach((other) => {
          other.classList.toggle("active", other === button);
          other.setAttribute("aria-pressed", String(other === button));
        });
        select(button.dataset.value);
      }));
    });
    window.addEventListener("resize", () => {
      if (state.layer === "overview" && state.core) renderComparisonMaps();
      if (isPortal() ? missingResource(state.layer) : needsDetail(state.layer) && !activeScenarioData()) return;
      if (state.layer === "project-overview") { renderComparisonMaps(comparisonScope(true)); renderTechMaps(); }
      if (state.layer === "spatial") renderSpatial();
      if (state.layer === "inspector" && state.inspEgid) loadAndRenderInspector(state.inspEgid);
      if (state.layer.startsWith("method-")) renderMethodLayer();
      if (state.layer === "validation") renderValidation();
    });
  }

  // @internal-begin
  function setupInternalControls() {
    $$(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (state.layer === btn.dataset.layer) return;
        switchLayer(btn.dataset.layer);
        window.scrollTo(0, 0);
      });
    });
    $("#ctrl-scenario").addEventListener("change", (event) => {
      if (state.scenario === event.target.value) return;
      selectScenario(event.target.value);
      updateRoute();
      renderActiveLayer();
      if (!isPortal() && !activeScenarioData()) return loadScenario2();
      return portal.pending.get(state.scenario);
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
      ["method-day-mode-tabs", "hvacMode", renderDrDay],
      ["method-nonhvac-basis-tabs", "wetBasis", renderWetDay],
      ["method-nonhvac-mode-tabs", "wetMode", renderWetDay],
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

    [
      ["meter", renderValidationMeter], ["heating", renderValidationHeating],
      ["ekz", renderValidationEkz], ["sion", renderValidationSion],
    ].forEach(([key, render]) => {
      const buttons = $$(`#validation-${key}-tabs .seg-btn`);
      buttons.forEach((btn) => btn.addEventListener("click", () => {
        state.validation[key] = btn.dataset.value;
        for (const other of buttons) {
          other.classList.toggle("active", other === btn);
          other.setAttribute("aria-pressed", String(other === btn));
        }
        render(state.core.validation_summary);
      }));
    });
    $("#validation-ekz-day").addEventListener("change", () => renderValidationEkz(state.core.validation_summary));

    [
      ["tradeoff-metric-tabs", "mode", "tradeoffMode", renderSummaryTradeoff],
      ["sens-tabs", "sens", "sensMode", renderSummarySensitivity],
    ].forEach(([id, dataKey, stateKey, render]) => {
      const buttons = $$(`#${id} .seg-btn`);
      for (const button of buttons) {
        button.addEventListener("click", () => {
          state[stateKey] = button.dataset[dataKey];
          for (const other of buttons) {
            other.classList.toggle("active", other === button);
            other.setAttribute("aria-pressed", String(other === button));
          }
          render();
        });
      }
    });

    // Layer 2 spatial controls
    $("#ctrl-spatial-layer").addEventListener("change", (e) => {
      state.spatialLayer = e.target.value;
      renderSpatial();
    });
    $("#ctrl-spatial-sampled-only").addEventListener("change", (e) => {
      state.spatialHighlightInsp = e.target.checked;
      if (isPortal()) renderSpatial(); else drawSpatialCanvas();
    });

    $("#ctrl-spatial-boundaries").addEventListener("change", (e) => {
      state.spatialShowBoundaries = e.target.checked;
      if (isPortal()) renderSpatial(); else drawSpatialCanvas();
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
      $$("#equity-dim-tabs .seg-btn").forEach((other) => {
        other.classList.toggle("active", other === b);
        other.setAttribute("aria-pressed", String(other === b));
      });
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
  }
  // @internal-end

  function switchLayer(layer) {
    if (isPublic()) layer = "project-overview";
    state.layer = layer;
    $$(".tab-btn").forEach((b) => {
      const on = b.dataset.layer === layer;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", String(on));
    });
    $$(".layer").forEach((sec) => sec.classList.toggle("active", sec.id === `layer-${layer}`));
    if (!isPublic()) $("#global-controls").hidden = !needsDetail(layer);
    if (isPortal()) { hideMetricHelp(); updateRoute(); }
    renderActiveLayer();
  }

  function renderActiveLayer() {
    if (!state.core) return;
    if (isPublic()) state.layer = "project-overview";
    renderStudySetup();
    renderScenarioStatus();
    const key = isPortal() && missingResource(state.layer);
    if (key || (needsDetail(state.layer) && !activeScenarioData())) {
      if (key && !portal.errors.has(key)) loadResource(key);
      $(`#layer-${state.layer}`).hidden = true;
      return;
    }
    $(`#layer-${state.layer}`).hidden = false;
    state.visitedLayers.add(state.layer);
    renderLayer(state.layer);
  }

  function renderLayer(layer) {
    if (isPortal() ? missingResource(layer) : needsDetail(layer) && !activeScenarioData()) return;
    if (layer === "project-overview") return renderProjectOverview();
    if (layer === "overview") renderOverview();
    else if (layer === "summary") renderSummary();
    else if (layer === "spatial") renderSpatial();
    else if (layer === "temporal") renderTemporal();
    else if (layer === "inspector") {
      if (state.layer === layer) renderInspectorLayer();
      else {
        if (state.inspectorRecord) renderInspectorDetail(state.inspectorRecord);
        $("#inspector-status").replaceChildren();
        renderBuildingsTable();
      }
    } else if (layer === "validation") renderValidation();
    else if (layer.startsWith("method-")) renderMethodLayer(layer);
  }

  /* =========================================================================
   * PROJECT OVERVIEW
   * ========================================================================= */
  const publicClimate = (high) => state.core.climate[high ? "2pct" : "1pct"];
  const growthLabel = (high) => isPublic() ? publicClimate(high)[1] : high ? t("2% 最坏情景", "2% Worst-case") : t("1% 照常发展", "1% BAU");
  const climateLabel = (high) => isPublic() ? publicClimate(high)[0] : `${growthLabel(high)} (${high ? "CH2025 GWL 2.5" : "TMYx"})`;
  const techLabel = (te) => isPublic() ? state.core.technology_labels[te ? "te" : "m1m2m3"]
    : te ? "TE" : "M1+M2+M3";
  const diffusionLabel = (te) => isPublic() ? techLabel(te) : te ? t("纯经济性技术扩散 (TE)", "Purely Techno-Economic (TE)")
    : t("综合社会经济效应 (M1+M2+M3)", "Socio-Technical (M1+M2+M3)");
  const occupancyLabel = (wfh) => wfh ? t("扩大居家办公", "Expanded WFH") : t("常规作息", "Routine occupancy");
  const metric = (key) => state.core.metric_definitions[key];
  const metricName = (key) => localized(metric(key), "label");

  function metricFormula(key) {
    const f = state.core.primary_energy_profile.factors;
    return ({
      heating_cooling_primary_energy_kwh_m2_yr: "PE = PEₕ + PE꜀",
      heating_primary_energy_kwh_m2_yr: `PEₕ = 1000 × (${f.electricity} E_HP + ${f.DistrictHeating} Q_DH + ${f.Gas} Q_gas + ${f.Oil} Q_oil + ${f.Wood} Q_wood) / A`,
      cooling_primary_energy_kwh_m2_yr: `PE꜀ = 1000 × ${f.electricity} E_cool / A`,
      ht_conditioned_era_m2: "A = Σ wᵢ Aᵢ",
      domestic_peak_kw: "maxₜ P_non-HVAC(t) / 1000",
      hp_peak_kw: "maxₜ [P_heat(t) + P_cool(t)] / 1000",
      annual_pv_demand_ratio: "100 × G / D",
      regional_self_sufficiency: "100 × C / D",
      regional_self_consumption: "100 × C / G",
      domestic_consumption_l_person_day: t("V / 总人日数", "V / resident-days"),
      water_reuse_pct: "100 × V_reused / V",
      runoff_m3_event: "0.020 × 0.5 × 250² = 625",
      flood_depth_m: "max h",
      winter_flexibility_mwh_per_h: "ΔE_winter / 35",
      summer_flexibility_mwh_per_h: "ΔE_summer / 35",
    })[key] ?? (key.endsWith("_share") ? `100 × N_${key.split("_")[0].toUpperCase()} / N`
      : key.includes("_per_") ? `P_${key.split("_")[0]} / ${key.endsWith("_dw") ? "Σ wᵢ nᵢ" : "N"}` : "");
  }

  function metricUnit(key) {
    if (key.endsWith("_peak_kw")) return "MW";
    if (key.endsWith("_kwh_m2_yr")) return t("kWh/m²·年", "kWh/m²·yr");
    if (key === "domestic_consumption_l_person_day") return t("L/人·日", "L/cap·d");
    return metric(key).unit;
  }

  function definition(key) {
    const item = metric(key);
    return `<strong>${esc(metricName(key))} · ${esc(metricUnit(key))}</strong>
      <p>${esc(localized(item, "definition"))}</p><code>${esc(metricFormula(key))}</code>`;
  }

  function renderScenarioTree() {
    const narrow = window.innerWidth < 960;
    const root = t("洛桑 2050 情景体系", "Lausanne 2050 Scenarios");
    const headings = [
      t("第 1 层 · 气候与人口 (×2)", "Stage 1 · Climate & Growth (×2)"),
      t("第 2 层 · 技术扩散 (×2)", "Stage 2 · Tech Diffusion (×2)"),
      t("第 3 层 · 居民作息 (×2)", "Stage 3 · Occupancy (×2)"),
      t("共 8 种情景", "8 Scenarios"),
    ];
    const high = t("2% 最坏情景（CH2025 GWL 2.5）", climateLabel(true));
    const low = t("1% 照常发展（TMYx）", climateLabel(false));
    const wfh = t("扩大居家办公 (WFH)", "Expanded WFH");
    const routine = t("常规作息", "Routine Occupancy");
    const four = t("…… 同上分岔（×4 情景）", "… same branching (×4 scenarios)");
    const two = t("…… 同上分岔（×2 情景）", "… same split (×2 scenarios)");
    const svg = svgEl("svg", { viewBox: narrow ? "0 0 350 478" : "0 0 1300 264",
      class: "scenario-tree", role: "img", "aria-label": [root, ...headings].join(" · ") });
    svg.appendChild(svgEl("desc", {}, [high, diffusionLabel(false), wfh, routine, diffusionLabel(true), two, low, four].join(" · ")));
    const path = (d, dashed = false) => svg.appendChild(svgEl("path", { d, fill: "none",
      stroke: "#8aa9a6", "stroke-width": 1.6, "stroke-dasharray": dashed ? "4 4" : "none" }));
    const text = (x, y, label, cls) => {
      const caption = svgEl("text", { x, y: y + 5, class: cls, "text-anchor": "middle" }, label);
      svg.appendChild(caption);
      return caption;
    };
    const labels = [];
    const node = (x, y, width, label, cls = "", dot = "") => {
      const h = narrow ? 32 : 38;
      svg.appendChild(svgEl("rect", { x, y: y - h / 2, width, height: h, rx: 7, class: "tree-node " + cls }));
      if (dot) svg.appendChild(svgEl("circle", { cx: x + 20, cy: y, r: 5, fill: dot }));
      const caption = text(x + width / 2 + (dot ? 6 : 0), y, label, "tree-label " + cls);
      if (isPublic()) labels.push([caption, width - (dot ? 56 : 24)]);
    };
    if (narrow) {
      // Fold the same tree down the page, keeping the collapsed siblings on their own branches.
      path("M12 34V385H24 M12 84H24 M36 100V308H48 M36 155H48 M60 171V267H72 M60 227H72");
      path("M60 324V346H72 M36 401V423H48", true);
      headings.forEach((label, i) => text([183, 195, 207, 175][i], [57, 125, 191, 462][i], label, "tree-stage"));
      node(2, 18, 346, root, "tree-root");
      node(24, 84, 324, high);
      node(48, 155, 300, diffusionLabel(false));
      node(72, 227, 276, wfh, "", "#0b6e72");
      node(72, 267, 276, routine, "", "#40648c");
      node(48, 308, 300, diffusionLabel(true));
      node(72, 346, 276, two, "tree-same");
      node(24, 385, 324, low);
      node(48, 423, 300, four, "tree-same");
    } else {
      const shift = isPublic() ? 60 : 0; // Give the climate annotation more of the diffusion column.
      headings.forEach((label, i) => text([390 + shift / 2, 713 + shift / 2, 1025, 1232][i], 17, label, "tree-stage"));
      path(`M210 174H228V119H244 M228 174V229H244 M${536 + shift} 119h19V80h19 M${555 + shift} 119V158h19 M852 80H871V53H890 M871 80V107H890`);
      path(`M852 158H890 M${536 + shift} 229H890`, true);
      node(2, 174, 208, root, "tree-root");
      node(244, 119, 292 + shift, high);
      node(244, 229, 292 + shift, low);
      node(574 + shift, 80, 278 - shift, diffusionLabel(false));
      node(574 + shift, 158, 278 - shift, diffusionLabel(true));
      node(890, 53, 270, wfh, "", "#0b6e72");
      node(890, 107, 270, routine, "", "#40648c");
      node(890, 158, 270, two, "tree-same");
      node(890, 229, 270, four, "tree-same");
      [53, 107, 158, 229].forEach((y, i) => text(1232, y, ["1", "1", "2", "4"][i], "tree-count"));
    }
    $("#po-tree").replaceChildren(svg);
    for (const [caption, available] of labels) {
      if (caption.getComputedTextLength() > available) {
        caption.setAttribute("textLength", available);
        caption.setAttribute("lengthAdjust", "spacingAndGlyphs");
      }
    }
  }

  function renderWater() {
    $("#water-summary").replaceChildren(...portal.waterPair.map((id, i) => {
      const banner = element("div", "comparison-banner", (i ? "B" : "A") + " · " + scenarioLabel(id));
      banner.dataset.scenario = i ? "b" : "a";
      banner.dataset.scenarioId = id;
      return banner;
    }));
  }

  function renderProjectOverview() {
    const { primary_energy_profile: profile, water, metric_definitions: definitions } = state.core;
    renderScenarioTree();
    $("#po-exclusions").textContent = localized(water, "note");
    const visibleMetrics = Object.keys(definitions).filter((key) =>
      key !== "ev_peak_kw" && !key.endsWith("_flexibility_kwh_per_step"));
    const carriers = { electricity: t("电力", "Electricity"), DistrictHeating: t("区域供热", "District heat"),
      Gas: t("天然气", "Gas"), Oil: t("燃油", "Oil"), Wood: t("木材", "Wood") };
    $("#po-definitions").innerHTML = `
      <p><strong>${esc(profile.version)}</strong> · ${esc(localized(profile, "assumptions"))}</p>
      <p>${Object.entries(profile.factors).map(([carrier, factor]) =>
        `${carriers[carrier]} (${profile.ids[carrier]}) × ${factor}`).join(" · ")}</p>
      <p>${t("E 和 Q 以 MWh 计，P 以 kW 计。N 为建筑总数，w 为抽样权重。G 为全年发电量，D 为全年用电量，C 为每 15 分钟区域发电与用电较小值的全年总和。",
        "E and Q are in MWh and P in kW. N counts buildings and w denotes sampling weights. G is annual PV generation, D is annual demand and C sums the smaller of regional generation and demand in each 15-minute interval.")}</p>
      <div class="definition-list">${visibleMetrics.map((key) => `<div>${definition(key)}</div>`).join("")}</div>`;
    renderMatrix();
    renderTechnology();
    renderOverview(comparisonScope(true));
    renderWater();
  }

  function hideMetricHelp() {
    const popover = $("#metric-popover");
    popover.hidden = true;
    popover.replaceChildren();
    portal.helpTarget = null;
  }

  function setupMetricHelp() {
    window.addEventListener("keydown", (event) => { if (event.key === "Escape") hideMetricHelp(); });
    window.addEventListener("pointerdown", (event) => { if (event.target !== portal.helpTarget) hideMetricHelp(); });
    window.addEventListener("scroll", hideMetricHelp);
    window.addEventListener("resize", hideMetricHelp);
  }

  function bindMetricHelp(target, html) {
    const show = () => {
      const popover = $("#metric-popover");
      portal.helpTarget = target;
      popover.innerHTML = html;
      popover.hidden = false;
      const rect = target.getBoundingClientRect();
      const left = Math.min(window.innerWidth - popover.offsetWidth - 10, rect.left + rect.width / 2 - popover.offsetWidth / 2);
      const above = rect.top - popover.offsetHeight - 8;
      const below = Math.min(rect.bottom + 8, window.innerHeight - popover.offsetHeight - 10);
      popover.style.left = `${Math.max(10, left)}px`;
      popover.style.top = `${Math.max(10, above >= 10 ? above : below)}px`;
    };
    const hide = () => { if (portal.helpTarget === target) hideMetricHelp(); };
    target.setAttribute("aria-describedby", "metric-popover");
    for (const event of ["pointerenter", "focus", "click"]) target.addEventListener(event, show);
    target.addEventListener("pointerleave", () => { if (document.activeElement !== target) hide(); });
    target.addEventListener("blur", hide);
  }

  function matrixSpecs() {
    const compact = portal.matrixLayout === "quad-2x3";
    const m = (key, zh, en, scale = 1, axis = 0) => ({ key, label: t(zh, en), scale, axis });
    return [
      { row: t("消耗", "Consumption"), floors: [125, 125], metrics: [
        m("heating_cooling_primary_energy_kwh_m2_yr", "供暖制冷|一次能源", "Heating +|cooling PE"),
        m("domestic_peak_kw", "住户峰值", "Domestic|peak", 0.001, 1), m("hp_peak_kw", "热泵峰值", "HP peak", 0.001, 1),
      ] },
      { water: true, floors: [200], metrics: [
        m("domestic_consumption_l_person_day", "生活用水量", "Domestic water"),
      ] },
      { row: t("依赖度", "Dependency"), floors: [100], metrics: [
        m("annual_pv_demand_ratio", compact ? "年度光伏|供需比" : "年度光伏供需比",
          compact ? "Annual|PV/demand" : "Annual PV/demand", 100),
        m("regional_self_sufficiency", "区域自给率", compact ? "Self-|sufficiency" : "Self-sufficiency", 100),
      ] },
      { water: true, floors: [100], metrics: [m("water_reuse_pct", "水回用率", "Water reuse")] },
      { row: t("韧性", "Resilience"), floors: [16, 100], metrics: [
        m("winter_flexibility_mwh_per_h", "冬季灵活性", "Winter|flexibility"),
        m("summer_flexibility_mwh_per_h", "夏季灵活性", "Summer|flexibility"),
        m("pv_adoption_share", "光伏普及率", compact ? "PV|adoption" : "PV adoption", 100, 1),
        m("hp_adoption_share", "热泵普及率", compact ? "HP|adoption" : "HP adoption", 100, 1),
      ] },
      { water: true, floors: [800, 0.2], metrics: [
        m("runoff_m3_event", "径流量", "Runoff"), m("flood_depth_m", "积水深度", "Flood depth", 1, 1),
      ] },
    ];
  }

  function matrixValue(id, { key, scale }) {
    return (state.core.scenarios[id].kpis[key] ?? state.core.water[key]) * scale;
  }

  function matrixDomain(spec) {
    return spec.floors.map((floor, i) => {
      const values = spec.metrics.filter((m) => m.axis === i)
        .flatMap((m) => state.core.scenario_order.map((id) => matrixValue(id, m)));
      const upper = Math.max(...values) * 1.10;
      const lower = Math.min(0, ...values);
      return [lower < 0 ? -niceMax(-1.1 * lower) : 0, upper <= floor ? floor : niceMax(upper, floor)];
    });
  }

  function metricReading(id, m, unit) {
    const k = state.core.scenarios[id].kpis;
    const reading = `${scenarioLabel(id)} · ${metricName(m.key)} · ${fmt(matrixValue(id, m), 2)} ${unit}`;
    let extra = "";
    if (m.key === "heating_cooling_primary_energy_kwh_m2_yr") {
      extra = t("供暖 {0}，制冷 {1} kWh/m²·年", "Heating {0}, cooling {1} kWh/m²·yr",
        fmt(k.heating_primary_energy_kwh_m2_yr, 2), fmt(k.cooling_primary_energy_kwh_m2_yr, 2));
    } else if (m.key.endsWith("_peak_kw")) {
      extra = t("每户 {0} kW · 每栋 {1} kW", "{0} kW per dwelling · {1} kW per building",
        fmt(k[`${m.key}_per_dw`], 3), fmt(k[`${m.key}_per_bldg`], 3));
    } else if (["regional_self_sufficiency", "annual_pv_demand_ratio"].includes(m.key)) {
      extra = `${metricName("regional_self_consumption")} (C/G) · ${fmtPct(k.regional_self_consumption, 2)}`;
    } else if (m.key in state.core.water) extra = localized(state.core.water, "note");
    return { reading, extra };
  }

  function element(tag, className, text) {
    const node = document.createElement(tag);
    node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  // Use the same viewBox scale across each three-column row, with room for the
  // widest tick on either side. Each group's pitch also sets its help-button track.
  function matrixGeometry({ water, dimension }) {
    const layout = portal.matrixLayout;
    let width;
    if (layout === "quad-3x2") width = water ? 212 : 376;
    if (layout === "quad-2x3") width = [242, 164, 288][dimension];
    if (layout === "occ-lr") width = water ? [186, 186, 270][dimension] : 640;
    if (layout === "occ-tb") width = [460, 312, 548][dimension];
    // Stacked phone charts can use tighter group spacing than full-width desktop panels.
    if (layout.startsWith("occ-") && window.innerWidth < 680) {
      width = water ? [230, 230, 270][dimension] : [376, 276, 462][dimension];
    }
    const left = water ? 26 : [34, 26, 20][dimension];
    const right = width - (water ? [6, 6, 28][dimension] : [34, 6, 26][dimension]);
    return { width, left, right };
  }

  function matrixChart(spec, ids, palette) {
    const { water, metrics, domain, index, row } = spec;
    const units = domain.map((_, axis) => metricUnit(metrics.find((m) => m.axis === axis).key));
    const colors = ["#354b4d", "#906225"];
    const { width, left, right } = matrixGeometry(spec);
    // Shorten the public plot, keeping type, bar widths and help tracks at native scale.
    const compact = isPublic() && portal.matrixLayout === "quad-2x3";
    const top = compact ? 24 : 38, bottom = compact ? 78 : 132;
    const height = compact ? 128 : 192, step = (right - left) / metrics.length;
    const chart = element("div", "matrix-chart");
    const pitch = Math.min(32, (step - 6) / ids.length);
    const barWidth = Math.min(22, pitch - 4);
    chart.dataset.chart = String(index);
    chart.dataset.system = water ? "water" : "energy";
    chart.dataset.domain = JSON.stringify(domain);
    const header = element("div", "matrix-head");
    const system = water ? t("水", "Water") : t("能源", "Energy");
    header.appendChild(element("strong", "", `${row} · ${system}`));
    if (water) header.appendChild(isPublic()
      ? element("span", "provisional", state.core.water.badge)
      : element("span", "placeholder", t(state.core.water.badge, "Placeholder · Water")));
    const svg = svgEl("svg", { viewBox: `0 0 ${width} ${height}`, role: "group",
      "aria-label": metrics.map((m) => metricName(m.key)).join(" · "), "data-domain": chart.dataset.domain });
    const hatch = `hatch-${ids[0]}-${index}`;
    if (water) {
      const pattern = svgEl("pattern", { id: hatch, width: 6, height: 6, patternUnits: "userSpaceOnUse" });
      pattern.appendChild(svgEl("path", { d: "M-1 1L1 -1M0 6L6 0M5 7L7 5", stroke: "#526e76", "stroke-width": 1.2 }));
      const defs = svgEl("defs");
      defs.appendChild(pattern);
      svg.appendChild(defs);
    }
    const y = (value, axis) => {
      const [min, max] = domain[axis];
      return bottom - (bottom - top) * (value - min) / (max - min);
    };
    for (let i = 0; i <= 4; i++) {
      const cy = bottom - i * (bottom - top) / 4;
      svg.appendChild(svgEl("line", { x1: left, x2: right, y1: cy, y2: cy, stroke: i ? "#dfe9e6" : "#90a8a4" }));
      domain.forEach(([min, max], axis) => {
        const value = min + (max - min) * i / 4;
        svg.appendChild(svgEl("text", { x: axis ? right + 4 : left - 4, y: cy + 4,
          "text-anchor": axis ? "start" : "end", fill: colors[axis] }, String(+value.toFixed(3))));
      });
    }
    units.forEach((unit, i) => svg.appendChild(svgEl("text", { x: i ? width - 4 : 4, y: compact ? 10 : 14,
      fill: colors[i], "text-anchor": i ? "end" : "start" }, unit)));
    const split = metrics.findIndex((m) => m.axis === 1);
    if (split > 0) {
      const x = left + step * split;
      svg.appendChild(svgEl("line", { x1: x, x2: x, y1: top - 9, y2: height - 8, class: "matrix-divider",
        stroke: "#aabbb8", "stroke-dasharray": "3 4" }));
    }
    const help = element("div", "matrix-help");
    help.style.marginInline = `${100 * left / width}% ${100 * (width - right) / width}%`;
    metrics.forEach((m, i) => {
      const x = left + step * (i + 0.5), unit = units[m.axis];
      ids.forEach((id, j) => {
        const value = matrixValue(id, m), end = y(value, m.axis), zero = y(0, m.axis);
        const center = x + (j - (ids.length - 1) / 2) * pitch;
        const bounds = { x: center - barWidth / 2, y: Math.min(end, zero), width: barWidth, height: Math.abs(end - zero) };
        const { reading, extra } = metricReading(id, m, unit);
        const bar = svgEl("rect", { ...bounds, fill: palette[j].color, opacity: water ? 0.32 : 1,
          tabindex: 0, "data-scenario": id, "data-metric": m.key, "data-value": value, "aria-label": reading });
        bar.appendChild(svgEl("title", {}, extra ? `${reading} — ${extra}` : reading));
        bindMetricHelp(bar, `<strong>${esc(reading)}</strong><p>${esc(extra)}</p>`);
        svg.appendChild(bar);
        if (water) svg.appendChild(svgEl("rect", { ...bounds, fill: `url(#${hatch})`, "pointer-events": "none" }));
        const digits = m.key === "flood_depth_m" ? 2 : water || Math.abs(value) >= 100 ? 0 : 1;
        svg.appendChild(svgEl("text", { x: center, y: bounds.y - 5,
          class: "bar-value", "text-anchor": "middle", fill: "#213e40" }, fmt(value, digits)));
      });
      const lines = m.label.split("|");
      lines.forEach((line, row) => svg.appendChild(svgEl("text", { x, y: (compact ? 105 : 162) - (compact ? 13 : 15) * (lines.length - 1 - row),
        "text-anchor": "middle", fill: colors[m.axis], class: "metric-label" }, line)));
      svg.appendChild(svgEl("text", { x, y: compact ? 118 : 178, "text-anchor": "middle", fill: colors[m.axis],
        class: "metric-unit", "data-metric": m.key,
        ...(step < 65 && m.key === "heating_cooling_primary_energy_kwh_m2_yr"
          ? { textLength: step - 6, lengthAdjust: "spacingAndGlyphs" } : {}) }, `(${unit})`));
      const button = element("button", "metric-help-btn", "?");
      button.type = "button";
      button.dataset.metric = m.key;
      button.setAttribute("aria-label", t("查看{0}定义", "Define {0}", metricName(m.key)));
      bindMetricHelp(button, definition(m.key));
      help.appendChild(button);
    });
    chart.append(header, svg, help);
    return chart;
  }

  function renderMatrix() {
    const matrix = $("#po-matrix");
    const specs = matrixSpecs();
    specs.forEach((spec, index) => {
      spec.index = index;
      spec.dimension = Math.floor(index / 2);
      if (spec.water) spec.row = specs[index - 1].row;
      spec.domain = matrixDomain(spec);
    });
    const layout = portal.matrixLayout;
    matrix.dataset.layout = layout;
    const byOccupancy = layout.startsWith("occ-");
    const palette = byOccupancy ? [
      { prefix: "1pct_te", label: `${growthLabel(false)} · ${techLabel(true)}`, color: "#8ba6be" },
      { prefix: "1pct_m1m2m3", label: `${growthLabel(false)} · ${techLabel(false)}`, color: "#2c587c" },
      { prefix: "2pct_te", label: `${growthLabel(true)} · ${techLabel(true)}`, color: "#e09866" },
      { prefix: "2pct_m1m2m3", label: `${growthLabel(true)} · ${techLabel(false)}`, color: "#b54826" },
    ] : [
      { label: occupancyLabel(false), color: "#40648c" },
      { label: occupancyLabel(true), color: "#0b6e72" },
    ];
    $("#po-matrix-key").replaceChildren(...palette.map(({ label, color }) => {
      const item = element("span", "", label);
      item.style.setProperty("--swatch", color);
      return item;
    }), element("span", "", isPublic() ? "Water (provisional)" : t("水系统示意数据", "Water placeholder")));

    const energy = specs.filter((spec) => !spec.water);
    const water = specs.filter((spec) => spec.water);
    if (byOccupancy) {
      matrix.replaceChildren();
      for (const occupancy of ["routine", "wfh"]) {
        const ids = palette.map(({ prefix }) => `${prefix}_${occupancy}`);
        const panel = element("section", "matrix-panel");
        panel.dataset.scenarios = ids.join(" ");
        panel.appendChild(element("h3", "matrix-panel-title", occupancy === "routine"
          ? t("常规作息", "Routine Occupancy") : t("扩大居家办公 (WFH)", "Expanded WFH")));
        for (const [system, heading, charts] of [
          ["energy", t("能源系统", "Energy"), energy], ["water", t("水系统", "Water"), water],
        ]) {
          const block = element("div", "matrix-block");
          block.dataset.system = system;
          block.append(element("h4", "", heading), ...charts.map((spec) => matrixChart(spec, ids, palette)));
          panel.appendChild(block);
        }
        matrix.appendChild(panel);
      }
      return;
    }

    const ordered = layout === "quad-2x3" ? [...energy, ...water] : specs;
    const horizontal = element("div", "matrix-horizontal");
    horizontal.append(element("span", "", `← ${diffusionLabel(true)}`), element("span", "matrix-origin"),
      element("span", "", `${diffusionLabel(false)} →`));
    matrix.replaceChildren(
      element("div", "matrix-north", isPublic() ? `↑ ${climateLabel(true)}` : t("↑ 2% 最坏情景（极端气候 · CH2025 GWL 2.5）", "↑ 2% Worst-case (Extreme Climate · CH2025 GWL 2.5)")),
      element("div", "matrix-vertical"), horizontal,
      element("div", "matrix-south", isPublic() ? `↓ ${climateLabel(false)}` : t("↓ 1% 照常发展（常规气候 · TMYx）", "↓ 1% BAU (Routine Climate · TMYx)")));
    for (const high of [true, false]) {
      for (const te of [true, false]) {
        const prefix = `${high ? "2pct" : "1pct"}_${te ? "te" : "m1m2m3"}`;
        const ids = [`${prefix}_routine`, `${prefix}_wfh`];
        const quadrant = element("section", "quadrant");
        quadrant.dataset.scenarios = ids.join(" ");
        quadrant.dataset.row = high ? "north" : "south";
        quadrant.dataset.column = te ? "west" : "east";
        quadrant.setAttribute("aria-label", `${climateLabel(high)} · ${diffusionLabel(te)}`);
        const tech = isPublic() ? techLabel(te)
          : te ? t("纯经济性 TE", "TE") : t("综合社会经济效应 M1+M2+M3", "M1+M2+M3");
        const climate = isPublic() && !high ? "1% Moderate Climate" : growthLabel(high);
        quadrant.appendChild(element("h3", "quadrant-heading", `${climate} · ${tech}`));
        ordered.forEach((spec) => quadrant.appendChild(matrixChart(spec, ids, palette)));
        matrix.appendChild(quadrant);
      }
    }
  }

  /* Shared comparison cards for the fixed and selectable pairs. */
  function comparisonScenarios() {
    const scenarios = [{
      id: "a", data: state.core,
      short: t("情景 A · 1% 低增长", "A · 1% Low Growth"),
      title: t("情景 A · 1% 低增长（常规作息）", "Scenario A · 1% Low Growth (Routine Occupancy)"),
    }];
    if (state.core.overview_compare) scenarios.push({
      id: "b", data: state.core.overview_compare,
      short: t("情景 B · 2% WFH · GWL2.5", "B · 2% WFH · GWL2.5"),
      title: t("情景 B · 2% 高增长（扩大 WFH · CH2025 GWL 2.5）", "Scenario B · 2% High Growth (Expanded WFH · CH2025 GWL 2.5)"),
    });
    return scenarios;
  }

  function comparisonScope(project = false) {
    const entries = isPortal() ? [] : comparisonScenarios();
    if (isPortal()) {
      const ids = project ? portal.pair : state.core.legacy_pair;
      ids.forEach((key, i) => {
        const entry = state.core.scenarios[key];
        const side = i === 0 ? "A" : "B";
        entries[i] = { id: side.toLowerCase(), key, data: entry.summary,
          short: `${side} · ${localized(entry, "short")}`, title: `${side} · ${scenarioLabel(key)}` };
      });
    }
    return { project, entries, controls: project ? portal.comparison : state.comparison,
      node: (part) => $(`#${project ? "po-" : ""}comparison-${part}`) };
  }

  function comparisonPair(scope, target, draw, showLabels = true) {
    const panels = scope.entries.map((scenario) => {
      const panel = document.createElement("div");
      panel.className = "comparison-panel";
      panel.dataset.scenario = scenario.id;
      if (scenario.key) panel.dataset.scenarioId = scenario.key;
      if (showLabels) {
        const heading = document.createElement("h4");
        heading.className = "comparison-column-label";
        heading.textContent = scenario.short;
        panel.appendChild(heading);
      }
      return { panel, scenario };
    });
    // Mount both stages before measuring Canvas or SVG geometry.
    target.replaceChildren(...panels.map(({ panel }) => panel));
    for (const { panel, scenario } of panels) draw(panel, scenario);
  }

  function comparisonChartBox(panel) {
    const box = document.createElement("div");
    box.className = "chart-box comparison-chart";
    panel.appendChild(box);
    return box;
  }

  function renderOverview(scope = comparisonScope()) {
    if (scope.project && isPublic()) {
      scope.node("weather").textContent = "The 2024 baseline uses historical weather and installed rooftop solar. "
        + "Electricity includes resistance heating. Both 2050 scenarios use 50% of suitable roof area for solar. "
        + "Electricity covers private meters.";
    } else if (scope.project) {
      const weather = scope.entries.map(({ key }) => state.core.scenarios[key].growth === "1pct"
        ? t("洛桑机场 TMYx", "Lausanne AP TMYx")
        : t("按 CH2025 GWL 2.5（Pully）调整的洛桑机场 TMYx", "Lausanne AP TMYx adjusted with CH2025 GWL 2.5 (Pully)"));
      scope.node("weather").textContent = t(
        "2024 年采用历史天气和已投运光伏，计入直热电暖。2050 年两种情景均采用 PV50，用电量按住户电表统计。情景 A 气象数据为 {0}，情景 B 为 {1}。",
        "The 2024 baseline includes historical weather, commissioned PV and resistance heating. Both 2050 cases use PV50 and private meters. Weather for A is {0} and for B is {1}.", ...weather);
    }
    comparisonPair(scope, scope.node("banner"), (panel, { data, title, key }) => {
      const meta = data.meta;
      panel.className = "comparison-banner";
      const target = isPublic() ? meta.wfh_target : meta.target_cluster0_share;
      const { weather_label: weather, sampling_design: design } = meta.provenance ?? {};
      let weatherLabel = weather;
      if (weather?.startsWith("CH2025 Pully GWL2.5")) {
        weatherLabel = t("CH2025 GWL 2.5（Pully）", "CH2025 GWL 2.5 (Pully)");
      } else if (weather?.startsWith("TMYx")) {
        weatherLabel = t("TMYx 天气", "TMYx weather");
      }
      const n = fmtInt(meta.sample_buildings);
      const sample = design?.coupled_existing != null
        ? t("耦合样本 n = {0}（{1} 既有 + {2} 新建）", "Coupled sample n = {0} ({1} existing + {2} new)",
          n, fmtInt(design.coupled_existing), fmtInt(design.new_build_stratified))
        : t("样本 n = {0}", "Sample n = {0}", n);
      const technology = techLabel(key && state.core.scenarios[key].technology === "te");
      const assumptions = isPublic() ? [`Stratified sample · ${n} buildings`]
        : [t("技术扩散 {0}", "{0} adoption", technology), weatherLabel, sample].filter(Boolean);
      panel.innerHTML = `
        <h2>${esc(title)}</h2>
        <p class="comparison-stock">
          ${isPublic() ? "<span>Simulation coverage</span>" : ""}<span>${t("<strong>{0}</strong> 栋建筑", "<strong>{0}</strong> buildings", fmtInt(meta.population_buildings))}</span>
          <span>${t("<strong>{0}</strong> 户住宅", "<strong>{0}</strong> dwellings", fmtInt(meta.population_dwellings))}</span>
        </p>
        <p>${t("工作日 09–17 时在家比例 {0}", "Weekday presence, 09:00–17:00 · {0}", fmtPct(meta.realized_weekday_daytime_presence_09_17))}
          ${Number.isFinite(target) ? esc(isPublic() ? ` · Expanded WFH target ${fmtPct(target, 0)}` : t(" · 聚类 0 目标 {0}", " · Cluster 0 target {0}", fmtPct(target))) : ""}</p>
        <p class="comparison-assumptions">${esc(assumptions.join(" · "))}</p>`;
    }, false);
    renderComparisonEnergy(scope);
    renderComparisonWeek(scope);
    renderComparisonMaps(scope);
    renderComparisonLocation(scope);
  }

  function comparisonStackChart(box, { labels, columns, lines = [], left, right, title, divider, height = 252, width = 560, labelFormat }) {
    const W = width, H = height, M = { t: divider === undefined ? 22 : 26, b: divider === undefined ? 34 : 55, l: 58, r: right ? 60 : 18 };
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, role: "group", "aria-label": title });
    const scroller = document.createElement("div");
    scroller.className = "chart-plot-scroll";
    scroller.appendChild(svg);
    box.replaceChildren(scroller);
    const tip = makeTooltip(box);
    const groupWidth = (W - M.l - M.r) / labels.length;
    const center = (index) => M.l + groupWidth * (index + 0.5);
    const scales = drawBarAxes(svg, W, H, M, left, right);
    if (divider !== undefined) svg.appendChild(svgEl("line", {
      x1: M.l + groupWidth * divider, x2: M.l + groupWidth * divider, y1: M.t, y2: H - M.b,
      stroke: "#a6b8b4", "stroke-dasharray": "4 4", "data-dr-divider": divider,
    }));

    const focusGroups = [];
    columns.forEach((bars, i) => {
      const cx = center(i);
      const group = svgEl("g", { class: "bar-group", "data-category": i, tabindex: 0, role: "group" });
      group.appendChild(svgEl("rect", {
        x: cx - groupWidth / 2, y: M.t, width: groupWidth, height: H - M.t - M.b, fill: "transparent",
      }));
      const values = [];
      const rows = [];
      const addValue = (mark, value, unit) => {
        if (!Number.isFinite(value)) return;
        const formatted = fmtExact(value) + (unit === "%" ? "%" : ` ${unit}`);
        values.push(`${mark.name} ${formatted}`);
        rows.push(`<div class="tt-row"><span>${esc(mark.name)}</span><strong>${esc(formatted)}</strong></div>`);
      };
      for (const { marks, offset = 0, width = 0.22, year, totals = false, labelValues = false } of bars) {
        let positive = 0;
        let negative = 0;
        for (const { mark, value, unit } of marks) {
          if (!Number.isFinite(value)) continue;
          const scale = scales[mark.axis || "left"];
          const start = value >= 0 ? positive : negative;
          const end = start + value;
          const y1 = scale(start), y2 = scale(end);
          if (value >= 0) positive = end;
          else negative = end;
          group.appendChild(svgEl("rect", {
            x: cx + groupWidth * (offset - width / 2), y: Math.min(y1, y2),
            width: groupWidth * width, height: Math.abs(y2 - y1), fill: mark.fill,
            "data-series": mark.id, "data-axis": mark.axis || "left", "data-value": value,
            ...(year ? { "data-year": year } : {}),
          }));
          if (labelValues) {
            const label = labelFormat ? labelFormat(value) : unit === "%" ? `${fmtInt(value)}%` : value === 0 ? "0" : fmtSign(value, 0).replace("-", "−");
            group.appendChild(svgEl("text", {
              x: cx + groupWidth * offset, y: Math.min(y1, y2) - 5, class: "bar-value",
              "text-anchor": "middle", "data-bar-label": mark.id,
            }, label));
          }
          addValue(mark, value, unit);
        }
        if (totals) for (const total of [positive, negative]) {
          group.appendChild(svgEl("text", {
            x: cx, y: scales.right(total) + (total >= 0 ? -5 : 13), class: "bar-value",
            "text-anchor": "middle", "data-dr-total": total,
          }, total < 0 ? `−${fmtInt(-total)}` : `+${fmtInt(total)}`));
        }
      }
      for (const line of lines) addValue(line, line.data[i], line.unit);
      const title = labels[i].join(" ");
      labels[i].forEach((label, row) => group.appendChild(svgEl("text", {
        x: cx, y: H - M.b + 18 + 14 * row, "text-anchor": "middle", class: "bar-category",
      }, label)));
      group.setAttribute("aria-label", [title, ...values].join(". "));
      const show = (clientX, clientY) => {
        tip.innerHTML = `<div class="tt-title">${esc(title)}</div>${rows.join("")}`;
        positionTooltip(box, tip, clientX, clientY);
      };
      group.addEventListener("pointermove", (event) => show(event.clientX, event.clientY));
      group.addEventListener("focus", () => {
        const rect = group.getBoundingClientRect();
        show(rect.left + rect.width / 2, rect.top + rect.height / 2);
      });
      group.addEventListener("pointerleave", () => { if (document.activeElement !== group) tip.hidden = true; });
      group.addEventListener("blur", () => { tip.hidden = true; });
      focusGroups.push(group);
    });
    svg.append(...focusGroups);
    for (const line of lines) {
      const points = line.data.flatMap((value, i) => Number.isFinite(value)
        ? [`${center(i) + groupWidth * line.offset},${scales[line.axis || "left"](value)}`] : []);
      svg.appendChild(svgEl("polyline", {
        points: points.join(" "), fill: "none", ...strokeAttrs(line), "data-series": line.id, "pointer-events": "none",
      }));
    }
    svg.appendChild(svgEl("line", {
      x1: M.l, x2: W - M.r, y1: scales.zero, y2: scales.zero,
      stroke: "#6d8280", "stroke-width": 1.2, "data-shared-zero": scales.zero, "pointer-events": "none",
    }));
    scroller.addEventListener("scroll", () => { tip.hidden = true; });
  }

  function renderComparisonEnergy(scope = comparisonScope()) {
    const baseline = state.core.baseline_2024;
    const energy = scope.controls.energy === "electric";
    const months = Array.from({ length: 12 }, (_, i) => String(i + 1));
    const makeMark = (key, zh, en, color, historical) => barMark({
      id: key, name: `${historical ? "2024" : "2050"} · ${t(zh, en)}`, color,
      axis: !energy && key === "electric_heating_mwh_e" ? "right" : "left",
    });
    const stackMarks = (historical) => {
      const make = (key, zh, en, muted, vivid) => makeMark(key, zh, en, historical ? muted : vivid, historical);
      return energy ? [
        make("non_hvac_mwh_e", "非暖通用电", "Non-HVAC electricity", "#b0bdc5", "#40648c"),
        make("electric_heating_mwh_e", historical ? "热泵与直热电暖" : "热泵供暖", historical ? "HP and resistance heating" : "HP heating", "#91b9b7", "#0b6e72"),
        make("hp_cooling_mwh_e", "电制冷", "Electric cooling", "#c8dedc", "#5996bc"),
      ] : [
        make("dh_mwh_th", "区域供热", "District heat", "#a4b9b6", "#0b6e72"),
        make("other_mwh_th", "气、油、木供热", "Gas, oil and wood heat", "#cbbda8", "#a87142"),
        make("electric_heating_mwh_e",
          historical ? "电供暖（热泵 + 直热）" : "电气化供暖（热泵）",
          historical ? "Electric heating (HP + resistance)" : "Electrified heating (HP)", "#8d9eae", "#40648c"),
      ];
    };
    const historicalMarks = baseline ? stackMarks(true) : [];
    const projectedMarks = stackMarks(false);
    const pvMarks = [
      ...(baseline ? [profileMark({ id: "pv-2024", name: t("2024 已投运光伏", "2024 commissioned PV"), color: "#8d6e3f",
        dash: "5 4", year: 2024, offset: -0.20, unit: "GWhₑ" })] : []),
      profileMark({ id: "pv-2050", name: t("2050 屋顶光伏 PV50", "2050 rooftop PV50"), color: "#b87a1c", year: 2050, offset: 0.17, unit: "GWhₑ" }),
    ];
    const electricHeat = (row) => row.electric_heating_mwh_e ?? row.hp_heating_mwh_e;
    const pv = (row) => row.pv_generation_mwh ?? row.pv_50?.generation_mwh;
    const allMonths = [
      ...Object.values(baseline?.monthly || {}),
      ...scope.entries.flatMap(({ data }) => Object.values(data.annual_baseline.monthly)),
    ];
    const leftMax = niceMax(1.08 * Math.max(0, ...allMonths.map((row) => energy
      ? Math.max(row.total_electric_mwh_e, pv(row)) : row.dh_mwh_th + row.other_mwh_th)) / 1000);
    const right = energy ? undefined : {
      title: t("电气化供暖 (GWhₑ)", "Electrified heating (GWhₑ)"), color: "#40648c",
      max: niceMax(1.08 * Math.max(0, ...allMonths.map(electricHeat)) / 1000),
    };
    const left = { title: energy ? t("电量 (GWhₑ)", "Electricity (GWhₑ)") : t("供热 (GWhₜₕ)", "Delivered heat (GWhₜₕ)"), max: leftMax };
    comparisonPair(scope, scope.node("monthly"), (panel, { data, short }) => {
      const monthly = data.annual_baseline.monthly;
      const columns = months.map((month) => [
        { year: 2024, row: baseline?.monthly[month], marks: historicalMarks, offset: -0.20, width: 0.25 },
        { year: 2050, row: monthly[month], marks: projectedMarks, offset: 0.17, width: 0.37 },
      ].flatMap(({ row, marks, ...bar }) => {
        if (!row) return [];
        const values = marks.map((mark) => ({
          mark, value: (mark.id === "electric_heating_mwh_e" ? electricHeat(row) : row[mark.id]) / 1000,
          unit: energy || mark.axis === "right" ? "GWhₑ" : "GWhₜₕ",
        }));
        return energy ? [{ ...bar, marks: values }] : [
          { ...bar, marks: values.slice(0, 2), width: bar.width * 0.64, offset: bar.offset - bar.width * 0.18 },
          { ...bar, marks: values.slice(2), width: bar.width * 0.30, offset: bar.offset + bar.width * 0.38 },
        ];
      }));
      const lines = energy ? pvMarks.map((mark) => ({
        ...mark, data: months.map((month) => {
          const row = mark.year === 2024 ? baseline?.monthly[month] : monthly[month];
          return row ? pv(row) / 1000 : NaN;
        }),
      })) : [];
      comparisonStackChart(comparisonChartBox(panel), {
        labels: months.map((month) => [month]), columns, lines, left, right, title: `${short} · ${left.title}`,
      });
    });
    renderLegend(scope.node("energy-legend"), axisQualified([...historicalMarks, ...projectedMarks, ...(energy ? pvMarks : [])], right));
    renderComparisonAnnual(scope, electricHeat, pv);
  }

  function renderComparisonAnnual(scope, electricHeat, pv) {
    const historical = state.core.baseline_2024?.annual;
    const a = scope.entries[0].data.annual_baseline.total;
    const b = scope.entries[1]?.data.annual_baseline.total;
    const rows = [
      [t("住户非暖通用电", "Private non-HVAC electricity"), (row) => row.non_hvac_mwh_e],
      [t("电气化供暖（热泵）", "Electrified heating (HP)"), electricHeat],
      [t("电制冷", "Electric cooling"), (row) => row.hp_cooling_mwh_e],
      [t("总用电量", "Gross electricity demand"), (row) => row.total_electric_mwh_e],
      [t("区域供热", "District heating"), (row) => row.dh_mwh_th, "GWhₜₕ"],
      [t("气、油、木供热", "Gas, oil and wood heat"), (row) => row.other_mwh_th, "GWhₜₕ"],
      [t("屋顶光伏发电", "Rooftop PV generation"), pv],
    ];
    const totals = rows.map(([label, get, unit = "GWhₑ"], index) => {
      const value = (row) => row ? fmt(get(row) / 1000, 1) : "—";
      const change = b && get(a) ? (get(b) / get(a) - 1) * 100 : NaN;
      const detail = index === 1 && historical
        ? `<small>${t("热泵 {0} + 直热电暖 {1}", "HP {0} + resistance {1}", fmt(historical.hp_heating_mwh_e / 1000), fmt(historical.resistance_heating_mwh_e / 1000))}</small>` : "";
      return `<tr${index === 3 ? ' class="comparison-total"' : ""}>
        <th scope="row">${esc(label)} <span class="comparison-unit">(${unit})</span></th>
        <td>${value(historical)}${detail}</td><td>${value(a)}</td>
        ${b ? `<td>${value(b)}</td><td>${Number.isFinite(change) ? fmtSign(change) + "%" : "—"}</td>` : ""}
      </tr>`;
    });
    const pvShare = (row) => [row.pv_50?.regional_self_consumption, row.pv_50?.private_self_consumption];
    const pair = (values) => values.map((value) => fmtPct(value)).join(" / ");
    const points = (row) => pvShare(row).map((value, i) => fmtSign((value - pvShare(a)[i]) * 100)).join(" / ");
    scope.node("annual").innerHTML = `
      <table><thead><tr>
        <th scope="col">${t("指标", "Metric")}</th><th scope="col">${t("2024 基准", "2024 Baseline")}</th>
        <th scope="col">${scope.project ? esc(scope.entries[0].short) : t("2050 · 1% 低增长", "2050 · 1% Low Growth")}</th>
        ${b ? `<th scope="col">${scope.project ? esc(scope.entries[1].short) : "2050 · 2% WFH · GWL2.5"}</th><th scope="col">${t("情景 B 对比 情景 A", "Scenario B vs. A")}</th>` : ""}
      </tr></thead><tbody>${totals.join("")}
        <tr><th scope="row">${t("区域光伏消纳率 / 单体光伏自用率", "Regional PV use / Building PV self-consumption")}</th>
        <td>${pair([null, historical?.pv_private_self_consumption])}</td><td>${pair(pvShare(a))}</td>
        ${b ? `<td>${pair(pvShare(b))}</td><td>${points(b)} ${t("百分点", "pp")}</td>` : ""}</tr>
      </tbody></table>`;
  }

  function comparisonCaseLabels() {
    return [
      [t("无干预基准", "No-DR Baseline")], [t("自愿", "Voluntary")], [t("2h 错峰", "2h staggered")],
    ];
  }

  function baselineWetKwhWeek(entry) {
    const baseline = entry.arms.baseline;
    const raw = baseline.timeseries_15min?.wet_mw;
    const diurnal = baseline.diurnal_96?.wet_mw;
    return entry.baseline_wet_kwh_week
      ?? (raw ? 250 * raw.slice(0, WEEK_DAYS * DAY_STEPS).reduce((a, b) => a + b, 0) : null)
      ?? (diurnal ? 250 * WEEK_DAYS * diurnal.reduce((a, b) => a + b, 0) : null);
  }

  function renderComparisonWeek(scope = comparisonScope()) {
    const week = scope.controls.week;
    scope.node("season-label").textContent = WEEK_LABELS[week];
    const scenarios = scope.entries.map(({ data }) => data.weeks[week]);
    if (!scenarios.every((entry) => entry?.arms.baseline?.kpis?.pv_50)) return;

    const pvMarks = [
      { id: "building-pv", name: t("单体光伏自用率", "Building PV self-consumption"), color: "#5a6f72", field: "private_self_consumption", unit: "%" },
      { id: "regional-pv", name: t("区域光伏消纳率", "Regional PV use"), color: "#0b6e72", field: "regional_self_consumption", unit: "%" },
      { id: "added-regional-pv", name: t("新增区域光伏消纳 ΔE_reg", "Added regional PV use ΔE_reg"), color: "#b87a1c", field: "delta_E_reg_mwh", unit: "MWh", axis: "right" },
    ].map(barMark);
    const potentialMarks = [
      { id: "hp-evening", field: "hp_evening_shed_mwh", name: t("热泵晚峰削减（2h 错峰）", "HP evening shed (staggered 2h)"), color: "#40648c", sign: 1 },
      { id: "wet-evening", field: "wet_evening_shed_mwh", name: t("湿家电晚峰削减（强制）", "Wet evening shed (direct)"), color: "#1b8a5a", sign: 1 },
      { id: "hp-daytime", field: "hp_daytime_add_mwh", name: t("热泵日间预热／预冷增载", "HP daytime preheat/precool (+load)"), color: "#c26d2c", sign: -1 },
      { id: "wet-daytime", field: "wet_daytime_add_mwh", name: t("湿家电午间光伏移入", "Wet midday PV shift (+load)"), color: "#5996bc", sign: -1 },
    ].map((mark) => barMark({ ...mark, unit: "MWh", axis: "right" }));
    const drValues = (entry) => potentialMarks.map((mark) => ({
      mark, value: entry.dr_potential?.[mark.field] * mark.sign, unit: mark.unit,
    }));
    const domain = scenarios.flatMap((entry) => {
      const dr = drValues(entry).filter(({ value }) => Number.isFinite(value));
      return [...OVERVIEW_ARMS.map((arm) => entry.arms[arm].kpis.pv_50.delta_E_reg_mwh),
        dr.reduce((sum, { value }) => sum + Math.max(0, value), 0),
        dr.reduce((sum, { value }) => sum + Math.min(0, value), 0)];
    }).filter(Number.isFinite);
    const min = Math.min(0, ...domain);
    const max = niceMax(Math.max(1.15 * Math.max(0, ...domain), -0.68 * min));
    const right = { title: t("光伏增量与 DR (MWh)", "Added PV and DR (MWh)"), color: "#906225", max,
      negativeIntervals: Math.ceil((-min * 1.13) / (max / 4)) };
    const potentialLabel = t(["DR 潜力汇总", "2h 错峰热泵", "＋ 强制湿家电"], ["DR potential", "Staggered 2h HP", "+ Direct wet"]);
    comparisonPair(scope, scope.node("pv"), (panel, { data, short }) => {
      const entry = data.weeks[week];
      const columns = OVERVIEW_ARMS.map((arm) => pvMarks.map((mark, i) => ({
        offset: (i - 1) * 0.23, width: 0.19, labelValues: true,
        marks: [{ mark, value: entry.arms[arm].kpis.pv_50[mark.field] * (mark.unit === "%" ? 100 : 1), unit: mark.unit }],
      })));
      columns.push([{ marks: drValues(entry), width: 0.46, totals: true }]);
      comparisonStackChart(comparisonChartBox(panel), {
        labels: [...comparisonCaseLabels(), potentialLabel], columns,
        left: { title: t("光伏消纳率 (%)", "PV use (%)"), max: 100 }, right,
        title: `${short} · ${t("光伏与 DR 潜力", "PV use and DR potential")}`, divider: 3, height: 325,
      });
    });
    renderLegend(scope.node("pv-legend"), axisQualified([...pvMarks, ...potentialMarks], right));

    const summer = week === "summer";
    const exposure = (kpis) => kpis.comfort.all[summer ? HOT28 : COLD19];
    const comfortTitle = summer ? t("过热 >28°C", "Overheating >28°C") : t("冷暴露 <19°C", "Cold exposure <19°C");
    const conflictTitle = t("意愿／容忍度违背", "Willingness conflicts");
    const wetTitle = t("湿家电移峰占比", "Wet-appliance load shifted");
    const comfortRight = { title: `${comfortTitle} (${comfortUnit()})`, color: "#b54826",
      max: niceMax(Math.max(0, ...scenarios.flatMap(({ arms }) => OVERVIEW_ARMS.map((arm) => exposure(arms[arm].kpis)))) * 1.12, 0.1) };
    const comfortSeries = (baselineWet) => [
      barSeries("conflict", `${conflictTitle} (%)`, "#864a3d", "%", (kpis) => kpis.willingness_violations.share_any_violation * 100),
      barSeries("wet-shift", `${wetTitle} (%)`, "#1b8a5a", "%", (kpis) => baselineWet > 0 ? 100 * kpis.appliances.wet_kwh_shifted / baselineWet : NaN),
      barSeries("exposure", `${comfortTitle} (${comfortUnit()})`, "#b54826", comfortUnit(), exposure, { axis: "right", comfort: true }),
    ];
    comparisonPair(scope, scope.node("comfort"), (panel, { data, short }) => {
      const entry = data.weeks[week];
      drawGroupedMiniBars(comparisonChartBox(panel), {
        W: 560, H: 252, minWidth: 410, cats: OVERVIEW_ARMS.map((arm) => entry.arms[arm].kpis),
        labels: comparisonCaseLabels(), series: comfortSeries(baselineWetKwhWeek(entry)),
        left: { title: t("违背率与湿家电移峰 (%)", "Conflicts & wet load shifted (%)"), max: 100 },
        right: comfortRight, accessibleName: `${short} · ${comfortTitle}`, showLegend: false, tooltipDigits: 2,
        tooltipDetails: ({ appliances }) => [
          [t("累计任务延迟", "Cumulative task delay"),
            `${fmt(locationRatio(appliances.chore_delay_total_task_h, data.meta.weighted_dwellings), 2)} ${t("h/户·周", "h/dw·wk")}`],
          [t("每项移峰任务延迟中位数", "Median delay per shifted task"), `${fmt(appliances.chore_delay_median_h)} h`],
        ],
      });
    });
    renderLegend(scope.node("comfort-legend"), axisQualified(comfortSeries(), comfortRight));
    renderComparisonDiurnal(scope);
  }

  function renderComparisonDiurnal(scope = comparisonScope()) {
    const week = scope.controls.week;
    const baseline = ARM_META.baseline.label;
    const baseLine = profileMark({ id: "baseline", name: baseline, color: "#5a6f72", dash: "5 4" });
    const activeLine = (name, color) => profileMark({ id: STAGGERED, name, color, width: 2.4 });
    const windows = [
      { id: "solar", type: "window", name: t("10–15 时光伏窗", "10–15h solar window"), from: 40, to: 60, fill: "#fdf3dc" },
      { id: "evening", type: "window", name: t("17–22 时晚峰窗", "17–22h evening window"), from: 68, to: 88, fill: "#fae9e1" },
    ];
    const rows = [
      { id: "wet", title: t("湿家电移峰", "Wet-appliance shifting"), unit: "MWₑ", field: "wet_mw",
        lines: [baseLine, activeLine(t("强制湿家电移峰", "Direct wet-appliance shifting"), "#1b8a5a")] },
      { id: "hp", title: t("热泵用电移峰", "Heat pump load shifting"), unit: "MWₑ", field: "hp_elec_mw",
        note: week === "summer" ? t("热泵供暖与制冷用电，本周以制冷为主。", "Heat pump heating and cooling load, mainly cooling this week.")
          : t("热泵供暖与制冷用电，本周以供暖为主。", "Heat pump heating and cooling load, mainly heating this week."),
        lines: [baseLine, activeLine(t("2h 错峰热泵", "Staggered 2h HP"), "#0b6e72")] },
      { id: "temp", title: t("室内均温", "Mean indoor air temperature"), unit: "°C", field: "mean_t_air_hp",
        lines: [
          { ...baseLine, name: t("基准热泵建筑均温", "Baseline HP buildings") },
          activeLine(t("2h 错峰热泵建筑均温", "Staggered 2h HP buildings"), "#0b6e72"),
          profileMark({ id: "dh", name: week === "summer"
            ? t("区域供热建筑均温（无制冷）", "District-heated buildings (no cooling)")
            : t("区域供热建筑均温（2h 错峰）", "District-heated buildings (staggered case)"), color: "#b87a1c" }),
        ] },
    ];
    const root = scope.node("diurnal-rows");
    root.replaceChildren();
    for (const row of rows) {
      const wrapper = document.createElement("div");
      wrapper.className = "comparison-diurnal-row";
      const heading = document.createElement("h3");
      heading.textContent = `${row.title} (${row.unit})`;
      wrapper.appendChild(heading);
      if (row.note) {
        const note = document.createElement("p");
        note.className = "comparison-note";
        note.textContent = row.note;
        wrapper.appendChild(note);
      }
      const pair = document.createElement("div");
      pair.className = "comparison-pair";
      const legend = document.createElement("div");
      legend.className = "legend-row";
      wrapper.append(pair, legend);
      root.appendChild(wrapper);
      const perScenario = new Map(scope.entries.map(({ data, id }) => {
        const arms = data.weeks[week].arms;
        const get = (arm, field) => arms[arm].diurnal_96?.[field] ?? foldDiurnal(arms[arm].timeseries_15min[field]);
        const series = row.lines.map((line) => {
          const arm = line.id === "baseline" ? "baseline" : STAGGERED;
          let data = get(arm, line.id === "dh" ? "mean_t_air_dh" : row.field);
          if (row.id === "hp") {
            const cooling = get(arm, "cool_elec_mw");
            data = data.map((value, i) => Number.isFinite(value) && Number.isFinite(cooling[i]) ? value + cooling[i] : null);
          }
          return { ...line, data };
        });
        return [id, { series, outdoors: get("baseline", "t_out_C") }];
      }));
      const values = [...perScenario.values()].flatMap(({ series }) => series.flatMap((line) => line.data)).filter(Number.isFinite);
      const domain = row.id === "temp" && values.length ? temperatureRange(values) : [0, niceMax(Math.max(0, ...values) * 1.1, 0.1)];
      comparisonPair(scope, pair, (panel, { id, short }) => {
        const { series, outdoors } = perScenario.get(id);
        drawComparisonDiurnal(comparisonChartBox(panel), row, domain, series, outdoors, windows, short);
      });
      renderLegend(legend, [...row.lines, ...windows]);
    }
  }

  function drawComparisonDiurnal(box, row, [min, max], series, outdoors, windows, short) {
    const W = 560, H = 170, L = 45, R = 542, T = 12, B = 143;
    const x = (slot) => L + (R - L) * slot / DAY_STEPS;
    const y = (value) => B - (B - T) * (value - min) / (max - min);
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, role: "img",
      "aria-label": `${short} · ${row.title} (${row.unit})`, "data-diurnal": row.id });
    for (const { id, from, to, fill } of windows) svg.appendChild(svgEl("rect", {
      x: x(from), y: T, width: x(to) - x(from), height: B - T, fill, "data-window": id,
    }));
    for (let i = 0; i <= 4; i++) {
      const value = min + (max - min) * i / 4;
      svg.append(
        svgEl("line", { x1: L, x2: R, y1: y(value), y2: y(value), stroke: i ? "#e5ece9" : "#8da09d" }),
        svgEl("text", { x: L - 7, y: y(value) + 4, "text-anchor": "end", "data-tick": "left" }, fmt(value, max - min < 15 ? 1 : 0)),
      );
    }
    for (let hour = 0; hour <= 24; hour += 4) svg.appendChild(svgEl("text", {
      x: x(hour * 4), y: H - 8, "text-anchor": "middle",
    }, `${String(hour).padStart(2, "0")}:00`));
    for (const line of series) {
      const points = line.data.flatMap((value, i) => Number.isFinite(value) ? [`${x(i)},${y(value)}`] : []);
      svg.appendChild(svgEl("polyline", { points: points.join(" "), fill: "none", ...strokeAttrs(line), "data-series": line.id }));
    }
    const crosshair = svgEl("line", { y1: T, y2: B, stroke: "#5a6f72", "stroke-dasharray": "3 2", opacity: 0 });
    const overlay = svgEl("rect", { x: L, y: T, width: R - L, height: B - T, fill: "transparent", class: "comparison-crosshair" });
    box.replaceChildren(svg);
    const tip = makeTooltip(box);
    overlay.addEventListener("pointermove", (event) => {
      const bounds = svg.getBoundingClientRect();
      const slot = Math.max(0, Math.min(DAY_STEPS - 1, Math.round(((event.clientX - bounds.left) / bounds.width * W - L) / (R - L) * DAY_STEPS)));
      crosshair.setAttribute("x1", x(slot));
      crosshair.setAttribute("x2", x(slot));
      crosshair.setAttribute("opacity", 1);
      const time = `${String(Math.floor(slot / 4)).padStart(2, "0")}:${String((slot % 4) * 15).padStart(2, "0")}`;
      tip.innerHTML = `<div class="tt-title">${t("{0} · 室外 {1}°C", "{0} · Outdoor air {1}°C", time, fmtExact(outdoors[slot]))}</div>` +
        series.map((line) => `<div class="tt-row"><span>${esc(line.name)}</span><strong>${fmtExact(line.data[slot])} ${row.unit}</strong></div>`).join("");
      positionTooltip(box, tip, event.clientX, event.clientY);
    });
    overlay.addEventListener("pointerleave", () => {
      crosshair.setAttribute("opacity", 0);
      tip.hidden = true;
    });
    svg.append(crosshair, overlay);
  }

  function comparisonSpatialSpecs() {
    return {
      winter_peak_shed_kw: { palette: "teal", unit: t("kWₑ/网格", "kWₑ/cell"), label: t("冬季错峰热泵削峰（17–20 时）", "Winter staggered HP shed (17–20h)") },
      summer_peak_shed_kw: { palette: "teal", unit: t("kWₑ/网格", "kWₑ/cell"), label: t("夏季错峰热泵制冷削峰（17–20 时）", "Summer staggered HP cooling shed (17–20h)") },
      wet_shifted_kwh_week: { palette: "teal", unit: t("kWh/周·网格", "kWh/wk·cell"), label: t("湿家电周移峰", "Wet-appliance weekly shift") },
      winter_cold_staggered_kh_per_dw: { palette: "terra", unit: t("K·h/户·周", "K·h/dw·wk"), label: t("冬季错峰冷暴露 <19°C", "Winter staggered cold <19°C") },
      summer_overheat_28_staggered_kh_per_dw: { palette: "terra", unit: t("K·h/户·周", "K·h/dw·wk"), label: t("夏季错峰过热 >28°C", "Summer staggered overheating >28°C") },
      pv_50_annual_mwh: { palette: "amber", unit: t("MWh/年·网格", "MWh/yr·cell"), label: t("屋顶光伏年发电 PV50", "Annual rooftop PV50") },
    };
  }

  function renderComparisonMaps(scope = comparisonScope()) {
    const key = scope.controls.spatial;
    const metric = comparisonSpatialSpecs()[key];
    const spec = { ...metric, get: (grid) => grid[key], fmt: (value) => `${fmt(value, 1)} ${metric.unit}` };
    if (isPortal() && !portal.spatial) return resourceMessage(scope.node("maps"), "spatial");
    const grids = scope.entries.map(({ key, data }) => key ? getSpatialGrids(key) : data.spatial_grids);
    const domain = mapDomain(grids, spec);
    gridColorLegend(scope.node("map-legend"), spec, domain.min, domain.max, domain.capped);
    comparisonPair(scope, scope.node("maps"), (panel, { id, short }) => {
      mountMap(panel, short, key, grids[id === "a" ? 0 : 1], spec, domain);
    });
  }

  function mapDomain(groups, spec) {
    const pooled = groups.flat();
    const values = pooled.map(spec.get).filter(Number.isFinite).sort((a, b) => a - b);
    const min = spec.share ? 0 : Math.min(0, values[0] ?? 0);
    const max = spec.share ? 100 : Math.max(isPortal() ? 0.0001 : 0.01, values[Math.floor(values.length * 0.96)] ?? 0);
    return { min, max, capped: values.at(-1) > max, extent: portal.extent || pooled };
  }

  function mountMap(panel, short, key, grids, spec, domain, sync) {
    const stage = document.createElement("div");
    stage.className = "map-stage comparison-map-stage";
    const canvas = document.createElement("canvas");
    canvas.setAttribute("role", "img");
    canvas.setAttribute("aria-label", `${short} · ${spec.label} (${spec.unit})`);
    canvas.setAttribute("data-map-metric", key);
    canvas.setAttribute("data-domain", `${domain.min},${domain.max}`);
    stage.appendChild(canvas);
    panel.appendChild(stage);
    let geom;
    const draw = () => {
      const options = sync?.options() || {};
      geom = drawGridMap(stage, canvas, grids, spec, { ...domain, ...options });
      if (sync) {
        canvas.dataset.pinned = portal.pinned || "";
        canvas.dataset.hovered = portal.hovered || "";
      }
    };
    draw();
    const tip = makeTooltip(stage);
    canvas.addEventListener("pointermove", (event) => {
      const cell = hitTestGrid(canvas, geom, event);
      sync?.hover(cell);
      if (!cell) { tip.hidden = true; return; }
      tip.innerHTML = `<div class="tt-title">${t("网格 {0}, {1}", "Cell {0}, {1}", cell.grid_x, cell.grid_y)}</div>
        <div class="tt-row"><span>${esc(spec.label)}</span><strong>${Number.isFinite(spec.get(cell)) ? esc(spec.fmt(spec.get(cell))) : "—"}</strong></div>
        <div class="tt-row"><span>${t("建筑", "Buildings")}</span><strong>${fmtInt(cell.n_buildings)}</strong></div>`;
      positionTooltip(stage, tip, event.clientX, event.clientY);
    });
    canvas.addEventListener("pointerleave", () => { tip.hidden = true; sync?.hover(null); });
    if (sync) canvas.addEventListener("click", (event) => {
      const cell = hitTestGrid(canvas, geom, event);
      if (cell) sync.pin(cell);
    });
    return draw;
  }

  const LOCATION_TIERS = ["Urban", "Intermediate", "Rural"];
  const LOCATION_CLASSES = ["SFH", "MFH"];
  const LOCATION_STOCK_FIELDS = [
    "pop_buildings", "pop_dwellings", "pop_hp_buildings", "pop_pv_buildings",
    "n_sampled_buildings", "n_sampled_dwellings", "weighted_dwellings",
  ];
  const LOCATION_OUTCOME_FIELDS = [
    "occupied_cold_dwelling_K_h", "occupied_hot_28_dwelling_K_h", "willingness_violation_dwellings",
    "wet_kwh_shifted", "chore_delay_total_task_h",
  ];
  const locationTierLabel = (tier) => ({
    Urban: t("城市", "Urban"), Intermediate: t("中间地区", "Intermediate"),
    Rural: t("乡村", "Rural"), "Non-urban": t("非城市", "Non-urban"),
  })[tier];
  const locationClassLabel = (kind) => kind === "SFH" ? t("独栋 SFH", "SFH") : t("多户 MFH", "MFH");
  const locationRatio = (numerator, denominator) => denominator > 0 ? numerator / denominator : null;

  function rollupLocation(rows, week) {
    const sum = (records, field) => records.reduce((total, record) => total + record[field], 0);
    const stock = Object.fromEntries(LOCATION_STOCK_FIELDS.map((field) => [field, sum(rows, field)]));
    const dw = stock.weighted_dwellings;
    const exposureKey = week === "summer" ? "occupied_hot_28_dwelling_K_h" : "occupied_cold_dwelling_K_h";
    // Compact overview rows carry only the staggered arm. Detail rows carry all five.
    const available = Object.keys(rows[0]?.weeks[week] || {});
    const arms = Object.fromEntries(available.map((arm) => {
      const records = rows.map((row) => row.weeks[week][arm]);
      const totals = Object.fromEntries(LOCATION_OUTCOME_FIELDS.map((field) => [field, field in records[0] ? sum(records, field) : null]));
      return [arm, {
        exposure: locationRatio(totals[exposureKey], WEEK_DAYS * dw),
        conflicts: locationRatio(totals.willingness_violation_dwellings, dw),
        wetMwh: totals.wet_kwh_shifted == null ? null : totals.wet_kwh_shifted / 1000,
        delay: totals.chore_delay_total_task_h == null ? null : locationRatio(totals.chore_delay_total_task_h, dw),
      }];
    }));
    return { ...stock, arms, thin_support: stock.n_sampled_buildings < 10 };
  }

  function locationGroups(rows, week, binary = false) {
    const tierKeys = binary ? ["Urban", "Non-urban"] : LOCATION_TIERS;
    return tierKeys.map((tier) => {
      const members = rows.filter((row) => tier === "Non-urban" ? row.location_tier !== "Urban" : row.location_tier === tier);
      return {
        tier, label: locationTierLabel(tier), ...rollupLocation(members, week),
        classes: LOCATION_CLASSES.map((kind) => ({
          kind, label: locationClassLabel(kind), ...rollupLocation(members.filter((row) => row.class === kind), week),
        })),
      };
    });
  }

  function locationSampleLabel(row) {
    return row.thin_support
      ? `<span class="thin-support">${t("n={0} 样本较少", "n={0} thin", fmtInt(row.n_sampled_buildings))}</span>`
      : fmtInt(row.n_sampled_buildings);
  }

  function renderComparisonLocation(scope = comparisonScope()) {
    const week = scope.controls.week;
    const summary = new Map(scope.entries.map(({ id, data }) => {
      const rows = data.location_equity;
      if (!rows?.length) return [id, []];
      const winter = locationGroups(rows, "winter");
      const summer = locationGroups(rows, "summer");
      const active = week === "winter" ? winter : week === "summer" ? summer : locationGroups(rows, week);
      const join = (cold, hot, selected) => ({
        ...cold,
        winterExposure: cold.arms[STAGGERED].exposure,
        summerExposure: hot.arms[STAGGERED].exposure,
        conflicts: selected.arms[STAGGERED].conflicts,
      });
      return [id, winter.map((cold) => {
        const hot = summer.find(({ tier }) => tier === cold.tier);
        const selected = active.find(({ tier }) => tier === cold.tier);
        return {
          ...join(cold, hot, selected),
          classes: cold.classes.map((child) => join(child,
            hot.classes.find(({ kind }) => kind === child.kind),
            selected.classes.find(({ kind }) => kind === child.kind))),
        };
      })];
    }));
    const conflictWeek = { winter: t("冬季", "Winter"), spring: t("春季", "Spring"), summer: t("夏季", "Summer") }[week];
    const conflictLabel = t("意愿违背率（{0}，%）", "Willingness conflicts ({0}, %)", conflictWeek);
    const mix = t("建筑构成", "Mix");
    const winterLabel = t("冬 <19°C", "Winter <19°C");
    const summerLabel = t("夏 >28°C", "Summer >28°C");
    const marks = [
      barMark({ id: "sfh", color: "#b0c9c5", name: t("建筑构成 · 独栋 SFH (%)", "Building mix · Single-family (SFH, %)") }),
      barMark({ id: "mfh", color: "#40648c", name: t("建筑构成 · 多户 MFH (%)", "Building mix · Multi-family (MFH, %)") }),
      barMark({ id: "winter-cold", color: "#2c6b8e", name: t("冬季在室冷暴露 <19°C ({0})", "Winter occupied cold exposure <19°C ({0})", comfortUnit()) }),
      barMark({ id: "summer-hot", color: "#c9512b", name: t("夏季在室过热 >28°C ({0})", "Summer occupied overheating >28°C ({0})", comfortUnit()) }),
      barMark({ id: "conflicts", color: "#864a3d", name: conflictLabel }),
    ];
    const allTiers = [...summary.values()].flat();
    const exposureMax = (key) => niceMax(Math.max(0, ...allTiers.map((tier) => tier[key])) * 1.12, 0.1);
    const tracks = [
      { x: 98, title: mix, max: 100, percent: true },
      { x: 214, title: winterLabel, max: exposureMax("winterExposure") },
      { x: 330, title: summerLabel, max: exposureMax("summerExposure") },
      { x: 446, title: t("违背率", "Conflicts"), max: 100, percent: true },
    ];
    renderLegend(scope.node("equity-legend"), marks);
    comparisonPair(scope, scope.node("location"), (panel, { id, short, data }) => {
      const groups = summary.get(id);
      if (!groups.length) return;
      drawLocationStrip(comparisonChartBox(panel), groups, tracks, marks, short);
      const table = document.createElement("div");
      table.className = "table-wrap comparison-location-table";
      const rowHtml = (row, child) => {
        const counts = (kind) => fmtInt(row[kind]);
        return `<tr class="${child ? "location-subrow" : "location-total"}">
          <th scope="row">${esc(row.label)}</th>
          <td>${counts("pop_buildings")} / ${counts("pop_dwellings")}</td>
          <td>${locationSampleLabel(row)}</td>
          <td>${fmtPct(locationRatio(row.pop_hp_buildings, row.pop_buildings))} / ${fmtPct(locationRatio(row.pop_pv_buildings, row.pop_buildings))}</td>
          <td>${fmt(row.winterExposure, 2)}</td><td>${fmt(row.summerExposure, 2)}</td><td>${fmtPct(row.conflicts)}</td>
        </tr>`;
      };
      table.innerHTML = `<table>
        <caption>${esc(t("2h 错峰 · 在室暴露 ({0}) · {1} · 样本 n = {2}", "Staggered 2h · Occupied exposure ({0}) · {1} · Sample n = {2}",
          comfortUnit(), conflictLabel, fmtInt(data.meta.sample_buildings)))}</caption>
        <colgroup>${[94, 120, 58, 98, 84, 88, 78].map((width) => `<col style="width: ${width / 620 * 100}%">`).join("")}</colgroup>
        <thead><tr>
          <th scope="col">${t("地区", "Tier")}</th>
          <th scope="col">${t("栋／户", "Bldg / dw")}</th>
          <th scope="col">${t("样本", "n")}</th>
          <th scope="col">${t("热泵／光伏", "HP / PV")}</th>
          <th scope="col">${esc(winterLabel)}</th>
          <th scope="col">${esc(summerLabel)}</th>
          <th scope="col">${t("违背率", "Conflict")}</th>
        </tr></thead><tbody>${groups.map((group) => rowHtml(group, false) + group.classes.map((row) => rowHtml(row, true)).join("")).join("")}</tbody>
      </table>`;
      panel.appendChild(table);
    });
  }

  function drawLocationStrip(box, groups, tracks, marks, short) {
    const W = 560, H = 164, plotWidth = 100;
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, role: "img",
      "aria-label": `${short} · ${t("城乡建筑与公平性（2h 错峰）", "Urban–rural building stock and equity (staggered 2h)")}`, "data-location-strip": "" });
    for (const { x, title, max, percent } of tracks) svg.append(
      svgEl("text", { x, y: 17, "font-weight": 650, "data-track": "" }, title),
      svgEl("line", { x1: x, x2: x + plotWidth, y1: 138, y2: 138, stroke: "#a6b8b4" }),
      svgEl("text", { x, y: 153, "data-tick": "location" }, "0"),
      svgEl("text", { x: x + plotWidth, y: 153, "text-anchor": "end", "data-tick": "location" },
        percent ? "100%" : fmt(max, max < 1 ? 2 : 1)),
    );
    groups.forEach((group, index) => {
      const y = 37 + index * 34;
      const sfh = locationRatio(group.classes[0].pop_buildings, group.pop_buildings) ?? 0;
      const mfh = locationRatio(group.classes[1].pop_buildings, group.pop_buildings) ?? 0;
      const { winterExposure, summerExposure, conflicts } = group;
      const bars = [
        { x: tracks[0].x, share: sfh, label: fmtPct(sfh) },
        { x: tracks[0].x + sfh * plotWidth, share: mfh, label: fmtPct(mfh) },
        { x: tracks[1].x, share: winterExposure / tracks[1].max, label: fmt(winterExposure, 2) },
        { x: tracks[2].x, share: summerExposure / tracks[2].max, label: fmt(summerExposure, 2) },
        { x: tracks[3].x, share: conflicts, label: fmtPct(conflicts) },
      ];
      svg.appendChild(svgEl("text", { x: 5, y: y + 10, "font-weight": 650 }, group.label));
      const title = (i) => `${group.label} · ${marks[i].name} · ${bars[i].label}`;
      tracks.forEach(({ x }, i) => {
        const backdrop = svgEl("rect", { x, y, width: plotWidth, height: 13, fill: "#edf2ef" });
        backdrop.appendChild(svgEl("title", {}, i === 0 ? `${title(0)} / ${title(1)}` : title(i + 1)));
        svg.appendChild(backdrop);
      });
      bars.forEach(({ x, share }, i) => {
        if (!Number.isFinite(share)) return;
        const mark = marks[i];
        const rect = svgEl("rect", { x, y, width: share * plotWidth, height: 13, fill: mark.fill, "data-series": mark.id });
        rect.appendChild(svgEl("title", {}, title(i)));
        svg.appendChild(rect);
      });
    });
    box.replaceChildren(svg);
  }

  function renderLocationEquity() {
    const rows = activeScenarioData().location_equity || [];
    const week = state.week;
    const groups = rows.length ? locationGroups(rows, week, state.locationRollup === "two") : [];
    const box = $("#chart-equity-bars");
    const table = $("#table-equity");
    if (!groups.length) {
      box.textContent = t("此情景未提供城乡分层数据。", "Urban–rural data are unavailable for this scenario.");
      table.replaceChildren();
      return;
    }
    const threshold = week === "summer" ? ">28°C" : "<19°C";
    const series = ARMS.map((arm) => barSeries(arm, ARM_META[arm].label, ARM_META[arm].color, comfortUnit(),
      (item) => item.arms[arm].exposure, { comfort: true }));
    drawGroupedMiniBars(box, {
      W: 740, H: 260, minWidth: 570, cats: groups, labels: groups.map(({ label }) => [label]), series,
      left: { title: comfortUnit() }, accessibleName: t("城乡在室暴露 {0}", "Urban–rural occupied exposure {0}", threshold),
    });
    const rowHtml = (row, tier, child) => {
      const open = state.expandedLocationTiers.has(tier);
      const selected = row.arms[state.arm];
      const groupAttr = `data-location-parent="${tier}"${open ? "" : " hidden"}`;
      const label = child ? esc(row.label)
        : `<button class="location-toggle" type="button" data-location-toggle="${tier}" aria-expanded="${open}">${esc(row.label)}</button>`;
      return `<tr ${child ? `class="location-subrow" ${groupAttr}` : `class="location-total" data-location-tier="${tier}"`}>
        <th scope="row">${label}</th>
        <td>${fmtInt(row.pop_buildings)}</td><td>${fmtInt(row.pop_dwellings)}</td>
        <td>${locationSampleLabel(row)}</td><td>${fmt(row.weighted_dwellings, 1)}</td>
        ${ARMS.map((arm) => `<td>${fmt(row.arms[arm].exposure, 2)}</td>`).join("")}
        <td>${fmtPct(row.arms.voluntary_dual.conflicts)} / <strong>${fmtPct(selected.conflicts)}</strong></td>
        <td>${fmt(selected.wetMwh, 2)}</td><td>${fmt(selected.delay, 2)}</td>
      </tr>`;
    };
    table.innerHTML = `<table>
      <caption>${esc(t("{0} · 在室暴露 {1}（{2}）", "{0} · Occupied exposure {1} ({2})", WEEK_LABELS[week], threshold, comfortUnit()))}</caption>
      <thead><tr>
        <th scope="col">${t("地区／类型", "Tier / type")}</th>
        <th scope="col">${t("2050 栋数", "2050 buildings")}</th>
        <th scope="col">${t("2050 户数", "2050 dwellings")}</th>
        <th scope="col">${t("样本数", "Sample n")}</th>
        <th scope="col">${isPublic() ? "Weighted dwellings" : t("HT 加权户数", "HT-weighted dwellings")}</th>
        ${ARMS.map((arm) => `<th scope="col">${esc(ARM_META[arm].label)}</th>`).join("")}
        <th scope="col">${t("意愿违背率", "Willingness conflicts")}<br>${t("自愿／选定情景", "Voluntary / selected")}</th>
        <th scope="col">${t("湿家电移峰", "Wet-appliance shift")} (MWh)</th>
        <th scope="col">${t("家务推迟", "Chore delay")} ${t("(h/户·周)", "(h/dw·wk)")}</th>
      </tr></thead><tbody>${groups.map((group) => rowHtml(group, group.tier, false)
        + group.classes.map((row) => rowHtml(row, group.tier, true)).join("")).join("")}</tbody>
    </table>`;
    $$("#table-equity [data-location-toggle]").forEach((button) => button.addEventListener("click", () => {
      const tier = button.dataset.locationToggle;
      const open = !state.expandedLocationTiers.has(tier);
      if (open) state.expandedLocationTiers.add(tier);
      else state.expandedLocationTiers.delete(tier);
      button.setAttribute("aria-expanded", String(open));
      $$(`#table-equity [data-location-parent="${tier}"]`).forEach((row) => { row.hidden = !open; });
    }));
  }

  /* =========================================================================
   * SCENARIO SUMMARY
   * ========================================================================= */
  function renderSummary() {
    const { meta } = activeScenarioData();
    $("#summary-scorecard-stock").textContent = t(
      "Horvitz–Thompson 加权总量（{0} 栋建筑） · 样本数 {1}", "Horvitz–Thompson weighted totals ({0} buildings) · Sample n = {1}",
      fmtInt(meta.population_buildings), fmtInt(meta.sample_buildings),
    );
    const wk = activeScenarioData().weeks[state.week];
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

    const comfort = cur.comfort?.all ?? {};
    const baselineComfort = base.comfort?.all ?? {};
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
            ? `${t("全城最高室温", "Highest indoor temperature")} <strong>${fmt(comfort.maximum_t_air_C, 1)}°C</strong>${t("（基准 {0}°C）", " (baseline {0}°C)", fmt(baselineComfort.maximum_t_air_C, 1))}`
            : `${t("全城最低室温", "Lowest indoor temperature")} <strong>${fmt(comfort.minimum_t_air_C, 1)}°C</strong>${t("（基准 {0}°C）", " (baseline {0}°C)", fmt(baselineComfort.minimum_t_air_C, 1))}<br>${t("在室均温 {0}°C", "Mean while occupied {0}°C", fmt(comfort.occupied_mean_t_air_C, 2))}`
        }</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">${t("居民意愿违背率 &amp; 湿家电转移", "Willingness conflicts &amp; wet appliances")}</div>
        <div class="kpi-val">${fmtPct(viol, 1)}<small>${t("住户", "dwellings")}</small></div>
        <div class="kpi-sub">${t("湿家电转移", "Wet-appliance energy shifted")} <strong>${fmt(cur.appliances.wet_kwh_shifted / 1000, 1)} MWh</strong>${t("（中位推迟 {0} h）", " (median delay {0} h)", fmt(cur.appliances.chore_delay_median_h, 2))}<br>${t("P90 推迟 {0} h · 任务数 {1}", "P90 delay {0} h · {1} cycles", fmt(cur.appliances.chore_delay_p90_h, 1), fmtInt(cur.appliances.moved_tasks))}</div>
      </div>
    `;

    renderSummaryTradeoff();
    renderSummarySensitivity();
    renderSummaryScorecard();
  }

  const COLD19 = "occupied_cold_dwelling_K_h_per_dwelling_day";
  const powerTitle = () => t("功率 (MWₑ)", "Power (MWₑ)");
  const energyTitle = () => t("电量 (MWh)", "Energy (MWh)");
  const coldTitle = () => t("冷暴露 (K·h/户·日)", "Cold exposure (K·h/dw·d)");
  const toUnits = (value, factor) => Number.isFinite(value) ? value * factor : NaN;
  const barSeries = (id, name, color, unit, get, { axis = "left", comfort = false } = {}) =>
    barMark({ id, name, color, unit, get, axis, comfort, format: (v) => fmt(v, comfort ? 2 : 1) });

  function renderSummaryTradeoff() {
    const box = $("#chart-overview-tradeoff");
    const mode = state.tradeoffMode;
    const summer = state.week === "summer";
    const kpis = (week, arm) => activeScenarioData().weeks[week].arms[arm].kpis;
    const power = (id, name, color, field) =>
      barSeries(id, name, color, "MWₑ", (arm, week) => kpis(week, arm).HeatPump[field]);
    const pvShare = (id, name, color, field) =>
      barSeries(id, name, color, "%", (arm, week) => toUnits(kpis(week, arm).pv_50[field], 100));
    const exposureName = summer ? t("过热 >28°C", "Overheating >28°C") : t("冷暴露 <19°C", "Cold exposure <19°C");
    const conflictName = t("意愿/容忍度违背率", "Willingness / tolerance conflicts");

    let series, left, right;
    if (mode === "grid") {
      left = { title: powerTitle() };
      series = [
        power("evPk", t("晚高峰热泵峰值 (17–22h)", "Heat pump evening peak (17–22h)"), "#0b6e72", "evening_peak_mw_e"),
        power("rstPk", t("重启窗口峰值", "Peak at restart"), "#b87a1c", "restart_peak_mw_e"),
        power("ramp", t("最大 15min 爬坡冲击", "Largest 15-minute ramp"), "#b54826", "restart_max_15min_ramp_mw_e"),
      ];
    } else if (mode === "pv") {
      left = { title: t("光伏消纳率 (%)", "PV share (%)"), max: 100 };
      right = { title: t("新增消纳 ΔE (MWh)", "Added PV ΔE (MWh)"), color: "#b87a1c" };
      series = [
        pvShare("privSc", t("单体光伏自用率", "Building PV self-consumption"), "#5a6f72", "private_self_consumption"),
        pvShare("regSc", t("区域光伏消纳率", "Regional PV use"), "#0b6e72", "regional_self_consumption"),
        barSeries("dE", t("区域新增消纳 ΔE", "Added regional PV use ΔE"), right.color, "MWh",
          (arm, week) => kpis(week, arm).pv_50.delta_E_reg_mwh, { axis: "right" }),
      ];
    } else {
      left = { title: `${conflictName} (%)`, max: 100 };
      right = { title: summer ? `${exposureName} (${comfortUnit()})` : coldTitle(), color: "#b54826" };
      series = [
        barSeries("viol", conflictName, "#864a3d", "%", (arm, week) =>
          toUnits(kpis(week, arm).willingness_violations.share_any_violation, 100)),
        barSeries("comf", exposureName, right.color, comfortUnit(), (arm, week) =>
          kpis(week, arm).comfort?.all?.[week === "summer" ? HOT28 : COLD19], { axis: "right", comfort: true }),
      ];
    }
    const labels = [
      t(["基准", "无干预"], ["Baseline", "(No DR)"]),
      t(["自愿双窗口"], ["Voluntary DR"]),
      t(["直控 2h", "同步"], ["Direct 2h", "(Sync)"]),
      t(["直控 2h", "错峰"], ["Direct 2h", "(Staggered)"]),
      t(["直控 5h", "停机"], ["Direct 5h", "Stop"]),
    ];
    drawGroupedMiniBars(box, {
      W: 680, H: 304, minWidth: 600, cats: ARMS, labels, series, left, right,
      accessibleName: `${left.title}${right ? ` / ${right.title}` : ""}`,
      domainValues: (s) => Object.keys(activeScenarioData().weeks).flatMap((week) => ARMS.map((arm) => s.get(arm, week))),
      frameValue: (s, arm) => s.get(arm, state.week),
      selected: state.arm,
      select: (arm) => {
        state.arm = arm;
        $("#ctrl-arm").value = arm;
        renderOverview();
      },
    });
    if (mode === "social") {
      const note = document.createElement("p");
      note.className = "sub tradeoff-note";
      note.textContent = t("各机制的湿家电移峰电量（MWh）见下方对比表。", "The scorecard below gives wet-appliance energy shifted in MWh for every case.");
      box.appendChild(note);
    }
  }

  function renderSummarySensitivity() {
    const box = $("#chart-overview-sensitivity");
    const sum = $("#sens-summary");
    const sens = activeScenarioData().sensitivities;
    const size = { W: 540, H: 288, minWidth: 480 };

    if (state.sensMode === "alpha") {
      const cats = ["0.0", "0.25", "1.0"];
      const labels = [t(["α = 0.0", "纯气候补偿"], ["α = 0.0", "(open-loop)"]),
        t(["α = 0.25", "主基准"], ["α = 0.25", "(baseline)"]), t(["α = 1.0", "全温控阀"], ["α = 1.0", "(full TRV)"])];
      const cold = (alpha, arm) => sens.alpha_winter[alpha][arm].comfort.all?.[COLD19];
      const restart = (alpha) => sens.alpha_winter[alpha].direct_5h.HeatPump.restart_peak_mw_e;
      const right = { title: t("5h 重启峰值 (MWₑ)", "5h restart peak (MWₑ)"), color: "#0b6e72" };
      const series = [
        barSeries("5h-cold", t("5h 停机冷暴露", "5h stop cold exposure"), "#b54826", comfortUnit(), (a) => cold(a, "direct_5h"), { comfort: true }),
        barSeries("2h-cold", t("2h 错峰冷暴露", "Staggered 2h cold exposure"), "#b87a1c", comfortUnit(), (a) => cold(a, "direct_2h_staggered"), { comfort: true }),
        barSeries("restart", t("5h 重启峰值", "5h restart peak"), right.color, "MWₑ", restart, { axis: "right" }),
      ];
      drawGroupedMiniBars(box, { ...size, cats, labels, series, left: { title: coldTitle() }, right,
        accessibleName: t("温控反馈 α", "Room feedback α") });
      sum.textContent = t(
        "室温反馈 α 从 0 提高至 0.25 和 1.0 时，5h 停机冷暴露从 {0} 降至 {1} 和 {2} {3}，22:00 重启峰值从 {4} 升至 {5} MWₑ。",
        "As α rises from 0 to 0.25 and 1.0, cold exposure after a 5h stop falls from {0} to {1} and {2} {3}. The 22:00 restart peak rises from {4} to {5} MWₑ.",
        ...cats.map((a) => fmt(cold(a, "direct_5h"), 2)), comfortUnit(), fmt(restart("0.0"), 1), fmt(restart("1.0"), 1));
    } else {
      const ws = sens.weekend_spring;
      const cats = ["voluntary_dual", "direct_2h_staggered"];
      const labels = [t(["自愿双窗口"], ["Voluntary DR"]), t(["直接控制 2h 错峰"], ["Direct 2h (Staggered)"])];
      const series = [
        barSeries("without", t("关闭周末在家 · 日间湿家电转移", "Without weekend correction · daytime shifting"), "#5a6f72", "MWh",
          (c) => toUnits(ws.false[c].appliances.daytime_pv_wet_kwh_shifted, 0.001)),
        barSeries("with", t("开启周末在家 · 日间湿家电转移", "With weekend correction · daytime shifting"), "#0b6e72", "MWh",
          (c) => toUnits(ws.true[c].appliances.daytime_pv_wet_kwh_shifted, 0.001)),
        barSeries("gain", t("区域光伏新增吸收", "Added regional PV use"), "#b87a1c", "MWh",
          (c) => toUnits(ws.true[c].appliances.daytime_regional_wet_pv_gain_kwh, 0.001)),
      ];
      drawGroupedMiniBars(box, { ...size, cats, labels, series, left: { title: energyTitle() },
        accessibleName: t("周末在家情景", "Weekend daytime presence") });
      const d = ws.enabled_minus_disabled.direct_2h_staggered;
      sum.textContent = t(
        "春季校正周末白日在家后，直控日间湿家电转移增加 {0} MWh，区域光伏消纳增加 {1} MWh，单体光伏自用增加 {2} MWh。",
        "With the spring weekend correction, direct control shifts {0} MWh more wet-appliance load during the day. Regional PV use rises by {1} MWh and building self-consumption by {2} MWh.",
        fmtSign(d.daytime_pv_wet_kwh_shifted / 1000, 2), fmtSign(d.daytime_regional_wet_pv_gain_kwh / 1000, 2),
        fmtSign(d.daytime_private_wet_pv_gain_kwh / 1000, 2));
    }
  }

  function drawAxisTitle(svg, x, y, title, side, fill = "#5a6f72") {
    const angle = side === "left" ? -90 : 90;
    svg.appendChild(svgEl("text", {
      x, y, fill, transform: `rotate(${angle} ${x} ${y})`, "text-anchor": "middle",
      class: "axis-title", "data-axis": side,
    }, title));
  }

  function drawBarAxes(svg, W, H, M, left, right) {
    const bottom = H - M.b;
    const end = W - M.r;
    const extra = right?.negativeIntervals ?? 0;
    const interval = (bottom - M.t) / (4 + extra);
    const zero = M.t + 4 * interval;
    const colors = { left: "#5a6f72", right: right?.color };
    for (let i = -extra; i <= 4; i++) {
      const y = zero - i * interval;
      svg.appendChild(svgEl("line", {
        x1: M.l, x2: end, y1: y, y2: y, stroke: i === 0 ? "#8da09d" : "#e5ece9",
      }));
      const tick = (axis, side) => {
        const onLeft = side === "left";
        const value = i === 0 ? 0 : i * axis.max / 4;
        svg.appendChild(svgEl("text", {
          x: onLeft ? M.l - 8 : end + 8, y: y + 4, fill: colors[side], "data-tick": side,
          "text-anchor": onLeft ? "end" : "start",
        }, value.toLocaleString("en-US", { maximumFractionDigits: 8 })));
      };
      if (i >= 0) tick(left, "left");
      if (right) tick(right, "right");
    }
    const middle = (M.t + bottom) / 2;
    drawAxisTitle(svg, 15, middle, left.title, "left");
    if (right) {
      svg.appendChild(svgEl("line", { x1: end, x2: end, y1: M.t, y2: bottom, stroke: right.color }));
      drawAxisTitle(svg, W - 15, middle, right.title, "right", right.color);
    }
    return {
      zero, left: (value) => zero - value * (4 * interval) / left.max,
      right: right && ((value) => zero - value * (4 * interval) / right.max),
    };
  }

  function axisQualified(series, right) {
    return right ? series.map((s) => ({
      ...s, name: s.name + (s.axis === "right" ? t(" (右轴)", " (Right axis)") : t(" (左轴)", " (Left axis)")),
    })) : series;
  }

  function placeBarLabels(svg, labels, W, H) {
    const placed = [];
    const overlaps = (a, b) => a.x < b.x + b.width + 2 && a.x + a.width + 2 > b.x
      && a.y < b.y + b.height && a.y + a.height > b.y;
    for (const { x, tipY, negative, text } of labels) {
      const y = tipY + (negative ? 13 : -5);
      const label = svgEl("text", { x, y, class: "bar-value", "text-anchor": "middle" }, text);
      svg.appendChild(label);
      let bounds = label.getBBox?.();
      if (!bounds || !bounds.width) {
        const width = text.length * 7;
        bounds = { x: x - width / 2, y: y - 10, width, height: 12 };
      }
      for (const offset of [0, negative ? 14 : -14]) {
        const candidate = { x: bounds.x, y: bounds.y + offset, width: bounds.width, height: bounds.height };
        if (candidate.x >= 0 && candidate.x + candidate.width <= W && candidate.y >= 0
          && candidate.y + candidate.height <= H && !placed.some((other) => overlaps(candidate, other))) {
          label.setAttribute("y", y + offset);
          placed.push(candidate);
          break;
        }
        if (offset) label.setAttribute("visibility", "hidden");
      }
    }
  }

  function drawGroupedMiniBars(box, {
    W, H, minWidth, cats, labels, series, left, right, accessibleName,
    frameValue = (item, cat) => item.get(cat), domainValues = (item) => cats.map((cat) => item.get(cat)),
    selected, select, showLegend = true, tooltipDetails = () => [], tooltipDigits = 15,
  }) {
    const M = { t: 26, b: 54, l: 66, r: right ? 66 : 18 };
    const groupWidth = (W - M.l - M.r) / cats.length;
    const plotHeight = H - M.t - M.b;
    const groups = cats.map((cat, i) => ({ cat, label: labels[i], x: M.l + groupWidth * i }));
    const values = (side) => series.filter((s) => s.axis === side).flatMap(domainValues).filter(Number.isFinite);
    left = { ...left, max: left.max ?? niceMax(Math.max(0, ...values("left")) * 1.10, 0.1) };
    if (right) {
      const rightValues = values("right");
      const min = Math.min(0, ...rightValues);
      const max = right.max ?? niceMax((Math.max(0, ...rightValues) || -min) * 1.10, 0.1);
      right = { ...right, max, negativeIntervals: right.negativeIntervals ?? Math.ceil(-min / (max / 4)) };
    }

    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, role: "group", "aria-label": accessibleName });
    svg.style.minWidth = `${minWidth}px`;
    const scroller = document.createElement("div");
    scroller.className = "chart-plot-scroll";
    scroller.appendChild(svg);
    box.replaceChildren(scroller);
    if (showLegend) {
      const legend = document.createElement("div");
      legend.className = "legend-row";
      box.appendChild(legend);
      renderLegend(legend, axisQualified(series, right));
    }
    const tip = makeTooltip(box);
    for (const { cat, x } of groups) {
      if (cat === selected) svg.appendChild(svgEl("rect", {
        x: x + 5, y: M.t, width: groupWidth - 10, height: plotHeight, rx: 6, fill: "#e4f2f2",
        stroke: "#0b6e72", "stroke-width": 1.2, "data-selected": cat,
      }));
    }
    const scales = drawBarAxes(svg, W, H, M, left, right);
    const barWidth = Math.min(26, (groupWidth - 20) / series.length);
    const valueLabels = [];
    for (const { cat, label, x } of groups) {
      const cx = x + groupWidth / 2;
      const title = label.join(" ");
      const group = svgEl("g", { class: select ? "bar-group selectable" : "bar-group", tabindex: 0,
        role: select ? "button" : "group", "aria-label": title,
        ...(select ? { "aria-pressed": String(cat === selected), "data-arm": cat } : {}) });
      group.appendChild(svgEl("rect", { x, y: M.t, width: groupWidth, height: plotHeight, fill: "transparent" }));
      const spokenValues = [];
      const rows = series.map((s, i) => {
        const value = frameValue(s, cat);
        const finite = Number.isFinite(value);
        if (finite) {
          const bx = cx - (series.length * (barWidth + 4) - 4) / 2 + i * (barWidth + 4);
          const y = scales[s.axis](value);
          group.appendChild(svgEl("rect", {
            x: bx, y: Math.min(y, scales.zero), width: barWidth, height: Math.abs(y - scales.zero),
            fill: s.fill, "data-series": s.id,
          }));
          valueLabels.push({ x: bx + barWidth / 2, tipY: y, negative: value < 0,
            text: s.comfort && value > 0 && value < 0.005 ? "<0.01" : s.format(value) });
        }
        const exact = finite ? `${value.toLocaleString("en-US", { maximumFractionDigits: tooltipDigits, minimumFractionDigits: s.comfort ? 2 : 0 })}${s.unit === "%" ? "" : " "}${s.unit}` : "—";
        spokenValues.push(`${s.name} ${exact}`);
        return `<div class="tt-row"><span><i class="tt-dot" style="background:${s.fill}"></i>${esc(s.name)}</span><strong>${esc(exact)}</strong></div>`;
      });
      for (const [name, value] of tooltipDetails(cat)) {
        spokenValues.push(`${name} ${value}`);
        rows.push(`<div class="tt-row"><span>${esc(name)}</span><strong>${esc(value)}</strong></div>`);
      }
      group.setAttribute("aria-label", [title, ...spokenValues].join(". "));
      label.forEach((line, i) => group.appendChild(svgEl("text", {
        x: cx, y: H - 30 + i * 15, "text-anchor": "middle", fill: "#3a5153", "font-weight": 650, class: "bar-category",
      }, line)));
      const show = (mark) => {
        const bounds = mark.getBoundingClientRect();
        const visible = scroller.getBoundingClientRect();
        const anchorX = Math.max(visible.left, Math.min(visible.left + visible.width, bounds.left + bounds.width / 2));
        tip.innerHTML = `<div class="tt-title">${esc(title)}</div>${rows.join("")}`;
        positionTooltip(box, tip, anchorX, bounds.top);
      };
      group.addEventListener("pointermove", (event) => show(event.target));
      group.addEventListener("focus", () => show(group));
      group.addEventListener("pointerleave", () => { if (document.activeElement !== group) tip.hidden = true; });
      group.addEventListener("blur", () => { tip.hidden = true; });
      if (select) {
        group.addEventListener("click", () => select(cat));
        group.addEventListener("keydown", (event) => {
          if (event.key !== "Enter" && event.key !== " ") return;
          event.preventDefault();
          select(cat);
          box.querySelector(`[data-arm="${cat}"]`)?.focus();
        });
      }
      svg.appendChild(group);
    }
    scroller.addEventListener("scroll", () => { tip.hidden = true; });
    placeBarLabels(svg, valueLabels, W, H - 46);
  }

  function renderSummaryScorecard() {
    const wk = activeScenarioData().weeks[state.week];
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
          <td>${fmt(k.comfort?.all?.[COLD19], 2)}</td>
          <td><strong>${fmt(k.comfort?.all?.[HOT28], 2)}</strong></td>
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
   * SPATIAL MAP: LAUSANNE 250M SPATIAL HEATMAP
   * ========================================================================= */
  function spatialSpec(label, field, unit, palette, digits = 1, scale = 1) {
    return {
      label, unit, share: unit === "%",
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
    summer_peak_shed_kw: spatialSpec(t("夏季错峰热泵制冷削峰 · 17–20h 均值", "Summer staggered HP cooling shed · 17–20h mean"),
      "summer_peak_shed_kw", t("kWₑ/网格", "kWₑ/grid"), "teal"),
    winter_hp_shed_5h_kw: spatialSpec(t("冬季 5h 热泵削峰 · 17–22h", "Winter 5h HP shed · 17–22h"), "winter_hp_shed_5h_kw", "kWₑ", "teal"),
    wet_evening_shed_kw: spatialSpec(t("湿家电直控晚峰削减 · 17–22h", "Direct wet-appliance evening shed · 17–22h"), "wet_evening_shed_kw", "kWₑ", "teal", 2),
    wet_shifted_kwh_week: spatialSpec(t("湿家电直控周移峰电量", "Weekly wet-appliance energy shifted · direct"), "wet_shifted_kwh_week", t("kWh/周", "kWh/week"), "teal"),
    winter_cold_kh_per_dw_day: spatialSpec(t("冬季 5h 在室冷暴露 <19°C", "Winter 5h occupied cold exposure <19°C"), "winter_cold_kh_per_dw", comfortUnit(), "terra", 2, 1 / WEEK_DAYS),
    summer_overheat_28_kh_per_dw_day: spatialSpec(t("夏季基准在室过热 >28°C", "Summer baseline occupied overheating >28°C"), "summer_overheat_28_kh_per_dw", comfortUnit(), "terra", 2, 1 / WEEK_DAYS),
    summer_overheat_28_staggered_kh_per_dw_day: spatialSpec(t("夏季错峰在室过热 >28°C", "Summer staggered overheating >28°C"),
      "summer_overheat_28_staggered_kh_per_dw", comfortUnit(), "terra", 2, 1 / WEEK_DAYS),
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

  function contextOptions() {
    return ["1pct_routine", "1pct_wfh", "2pct_routine", "2pct_wfh"].map((key) => {
      const high = key.startsWith("2");
      const occupancy = key.endsWith("wfh") ? occupancyLabel(true) : t("常规作息", "Routine");
      if (isPublic()) return [key, `${growthLabel(high)} · ${occupancy}`];
      return [key, `${growthLabel(high)} · ${occupancy} (${high ? "CH2025 GWL 2.5" : "TMYx"})`];
    });
  }

  function techPairs() {
    const labels = new Map(contextOptions());
    return portal.contexts.map((key) => {
      const [growth, occupancy] = key.split("_");
      return { label: labels.get(key), ids: ["te", "m1m2m3"].map((tech) => `${growth}_${tech}_${occupancy}`) };
    });
  }

  function techMapSpecs() {
    const specs = spatialSpecs();
    const share = (field, label, palette) => spatialSpec(label, field, "%", palette, 1, 100);
    const layers = {
      hp_share: share("hp_share", t("热泵普及率", "HP adoption share"), "teal"),
      pv_share: share("pv_share", t("光伏普及率", "PV adoption share"), "amber"),
      renovated_share: share("renovated_share", t("改造率", "Renovation share"), "teal"),
      dh_share: specs.dh_share,
    };
    const metrics = comparisonSpatialSpecs();
    for (const key of ["pv_50_annual_mwh", "winter_peak_shed_kw", "summer_peak_shed_kw", "wet_shifted_kwh_week"]) {
      const { label, unit, palette } = metrics[key];
      layers[key] = spatialSpec(label, key, unit, palette);
    }
    return layers;
  }

  function renderTechnology() {
    const pairs = techPairs();
    const marks = [barMark({ id: "te", name: techLabel(true), color: "#66788b" }),
      barMark({ id: "m1m2m3", name: techLabel(false), color: "#0b6e72" })];
    renderLegend($("#tech-legend"), marks);
    const labels = t([["热泵", "普及率"], ["光伏", "普及率"], ["改造率", "LR+HR"], ["区域", "自给率"],
      ["总用电量"], ["PV50", "发电量"], ["区域光伏", "消纳量"]],
    [["HP", "adoption"], ["PV", "adoption"], ["Renovation", isPublic() ? "Light + Heavy" : "LR+HR"], ["Regional", "self-suff."],
      ["Gross", "electricity"], ["PV50", "generation"], ["Regional PV", "absorption"]]);
    const values = (id) => {
      const { kpis: k, summary } = state.core.scenarios[id];
      const total = summary.annual_baseline.total;
      return [100 * k.hp_adoption_share, 100 * k.pv_adoption_share, 100 * k.renovated_share,
        100 * k.regional_self_sufficiency, total.total_electric_mwh_e / 1000,
        total.pv_50.generation_mwh / 1000, total.pv_50.regional_absorption_mwh / 1000];
    };
    const max = niceMax(1.1 * Math.max(...pairs.flatMap(({ ids }) => ids.flatMap((id) => values(id).slice(4)))));
    const target = $("#tech-bars");
    target.replaceChildren();
    for (const { ids, label } of pairs) {
      const column = element("div", "comparison-panel");
      column.dataset.scenarios = ids.join(" ");
      column.appendChild(element("h3", "comparison-column-label", label));
      target.appendChild(column);
      const series = ids.map(values);
      const columns = labels.map((_, i) => marks.map((mark, j) => ({
        width: 0.34, offset: j ? 0.215 : -0.215, labelValues: true,
        marks: [{ mark: { ...mark, axis: i < 4 ? "left" : "right" }, value: series[j][i], unit: i < 4 ? "%" : "GWhₑ/yr" }],
      })));
      comparisonStackChart(comparisonChartBox(column), { labels, columns, title: label, divider: 4,
        width: 650, height: 280, labelFormat: (value) => fmt(value, 1),
        left: { max: 100, title: "%" }, right: { max, title: "GWhₑ/yr", color: "#906225" } });
    }
    const pills = $("#tech-metrics");
    pills.replaceChildren();
    for (const [key, spec] of Object.entries(techMapSpecs())) {
      const button = element("button", "seg-btn", `${spec.label} (${spec.unit})`);
      button.type = "button";
      button.dataset.value = key;
      button.addEventListener("click", () => { portal.techMetric = key; renderTechMaps(); });
      pills.appendChild(button);
    }
    renderTechMaps();
  }

  function renderTechMaps() {
    const key = portal.techMetric;
    for (const button of $("#tech-metrics").children) {
      const active = button.dataset.value === key;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    }
    const target = $("#tech-maps");
    if (!portal.spatial) return resourceMessage(target, "spatial");
    const spec = techMapSpecs()[key];
    const pairs = techPairs();
    const domain = mapDomain(pairs.flatMap(({ ids }) => ids.map(getSpatialGrids)), spec);
    gridColorLegend("#tech-map-legend", spec, domain.min, domain.max, domain.capped);
    target.replaceChildren();
    for (const { ids, label } of pairs) {
      const column = element("div", "comparison-panel");
      target.appendChild(column);
      ids.forEach((id, j) => {
        const title = `${techLabel(!j)} · ${label}`;
        const panel = element("div", "tech-map");
        panel.dataset.scenario = id;
        column.appendChild(panel);
        panel.appendChild(element("h3", "comparison-column-label", title));
        mountMap(panel, title, key, getSpatialGrids(id), spec, domain);
      });
    }
  }

  function renderDualSpatial() {
    const key = state.spatialLayer, spec = spatialSpecs()[key];
    if (spec.share) spec.fmt = (v) => `${fmt(v, 2)}%`;
    const sides = portal.mapPair.map((id, index) => {
      const grids = getSpatialGrids(id);
      const inspected = new Set(state.core.scenarios[id].inspector_egids);
      const links = (cell) => cell?.sampled_egids.filter((egid) => inspected.has(egid)) || [];
      return { id, grids, links, name: index ? "B" : "A", cells: new Map(grids.map((g) => [cellKey(g), g])) };
    });
    portal.hovered = null;
    if (!portal.pinned) {
      const first = sides[0];
      const preferred = first.grids.filter((cell) => first.links(cell).length)
        .sort((a, b) => b.n_dwellings - a.n_dwellings)[0];
      portal.pinned = cellKey(preferred || first.grids[0]);
    }
    const domain = mapDomain(sides.map((s) => s.grids), spec);
    gridColorLegend("#dual-legend", spec, domain.min, domain.max, domain.capped);
    const lookup = (key) => sides[0].cells.get(key) || sides[1].cells.get(key);
    const redraw = () => sides.forEach((side) => side.draw());
    const hover = (cell) => {
      const next = cell && cellKey(cell);
      if (portal.hovered === next) return;
      portal.hovered = next;
      redraw();
    };
    const pin = (cell) => {
      portal.pinned = cellKey(cell);
      redraw();
      renderDualCell(sides, spec);
    };
    for (const side of sides) {
      const panel = $(`#spatial-${side.name.toLowerCase()}`);
      const title = `${side.name} · ${scenarioLabel(side.id)}`;
      panel.replaceChildren(element("h3", "comparison-column-label", title));
      side.draw = mountMap(panel, title, key, side.grids, spec, domain, {
        hover, pin, options: () => ({
          showBoundaries: state.spatialShowBoundaries, pinned: lookup(portal.pinned), hovered: lookup(portal.hovered),
          highlight: state.spatialHighlightInsp ? (cell) => side.links(cell).length > 0 : null,
        }),
      });
    }
    renderDualCell(sides, spec);
  }

  function renderDualCell(sides, spec) {
    const target = $("#dual-cell");
    target.dataset.cell = portal.pinned;
    const cells = sides.map((side) => side.cells.get(portal.pinned));
    const values = cells.map((cell) => cell ? spec.get(cell) : null);
    const delta = values.every(Number.isFinite) ? values[1] - values[0] : null;
    const diff = delta === null ? "—" : `${fmtSign(delta, 2)} ${spec.share ? t("百分点", "pp") : spec.unit}`;
    const rows = [
      [t("建筑", "Buildings"), (g) => fmtInt(g.n_buildings)], [t("住户", "Dwellings"), (g) => fmtInt(g.n_dwellings)],
      [t("热泵", "HP"), (g) => fmtPct(g.hp_share)], [t("光伏", "PV"), (g) => fmtPct(g.pv_share)],
      [t("区域供热", "DH"), (g) => fmtPct(g.dh_share)], [t("改造", "Renovation"), (g) => fmtPct(g.renovated_share)],
      [t("抽样", "Sampled"), (g) => fmtInt(g.sampled_egids.length)],
      [t("回退插补", "Fallback"), (g) => fmtInt(g.n_fallback_imputed)],
    ];
    target.innerHTML = `<h3>${t("网格", "Cell")} · ${esc(portal.pinned)}</h3>
      <p>${esc(spec.label)}</p>
      <dl>${values.map((v, i) => `<div><dt>${sides[i].name}</dt><dd>${cells[i] ? spec.fmt(v) : t("— 此情景无建筑", "— No stock in this scenario")}</dd></div>`).join("")}
      <div><dt>Δ (B − A)</dt><dd>${diff}</dd></div></dl>
      <table><thead><tr><th>${t("存量", "Stock")}</th><th>A</th><th>B</th></tr></thead><tbody>
      ${rows.map(([label, get]) => `<tr><th scope="row">${label}</th>${cells.map((cell) => `<td>${cell ? get(cell) : "—"}</td>`).join("")}</tr>`).join("")}
      </tbody></table><h4>${t("深度检验建筑", "Deep-inspected buildings")}</h4>`;
    sides.forEach((side, i) => {
      const ids = side.links(cells[i]);
      const row = element("div", "cell-links");
      row.appendChild(element("strong", "", side.name + (ids.length ? "" : "  —")));
      for (const egid of ids) {
        const button = element("button", "tag tag-insp", egid);
        button.type = "button";
        button.dataset.egid = egid;
        button.dataset.scenario = side.id;
        button.addEventListener("click", () => { selectScenario(side.id); jumpToInspector(egid); });
        row.appendChild(button);
      }
      target.appendChild(row);
    });
  }

  let spatialWired = false;

  function renderSpatial() {
    if (isPortal()) return renderDualSpatial();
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
      const preferred = activeScenarioData().spatial_grids
        .filter((g) => g.sampled_egids.some((id) => state.inspectorSet.has(id)))
        .sort((a, b) => b.n_dwellings - a.n_dwellings)[0] || activeScenarioData().spatial_grids[0];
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
    min = 0, max, showBoundaries = true, pinned, hovered, highlight, extent = grids,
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
    for (const g of extent) {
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
    const legend = typeof id === "string" ? $(id) : id;
    legend.innerHTML = `
      <span>${min === 0 ? "0" : esc(spec.fmt(min))}</span>
      <span class="legend-bar" style="background:linear-gradient(90deg, ${grad})"></span>
      <span>${esc(spec.fmt(max))}${capped ? " (P96+)" : ""}</span>
    `;
  }

  function drawSpatialCanvas() {
    const grids = activeScenarioData().spatial_grids;
    const spec = spatialSpecs()[state.spatialLayer];
    const values = grids.map(spec.get).filter(Number.isFinite);
    const sorted = values.slice().sort((a, b) => a - b);
    const p96 = sorted[Math.floor(sorted.length * 0.96)] ?? 1;
    const share = state.spatialLayer.endsWith("_share");
    const min = share ? 0 : Math.min(0, sorted[0] ?? 0);
    const max = share ? 100 : Math.max(p96, 1e-4);
    state.spatialCellsGeom = drawGridMap($("#spatial-map-stage"), $("#spatial-canvas"), grids, spec, {
      min, max, showBoundaries: state.spatialShowBoundaries, pinned: state.pinnedGrid, hovered: state.hoveredGrid,
      highlight: state.spatialHighlightInsp ? (g) => g.sampled_egids.some((id) => state.inspectorSet.has(id)) : null,
    });
    gridColorLegend("#spatial-legend", spec, min, max, !share);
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
            ${hasDeep ? `<button class="btn-jump" data-egid="${esc(b.egid)}">${t("深度检验 →", "Inspect building →")}</button>` : `<span class="tag tag-other">${t("在抽样建筑表中", "In the sampled building table")}</span>`}
          </div>
        `;
      }).join("");
    } else {
      // Nearest 3 inspector buildings
      const nearest = activeScenarioData().inspector_index
        .map((item) => {
          const b = state.buildingsByEgid.get(item.egid);
          const dist = Math.hypot((b.lat - g.lat) * 111100, (b.lon - g.lon) * 76400);
          return { b, dist };
        })
        .sort((a, b) => a.dist - b.dist)
        .slice(0, 3);
      listHtml = `<p class="sub">${t("该网格指标采用同分层样本均值。下方列出邻近可深度检验的建筑。", "Estimates use averages from the same sample strata. Nearby inspectable buildings are listed below.")}</p>` +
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
          "winter_peak_shed_kw", "summer_peak_shed_kw", "winter_hp_shed_5h_kw", "wet_evening_shed_kw", "wet_shifted_kwh_week",
          "winter_cold_kh_per_dw_day", "summer_overheat_28_kh_per_dw_day", "summer_overheat_28_staggered_kh_per_dw_day",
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
   * PROFILES: ANNUAL, WEEKLY 15-MIN TIMESERIES & EQUITY
   * ========================================================================= */
  function renderTemporal() {
    renderAnnualMonthly();
    renderWeeklyTimeseries();
    renderEquity();
  }

  function renderAnnualMonthly() {
    const box = $("#chart-annual-monthly");
    const sum = $("#annual-summary");
    const monthly = activeScenarioData().annual_baseline.monthly;
    const total = activeScenarioData().annual_baseline.total;
    const months = Array.from({ length: 12 }, (_, i) => String(i + 1));
    const electric = state.annualMode === "electric";
    const W = 600, H = 310, M = { t: 26, r: electric ? 22 : 66, b: 40, l: 66 };
    const cw = W - M.l - M.r, ch = H - M.t - M.b;

    box.replaceChildren();
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, role: "img",
      "aria-label": electric ? t("月度用电与光伏", "Monthly electricity and PV") : t("月度供热与热泵用电", "Monthly heat and heat pump electricity") });
    const tip = makeTooltip(box);

    const legend = document.createElement("div");
    legend.className = "legend-row";
    box.append(svg, legend);

    if (electric) {
      const stacks = [
        { key: "non_hvac_mwh_e",   name: t("非暖通基础电", "Non-HVAC elec"), color: "#8ba4a8" },
        { key: "hp_heating_mwh_e", name: t("热泵供暖电", "HP heating"),   color: "#0b6e72" },
        { key: "hp_cooling_mwh_e", name: t("热泵制冷电", "HP cooling"),   color: "#b54826" },
      ];
      const maxLoad = Math.max(...months.map((m) => (monthly[m].total_electric_mwh_e) / 1000));
      const maxPV = Math.max(...months.map((m) => monthly[m].pv_50.generation_mwh / 1000));
      const yMax = niceMax(Math.max(maxLoad, maxPV) * 1.12, 10);
      const yScale = (v) => M.t + ch - (v / yMax) * ch;

      const pv = { id: "pv50", type: "line", name: t("屋顶光伏 PV (50%)", "Rooftop PV (50%)"),
        stroke: "#b87a1c", strokeWidth: 2.6 };
      renderLegend(legend, [...stacks.map(barMark), pv]);
      drawBarAxes(svg, W, H, M, { title: t("月度电量 (GWhₑ)", "Monthly electricity (GWhₑ)"), max: yMax });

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
      svg.appendChild(svgEl("polyline", { points: pv50Pts.join(" "), fill: "none", ...strokeAttrs(pv) }));

      const pvTot = total.pv_50;
      sum.innerHTML = `
        <span>${t("全年总用电", "Annual electricity use")} <strong>${fmt(total.total_electric_mwh_e / 1000, 1)} GWhₑ</strong>${t("（热泵供暖 {0} · 制冷 {1} · 非暖通 {2}）", " (heat pump heating {0} · cooling {1} · non-HVAC {2})", fmt(total.hp_heating_mwh_e / 1000, 1), fmt(total.hp_cooling_mwh_e / 1000, 2), fmt(total.non_hvac_mwh_e / 1000, 1))}</span>
        <span>${t("PV50 发电", "PV50 generation")} <strong>${fmt(pvTot.generation_mwh / 1000, 1)} GWh</strong> ${t("· 区域消纳率", "· Regional PV use")} <strong>${fmtPct(pvTot.regional_self_consumption)}</strong> ${t("／ 单体自用率", "vs. building self-consumption")} <strong>${fmtPct(pvTot.private_self_consumption)}</strong></span>
      `;
    } else {
      const stacks = [
        barMark({ key: "dh_mwh_th", axis: "left", name: t("区域热网 (GWhₜₕ)", "District heating (GWhₜₕ)"), color: "#b87a1c" }),
        barMark({ key: "other_mwh_th", axis: "left", name: t("气/油/木供热 (GWhₜₕ)", "Heat from gas, oil and wood (GWhₜₕ)"), color: "#8b9da0" }),
      ];
      const hp = barMark({ key: "hp_heating_mwh_e", axis: "right", name: t("热泵供暖用电 (GWhₑ)", "HP heating electricity (GWhₑ)"), color: "#0b6e72" });
      const max = (get) => niceMax(Math.max(...months.map((month) => get(monthly[month]) / 1000)) * 1.1);
      const left = { title: t("供热量 (GWhₜₕ)", "Delivered heat (GWhₜₕ)"), max: max((row) => row.dh_mwh_th + row.other_mwh_th) };
      const right = { title: hp.name, color: hp.fill, max: max((row) => row[hp.key]) };
      const { left: yScale, right: yElectric, zero } = drawBarAxes(svg, W, H, M, left, right);
      renderLegend(legend, axisQualified([...stacks, hp], right));
      const stepW = cw / 12, barW = stepW * 0.32;
      months.forEach((m, i) => {
        const row = monthly[m];
        const cx = M.l + i * stepW + stepW / 2;
        let acc = 0;
        for (const s of stacks) {
          const v = row[s.key] / 1000;
          svg.appendChild(svgEl("rect", {
            x: cx - barW - 1, y: yScale(acc + v), width: barW, height: yScale(acc) - yScale(acc + v),
            fill: s.fill, "data-series": s.key,
          }));
          acc += v;
        }
        const hpTop = yElectric(row[hp.key] / 1000);
        svg.appendChild(svgEl("rect", {
          x: cx + 1, y: hpTop, width: barW, height: zero - hpTop, fill: hp.fill, "data-series": hp.key,
        }));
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
    const wk = activeScenarioData().weeks[state.week];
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

    const windows = [
      { id: "solar", type: "window", name: t("10–15h 光伏窗", "10–15h solar window"), from: 40, to: 60, fill: "rgba(253, 240, 206, 0.52)" },
      { id: "evening", type: "window", name: t("17–22h 晚峰窗", "17–22h evening window"), from: 68, to: 88, fill: "rgba(250, 224, 214, 0.48)" },
    ];
    const nDays = isDiurnal ? 1 : 7;
    for (let d = 0; d < nDays; d++) {
      for (const { from, to, fill } of windows) {
        const start = d * 96 + from;
        svg.appendChild(svgEl("rect", { x: xScale(start), y: M.t, width: xScale(d * 96 + to) - xScale(start), height: ch, fill }));
      }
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

    const profiles = lines.map(profileMark);
    // Lines
    for (const l of profiles) {
      const pts = l.data.map((v, i) => `${xScale(i).toFixed(1)},${yScale(v).toFixed(1)}`).join(" ");
      if (l.fill) {
        const area = `${xScale(0).toFixed(1)},${yScale(yMin).toFixed(1)} ${pts} ${xScale(n - 1).toFixed(1)},${yScale(yMin).toFixed(1)}`;
        svg.appendChild(svgEl("polygon", { points: area, fill: l.fill }));
      }
      svg.appendChild(svgEl("polyline", { points: pts, fill: "none", ...strokeAttrs(l) }));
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

    renderLegend(leg, [...profiles, ...windows]);
  }

  function renderEquity() {
    const dim = state.equityDim;
    $("#equity-location-tabs").hidden = dim !== "location_tier";
    if (dim === "location_tier") {
      renderLocationEquity();
      return;
    }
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

    const arms = [...new Set(["voluntary_dual", state.arm, "direct_5h"])];
    const primaryField = isSummer ? "hot_28_K_h_per_dw_day" : "cold_K_h_per_dw_day";
    for (const row of activeScenarioData().equity) {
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
        g.exposures[i] += (week[arm]?.[primaryField] ?? NaN) * dw;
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

    const threshold = isSummer ? ">28°C" : "<19°C";
    const colors = { voluntary_dual: "#4d785e", direct_5h: "#b54826" };
    const series = arms.map((arm, i) => barSeries(arm, `${ARM_META[arm].label} · ${threshold}`,
      colors[arm] ?? "#b87a1c", comfortUnit(), (item) => item.exposures[i], { comfort: true }));
    drawGroupedMiniBars($("#chart-equity-bars"), {
      W: 560, H: 285, minWidth: 490, cats: items, labels: items.map(({ label }) => label.split(/ (?=\()/)), series,
      left: { title: comfortUnit() }, accessibleName: t("在室暴露", "Occupied exposure"),
    });

    const exposureHeader = isSummer ? "&gt;28°C" : "&lt;19°C";
    $("#table-equity").innerHTML = `
      <table>
        <caption>${t("在室暴露（{0}）", "Occupied exposure ({0})", comfortUnit())}</caption>
        <thead>
          <tr>
            <th>${t("群体维度 ({0})", "Group ({0})", esc(WEEK_LABELS[wk]))}</th>
            <th>${t("代表住户", "Weighted dwellings")}</th>
            ${arms.map((arm) => `<th>${esc(ARM_META[arm].label)}<br>${exposureHeader}</th>`).join("")}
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
   * INSPECTOR: SINGLE-BUILDING DEEP INSPECTOR + 480-BUILDING TABLE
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
    const idx = activeScenarioData().inspector_index;
    $("#inspector-count").textContent = t("选择检验建筑（{0} 栋）", "Building ({0} cases)", idx.length);
    $("#inspectable-count").textContent = t("仅看 {0} 栋可深度检验的建筑", "Only {0} inspectable buildings", idx.length);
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
    if (!idx.some((item) => item.egid === state.inspEgid)) {
      state.inspEgid = dedup[0]?.item.egid || idx[0]?.egid;
    }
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
    setupInspectorPicker();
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
    const scenario = state.scenario;
    const key = `${scenario}:${egid}`;
    const token = Symbol();
    state.inspectorToken = token;
    const isCurrent = () => state.inspectorToken === token && state.scenario === scenario && state.inspEgid === egid && state.layer === "inspector";
    let record = state.inspCache.get(key);
    if (!record) {
      status.classList.remove("inspector-error");
      setStatus(t("正在加载建筑 {0} 的时序…", "Loading profiles for building {0}…", egid));
      let request = state.inspRequests.get(key);
      if (!request) {
        const dir = isPortal() ? state.core.scenarios[scenario].inspectors_dir
          : scenario === WFH_SCENARIO ? state.core.overview_compare.scenario2_inspectors_dir : "data/inspectors";
        request = fetch(`${dir}/${encodeURIComponent(egid)}.json`).then((response) => {
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          return response.json();
        }).then((data) => {
          state.inspCache.set(key, data);
          return data;
        }).finally(() => state.inspRequests.delete(key));
        state.inspRequests.set(key, request);
      }
      try {
        record = await request;
      } catch {
        if (isCurrent()) {
          status.classList.add("inspector-error");
          setStatus(t("建筑数据加载失败。请检查本地 HTTP 服务，然后重新选择建筑。", "Could not load building data. Check the local HTTP server and select a building to retry."));
        }
        return;
      }
    }
    if (!isCurrent()) return;
    status.classList.remove("inspector-error");
    setStatus("");
    state.inspectorRecord = record;
    renderInspectorDetail(record);
  }

  function renderInspectorDetail(record) {
    const m = record.meta;
    const wkKey = state.week;
    const cmpArm = state.arm;
    const { arms } = record.weeks[wkKey];
    const dr = arms[cmpArm], base = arms.baseline;
    const weather = activeScenarioData().weeks[wkKey].arms.baseline.timeseries_15min;
    const isHP = m.heatingSystem === "HeatPump";
    const tags = record.selection.map(inspectorSelectionLabel).join(" · ");
    const emitter = { radiator: t("散热器", "Radiator"), underfloor: t("地暖", "Underfloor") }[m.emitter_kind];
    const orientation = { south: t("南向", "South"), sw: t("西南向", "Southwest"), ew: t("东西向", "East–west") }[m.pv_orientation];
    $("#inspector-meta-strip").innerHTML = `
      <div class="meta-cell"><div class="k">${t("建筑 EGID", "Building EGID")}</div><div class="v" title="${esc(tags)}">${esc(record.egid)}</div></div>
      <div class="meta-cell"><div class="k">${t("热源系统", "Heating system")}</div><div class="v">${heatTag(m.heatingSystem, m.raw_heating_system)}</div></div>
      <div class="meta-cell"><div class="k">${isPublic() ? "Building type · Dwellings · Sample weight" : t("住宅类型 · 户数 · 权重 w_h", "Building type · Dwellings · Weight w_h")}</div><div class="v">${t("{0} · {1} 户 · ×{2}", m.dwellings === 1 ? "{0} · {1} dwelling · ×{2}" : "{0} · {1} dwellings · ×{2}", esc(CLASS_LABELS[m.dwelling_class] || m.dwelling_class), m.dwellings, fmt(m.w_h, 1))}</div></div>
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
    const inspectorProfile = (line) => ({
      ...profileMark({ ...line, width: line.width ?? (line.dash ? 1.5 : 1.9) }), linecap: "round",
    });
    const thermalProfiles = thermal.map(inspectorProfile);
    const electricProfiles = electric.map(inspectorProfile);
    if (thermal.length) renderLegend($("#insp-thermal-legend"), thermalProfiles);
    else $("#insp-thermal-legend").textContent = t("此数据包缺少热力时序", "Thermal profiles are unavailable");
    renderLegend($("#insp-electric-legend"), electricProfiles);

    const stack = $("#inspector-charts");
    const tip = $("#inspector-tooltip");
    tip.hidden = true;
    const width = Math.round(stack.clientWidth) || 880;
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

    const windows = [
      { id: "precondition", type: "window", name: t("13:00–15:00 预调温", "13:00–15:00 preconditioning"), from: 52, to: 60, fill: "var(--precondition-band)" },
      { id: "evening", type: "window", name: t("17:00–22:00 晚峰", "17:00–22:00 evening peak"), from: 68, to: 88, fill: "var(--evening-band)" },
    ];
    const blind = { id: "blinds", type: "window", name: t("外遮阳闭合", "Blinds closed"), fill: "var(--blind-track)" };
    const bands = Array.from({ length: n / DAY_STEPS }, (_, day) => windows.map(({ from, to, fill }) =>
      ({ from: day * DAY_STEPS + from, to: day * DAY_STEPS + to, fill }))).flat();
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
            fill: blind.fill, "shape-rendering": "crispEdges",
          }));
        }
      }
      drawInspXAxis(svg, timestamps, xScale, top, bottom, height, width);
      for (const line of lines) {
        const { data, fill, step } = line;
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
          d, fill: "none", ...strokeAttrs(line), "stroke-linejoin": "round",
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
      { label: t("DR 空气温度 Tₐᵢᵣ", "DR air temperature"), data: current.air, color: terracotta },
      { label: t("DR 蓄热体温度", "DR thermal mass temperature"), data: current.mass, color: amber, dash: "4 3" },
      { label: t("基准空气温度", "Baseline air temperature"), data: reference.air, color: slate, dash: "5 4" },
    ].map(inspectorProfile);
    renderLegend($("#insp-temp-legend"), [...temperatures, blind, ...windows]);
    const [tMin, tMax] = temperatureRange(temperatures.flatMap(({ data }) => data));
    chart("chart-insp-temp", 239, tMin, tMax, rangeTicks(tMin, tMax), temperatures, { temperature: true });
    chart("chart-insp-occupancy", 115, 0, dw, [...new Set([0, Math.floor(dw / 2), dw])],
      [inspectorProfile({ data: occupied, color: teal, fill: "#0b6e7221", step: true })]);
    const thermalMax = niceMax(Math.max(1, ...thermal.flatMap(({ data }) => data)) * 1.05);
    chart("chart-insp-thermal", 185, 0, thermalMax, rangeTicks(0, thermalMax), thermalProfiles);

    const eMax = niceMax(Math.max(1, ...electric.flatMap(({ data }) => data)) * 1.05);
    const eMin = -niceMax(Math.max(...current.pv) * 1.05, eMax / 4);
    chart("chart-insp-electric", 205, eMin, eMax, [eMin, 0, eMax / 2, eMax], electricProfiles, { zero: true });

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
    const dt = (activeScenarioData().meta.time_step_minutes || 15) / 60;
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

    let rows = activeScenarioData().buildings_table.filter((r) => {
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

    $("#buildings-table-count").textContent = t("当前筛选匹配 {0} / {1} 栋抽样建筑（含 {2} 栋支持 15 分钟深度检验）", "{0} of {1} sampled buildings match ({2} have 15-minute profiles)", rows.length, activeScenarioData().buildings_table.length, rows.filter((r) => state.inspectorSet.has(r.egid)).length);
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
    { key: "0.0", get name() { return t("α = 0.0 · 纯气候补偿", "α = 0.0 · Weather compensation"); }, color: "#5a6f72", dash: "5 4" },
    { key: "0.25", get name() { return t("α = 0.25 · 部分室温反馈", "α = 0.25 · Partial room feedback"); }, color: "#0b6e72" },
    { key: "1.0", get name() { return t("α = 1.0 · 完全阀门反馈", "α = 1.0 · Full room feedback"); }, color: "#b54826" },
  ];
  const METHOD_WINDOWS = {
    solar: { id: "solar", type: "window", from: 40, to: 60, fill: "#faf3de", get name() { return t("10:00–15:00 光伏消纳", "10:00–15:00 solar window"); } },
    precondition: { id: "precondition", type: "window", from: 52, to: 60, fill: "#f5e4c0", get name() { return t("13:00–15:00 预热 / 预冷", "13:00–15:00 preheat / precool"); } },
    evening: { id: "evening", type: "window", from: 68, to: 88, fill: "#f8ece7", get name() { return t("17:00–22:00 晚间响应窗口", "17:00–22:00 evening DR window"); } },
  };
  const DEVICES = [
    { key: "dishwasher", get name() { return t("洗碗机", "Dishwasher"); } },
    { key: "washer", get name() { return t("洗衣机", "Washer"); } },
    { key: "dryer", get name() { return t("干衣机", "Dryer"); } },
  ];

  function renderMethodLayer(layer = state.layer) {
    const ref = state.core.method_reference;
    const page = layer.slice("method-".length);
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
      renderWetDay();
      renderSurvey(ref.survey_stats);
      renderWetSurvey();
    } else {
      renderReplaySummary();
    }
  }

  function renderMethodFlow(page, graph) {
    const box = $(`#method-${page}-flow`);
    const langIndex = language === "en" && graph.title.length > 1 ? 1 : 0;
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
    for (const label of svg.querySelectorAll(".flow-node text")) {
      if (label.getComputedTextLength() > 216) {
        label.setAttribute("textLength", 216);
        label.setAttribute("lengthAdjust", "spacingAndGlyphs");
      }
    }
  }

  function strokeAttrs({ stroke, strokeWidth, dash, linecap }) {
    return {
      stroke, "stroke-width": strokeWidth,
      ...(dash ? { "stroke-dasharray": dash } : {}),
      ...(linecap ? { "stroke-linecap": linecap } : {}),
    };
  }

  function svgSwatch(item) {
    const swatch = svgEl("svg", {
      class: "sw-svg", viewBox: "0 0 32 14", "aria-hidden": "true", focusable: "false",
    });
    const { type, fill } = item;
    if (type !== "line") {
      const geometry = {
        area: { x: 2, y: 4, width: 28, height: 8 },
        bar: { x: 10, y: 2, width: 12, height: 10 },
        window: { x: 2, y: 2, width: 28, height: 10 },
      };
      swatch.appendChild(svgEl("rect", { ...geometry[type], fill }));
    }
    if (type === "line" || type === "area") {
      swatch.appendChild(svgEl("path", { d: type === "line" ? "M2 7 H30" : "M2 4 H30", ...strokeAttrs(item) }));
    }
    return swatch;
  }

  function renderLegend(legend, items) {
    legend.replaceChildren(...items.map((item) => {
      const entry = document.createElement("span");
      const label = document.createElement("span");
      label.textContent = item.name;
      entry.append(svgSwatch(item), label);
      return entry;
    }));
  }

  const barMark = (item) => ({ ...item, id: item.id ?? item.key ?? item.name, type: "bar", fill: item.color });
  const profileMark = ({ color, dash, fill, width, label, ...item }) => ({
    ...item, id: item.id ?? item.key ?? label ?? item.name, name: label ?? item.name,
    type: fill ? "area" : "line", fill, stroke: color, dash,
    strokeWidth: width ?? (dash ? 1.7 : 2),
  });

  function methodLegend(target, items) {
    renderLegend(typeof target === "string" ? $(`#${target}`) : target, items);
  }

  function methodTable(headers, rows, highlightedRow = -1) {
    const cells = (values, tag) => values.map((value) => `<${tag}>${esc(value)}</${tag}>`).join("");
    return `<div class="table-wrap method-table"><table>
      <thead><tr>${cells(headers, "th")}</tr></thead>
      <tbody>${rows.map(([label, ...values], i) => `<tr${i === highlightedRow ? ' class="validation-production"' : ""}><th scope="row">${esc(label)}</th>${cells(values, "td")}</tr>`).join("")}</tbody>
    </table></div>`;
  }

  function methodFrame(id, label, height, xMax, yMax, margin = {}) {
    const box = $(`#${id}`);
    const { left = 44, right = 21, top = 28, bottom = 44, minWidth = 280 } = margin;
    const width = Math.max(minWidth, Math.round(box.clientWidth));
    const x = (value) => left + value / xMax * (width - left - right);
    const y = (value) => height - bottom - value / yMax * (height - top - bottom);
    const svg = svgEl("svg", { viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": label });
    box.replaceChildren(svg);
    return { box, svg, x, y, xMax, yMax, width, height };
  }

  function methodGrid({ svg, x, y, xMax, yMax, height }, ticks, { xTitle, yTitle, formatY, filled = false }) {
    for (let j = 0; j <= 4; j++) {
      const value = j * yMax / 4;
      svg.append(
        svgEl("line", { x1: x(0), x2: x(xMax), y1: y(value), y2: y(value), stroke: j ? (filled ? "rgba(20, 48, 52, 0.14)" : "#e5ebe8") : "#8da09d" }),
        svgEl("text", { x: x(0) - 7, y: y(value) + 4, "text-anchor": "end", fill: "#5a6f72" }, formatY(value)),
      );
    }
    for (const [value, label] of ticks) {
      svg.appendChild(svgEl("text", { x: x(value), y: y(0) + 17, "text-anchor": "middle", fill: "#486062" }, label));
    }
    if (xTitle) svg.appendChild(svgEl("text", { x: (x(0) + x(xMax)) / 2, y: height - 6, "text-anchor": "middle", fill: "#5a6f72" }, xTitle));
    if (yTitle) drawAxisTitle(svg, 13, (y(0) + y(yMax)) / 2, yTitle, "left");
  }

  function renderSample(sample) {
    $("#method-sample-title").textContent = t("{0} 栋建筑 · 比热损 H/A", "Heat loss H/A · {0} buildings", fmtInt(sample.n));
    const hist = sample.h_over_a_W_m2_K;
    if (hist) {
      const cats = hist.counts.map((_, i) => `${hist.edges[i]}–${hist.edges[i + 1]}`);
      const frame = methodFrame("method-histogram", t("建筑样本 H/A 直方图", "Sampled building H/A histogram"), 174, cats.length, niceMax(Math.max(...hist.counts)), { left: 55 });
      methodGrid(frame, cats.map((label, i) => [i + 0.5, label]), { xTitle: "H/A · W/(m²·K)", yTitle: t("建筑栋数", "Buildings"), formatY: fmtInt });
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
    methodLegend("method-geak-legend", MASS_CLASSES.map(barMark));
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
    methodGrid(frame, labels.map((label, i) => [i + 0.5, label]), { xTitle: "τ = C/H (h)", formatY: fmtInt });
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
    methodLegend("method-tau-legend", series.map(barMark));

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
    const heatingSeason = state.core.meta.assumptions?.heating_season
      ? t("过去 48 小时的室外均温与各栋建筑的供暖阈值比较。基准阈值按有效 H/A 设为 12.5–15.5°C，叠加 ±1.5°C 的 EGID 偏移与 ±0.5 K 回差。供暖季开启且室外低于阈值加 2 K 时允许供暖。室温低于 19.3°C 且室外低于 18°C 时也允许供暖。",
        "The 48-hour outdoor mean is compared with each building's heating limit. Base limits span 12.5–15.5°C by effective H/A, with ±1.5°C EGID spread and ±0.5 K hysteresis. Heating is allowed when the season is on and outdoors is below the building's limit plus 2 K, or when the room is below 19.3°C and outdoors is below 18°C.")
      : t("室外温度达到 {0}°C 时停止供暖。", "Heating stops at {0}°C outdoors.", p.wcc_outdoor_cutoff_C);
    $("#method-wcc-formulas").innerHTML = `
      <code>T_supply = clip(${p.wcc_supply_ref_C} + ${fmt(p.wcc_slope, 1)}·(${p.wcc_outdoor_ref_C} − T_out) + offset, ${p.wcc_supply_min_C}, ${p.wcc_supply_max_C})</code>
      <code>T_eff = ${p.feedback_reference_C} + α·(T_room − ${p.feedback_reference_C})</code>
      <code>valve = clip((T_set + ${fmt(p.close_offset_K, 1)} − T_eff) / ${fmt(p.proportional_band_K, 1)}, 0, 1)</code>
      <p class="sub">${heatingSeason} ${t("研究主设定为 α = {0}。α = 0 时，阀门开度不随室温变化。",
        "The study uses α = {0}. At α = 0, valve opening is independent of room temperature.", p.alpha)}</p>`;
    const lines = [...ALPHAS].reverse().map((alpha) => ({
      ...profileMark(alpha),
      data: Array.from({ length: maxTemperature * stepsPerDegree + 1 }, (_, i) => {
        const indoor = i / stepsPerDegree;
        const effective = p.feedback_reference_C + Number(alpha.key) * (indoor - p.feedback_reference_C);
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
    methodLegend("method-wcc-legend", [...lines].reverse());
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
    formatY = fmtInt, tooltipTitle, formatValue, tooltipLines = lines, reference,
  }) {
    const n = lines[0].data.length;
    const xMax = holdLast ? n : n - 1;
    const max = yMax ?? niceMax(Math.max(...lines.flatMap(({ data }) => data)) * 1.06, 0.1);
    const frame = methodFrame(id, label, height, xMax, max);
    const { box, svg, x, y, width } = frame;
    for (const window of windows) {
      svg.appendChild(svgEl("rect", {
        x: x(window.from), y: y(max), width: x(window.to) - x(window.from),
        height: y(0) - y(max), fill: window.fill,
      }));
    }
    const points = (data) => {
      const trace = data.map((v, i) => `${x(i).toFixed(2)},${y(v).toFixed(2)}`);
      if (holdLast) trace.push(`${x(n).toFixed(2)},${y(data[n - 1]).toFixed(2)}`);
      return trace;
    };
    for (const line of lines) {
      if (!line.fill) continue;
      const lower = line.lower || Array(n).fill(0);
      svg.appendChild(svgEl("polygon", {
        points: points(line.data).concat(points(lower).reverse()).join(" "), fill: line.fill,
      }));
    }
    const visibleTicks = holdLast && width < 440 ? ticks.filter((_, i) => i % 2 === 0) : ticks;
    methodGrid(frame, visibleTicks, { xTitle: unit, formatY, filled: lines.some(({ fill }) => fill) });
    if (reference) {
      const cx = x(reference.index);
      svg.append(
        svgEl("line", { x1: cx, x2: cx, y1: y(max), y2: y(0), stroke: "#899c98",
          "stroke-dasharray": "2 4", "data-setpoint-reference": reference.index }),
        svgEl("text", { x: cx, y: y(max) - 8, "text-anchor": "middle", fill: "#486062" }, reference.label),
      );
    }
    for (const line of lines) {
      svg.appendChild(svgEl("polyline", {
        points: points(line.data).join(" "), fill: "none", ...strokeAttrs(line),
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
      tip.innerHTML = `<div class="tt-title">${esc(tooltipTitle(index))}</div>` + tooltipLines.map((line) =>
        `<div class="tt-row"><span><i class="tt-dot" style="background:${line.stroke}"></i>${esc(line.name)}</span><strong>${esc(formatValue(line.data[index], index, line))}</strong></div>`
      ).join("");
      positionTooltip(box, tip, e.clientX, e.clientY);
    });
    hit.addEventListener("pointerleave", () => {
      crosshair.setAttribute("visibility", "hidden");
      tip.hidden = true;
    });
    svg.append(crosshair, hit);
  }

  const validationColors = {
    model: "#286a65", field: "#ae6536", reference: "#637379", cut: "#b5482624",
  };
  const vaudProfile = "https://www.stat-climat-vd.ch/profil-climat/";
  const ekzDataset = ["ETHZ–EKZ (Zenodo)", "https://zenodo.org/records/21398769"];
  const validationSources = [
    [
      ["MeteoSwiss", "https://opendatadocs.meteoswiss.ch/a-data-groundbased/a1-automatic-weather-stations"],
      ["FSO GWR/RegBL", "https://www.housing-stat.ch/"],
    ],
    [
      ["Vaud RegEner", "https://viageo.ch/catalogue/donnee/300579"],
      ["QBuildings", "https://ipese-web.epfl.ch/lepour/qbuildings/index.html"],
      ["Pongelli 2023", "https://doi.org/10.3390/buildings13010040"],
      ["Cozza 2020", "https://doi.org/10.1016/j.enpol.2019.111085"],
      ["SIA 384/2", "https://shop.sia.ch/collection%20des%20normes/architecte/384-2_2020_f/F/Product"],
    ],
    [
      ["Vaud Profil climatique", vaudProfile],
      ["Vaud GRD Directive", "https://www.vd.ch/fileadmin/user_upload/themes/environnement/energie/fichiers_pdf/Directive_Transmission_Donn%C3%A9es_Consommation_Production.pdf#page=11"],
    ],
    [
      ekzDataset,
      ["Kaiser et al.", "https://arxiv.org/html/2607.19294v1"],
      ["BDEW H0", "https://www.bdew.de/energie/standardlastprofile-strom/"],
    ],
    [
      ekzDataset,
      ["OST / WPZ", "https://www.ost.ch/de/forschung-und-dienstleistungen/technik/systemtechnik/ies/wpz/waermepumpen-feldmessung"],
    ],
    [
      ["Sidqi et al. 2020 (Sion)", "https://pmc.ncbi.nlm.nih.gov/articles/PMC7592190/"],
      ["Meister 2026", "https://doi.org/10.1016/j.apenergy.2026.127856"],
      ["Schilt 2026", "https://doi.org/10.1016/j.rset.2026.100160"],
    ],
    [
      ["Vaud Solar", vaudProfile],
      ["SFOE 2024", "https://pubdb.bfe.admin.ch/de/publication/download/12222#page=25"],
      ["Walch 2021", "https://doi.org/10.1088/1742-6596/2042/1/012011"],
    ],
    [
      ["Silva 2022", "https://doi.org/10.1016/j.buildenv.2021.108574"],
      ["Swiss ResCool", "https://www.aramis.admin.ch/Texte/?ProjectID=44741"],
    ],
  ];

  const validationWeatherRun = () => t("2024 历史气象模拟（本模型）", "2024 weather run (ours)");
  const validationFutureRun = () => t("2050 模拟（本模型）", "2050 simulation (ours)");
  const sionRebound = "evening_recovery_peak_vs_reference_18_20";
  const sionTiming = "recovery_peak_minutes_after_cut";
  // Display the rebound ratios from the report's three-decimal presentation.
  const sionRatio = (value) => `${fmt(Number(value.toFixed(3)), 2)}×`;
  function sionReboundText({ scores, alpha_1_0: ideal }) {
    const model = [`α=0.25: ${sionRatio(scores[sionRebound].modeled)}`];
    if (ideal) model.push(`α=1.0: ${sionRatio(ideal.scores[sionRebound].modeled)}`);
    return [...model, t("锡永：{0}", "Sion: {0}", sionRatio(scores[sionRebound].observed))].join(" · ");
  }

  const validationPercent = (value, digits = 1) => `${fmt(value, digits)}%`;
  const validationSigned = (value, digits = 1) => `${fmtSign(value, digits).replace("-", "−")}%`;
  const validationRange = (values, digits = 1) => values.map((v) => fmt(v, digits)).join("–");
  const validationClock = (slot) =>
    `${String(Math.floor(slot / 4)).padStart(2, "0")}:${String((slot % 4) * 15).padStart(2, "0")}`;
  const validationDayTicks = [0, 16, 32, 48, 64, 80, 96].map((slot) => [slot, validationClock(slot)]);

  function validationMetrics(id, rows) {
    $(`#${id}`).innerHTML = rows.map(([label, value]) =>
      `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join("");
  }

  function renderValidation() {
    const data = state.core.validation_summary;
    $("#validation-unavailable").hidden = !!data;
    $("#validation-content").hidden = !data;
    if (!data) return;
    renderValidationScorecard(data);
    renderValidationMeter(data);
    renderValidationHeating(data);
    renderValidationEkz(data);
    renderValidationSion(data);
    renderValidationDiagnostics(data);
  }

  function renderValidationScorecard({ scorecard, stock, heating, vaud, ekz, sion, pv, cooling }) {
    const a = ekz.mfh_profiles[2024].winter_djf.weekly_peak_mean;
    const hp = ekz.hp.groups.map((row) => validationSigned(row.cold_p95_kW_e_dw.signed_error_pct));
    const protocols = Object.values(sion.protocols);
    const rebound = protocols.map(sionReboundText);
    const timing = Math.max(...protocols.flatMap(({ scores, alpha_1_0: ideal }) =>
      [scores, ideal?.scores].filter(Boolean).map((result) => Math.abs(result[sionTiming].signed_error))));
    const coverage = stock.coverage;
    const stockLabel = t("2024 年 HERUS 建筑清单（共 {0} 栋，含 {1} 栋由 PopSynth 补填状态的建筑，以及 {2} 条 2024 年后的供暖系统更新记录）",
      coverage.label, fmtInt(coverage.buildings), fmtInt(coverage.audited_non_existing_buildings),
      fmtInt(stock.post_2024_heating_updates));
    const flagged = heating.vintage.filter((row) => row.metric === "paired_regener_GWh_th" && row.status === "investigate").length;
    const copy = [
      [t("历史气象、建筑覆盖与能量平衡", "Historical weather, stock coverage and energy balance"),
        t("{0}。全年共 {1} 个 15 分钟时段，最大能量平衡误差为 {2} MWh。", "{0}. {1} time steps. Maximum balance error {2} MWh.",
          stockLabel, fmtInt(stock.steps), stock.max_closure_error_MWh.toExponential(1))],
      [t("供暖强度、翻新与峰值", "Heating intensity, renovation and peaks"),
        isPublic() ? `${flagged} groups by simulation year and building vintage differ by more than 20% from matched RegEner values. The 2050 simulation differs from the regional heating benchmark by ${validationSigned(heating.real_2050.signed_error_pct)}.`
          : t("按模拟年份和建造年代分组后，有 {0} 组与同一批建筑的 RegEner 数据相差超过 20%。{1}相对 REAL 的偏差为 {2}。",
          "{0} groups by simulation year and building vintage differ by more than 20% from matched RegEner values. The difference between the {1} and REAL is {2}.",
          flagged, validationFutureRun(), validationSigned(heating.real_2050.signed_error_pct))],
      [t("沃州居民购电与天然气实测对比", "Vaud electricity and natural gas meter comparisons"),
        t("与居民实测相比，16 个市镇的购电量偏差为 {0}，26 个市镇的天然气用量偏差为 {1}。",
          "Relative to household meters, electricity differs by {0} across 16 communes and gas by {1} across 26 communes.",
          validationSigned(vaud.electricity.error_pct), validationSigned(vaud.gas.error_pct))],
      [t("公寓户内用电曲线与用电量", "Apartment load profiles and electricity use"),
        isPublic() ? `The winter weekly peak-to-average ratio for apartments is ${fmt(a.modeled, 2)} in the model and ${fmt(a.observed, 2)} in EKZ.`
          : t("冬季公寓每周峰值与平均功率之比，模拟为 {0}，实测为 {1}。错开各户曲线的起始日后，相隔 21 天的用电相关性从 {2} 降至 {3}。",
          "The winter weekly peak-to-average ratio for apartments is {0} in the model and {1} in EKZ. Staggering the profile start dates reduces 21-day autocorrelation from {2} to {3}.",
          fmt(a.modeled, 2), fmt(a.observed, 2), fmt(ekz.replay.lag21d, 3), fmt(ekz.replay.phased_lag21d, 3))],
      [t("热泵冷日峰值与季节效率", "Heat pump cold-day peaks and seasonal efficiency"),
        t("冷日热泵用电功率的第 95 百分位按户数加权后，独栋住宅偏差为 {0}，多户住宅偏差为 {1}。2024 年供暖季性能系数（SCOP）为 {2}。",
          "Dwelling-weighted cold-day P95 error is {0} for single-family and {1} for multi-family homes. 2024 heating SCOP is {2}.",
          ...hp, fmt(ekz.hp.scop.find(({ year }) => year === 2024).fleet_SCOP, 2))],
      [t("锡永停机、恢复用电与自然降温", "Sion heating cuts, rebound and indoor cooldown"),
        t("停机后峰值与参考功率之比。停机 1 小时：{0}。停机 2 小时：{1}。模拟与实测的峰值时差不超过 {2} 分钟。",
          "Rebound ratios after a 1-hour cut: {0}. After a 2-hour cut: {1}. Peak timing differs by at most {2} min.",
          ...rebound, timing)],
      [t("光伏发电、自用与日内时序", "PV yield, self-consumption and timing"),
        t("2024 年住宅光伏折算为全年每千瓦装机发电 {0} kWh，沃州全行业为 {1} kWh。住宅光伏自用率为 {2}。",
          "2024 annualized residential yield is {0} vs {1} kWh/kWp across Vaud sectors. Residential self-consumption is {2}.",
          fmtInt(pv.hindcast.yield_exposure_kWh_kWp), fmtInt(pv.vaud.yield_approx_midyear_kWh_kWp.value),
          validationPercent(pv.hindcast.self_consumption_pct))],
      [t("夏季室内过热与可逆热泵制冷", "Summer overheating and reversible heat pump cooling"),
        t("关闭制冷和夏季供暖后，有人在家且室温超过 28°C 的累计热暴露为 {0} 百万户·K·h。可逆热泵全部用于制冷时，耗电 {1} GWhₑ。",
          "With cooling and summer heating off, occupied heat exposure above 28°C totals {0} million dwelling·K·h. Using all reversible heat pumps for cooling consumes {1} GWhₑ.",
          fmt(cooling.passive.above_28_occupied_dwelling_K_h / 1e6, 2), fmt(cooling.full_reversible_HP.cooling_GWh_e, 3))],
    ];
    const headers = ["#", t("检验项", "Check"), t("证据类型", "Evidence"), t("状态", "Status"),
      t("主要结果", "Key finding"), t("参考来源", "Reference source")];
    const statuses = { pass: t("通过", "Pass"), investigate: t("需核查", "Investigate"), diagnostic: t("供参考", "Diagnostic") };
    $("#validation-scorecard").innerHTML = `<div class="table-wrap method-table validation-scorecard"><table>
      <thead><tr>${headers.map((label) => `<th scope="col">${esc(label)}</th>`).join("")}</tr></thead>
      <tbody>${scorecard.map(({ check, classes, status }) => {
        const [title, finding] = copy[check - 1];
        const sources = validationSources[check - 1].map(([label, url]) =>
          isPublic() && !url?.startsWith("https://") ? esc(label) :
          `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>`).join(" · ");
        return `<tr><td>${check}</td><th scope="row">${esc(title)}</th><td>${esc(classes.join(" / "))}</td>
          <td><span class="validation-status status-${esc(status)}">${esc(statuses[status])}</span></td>
          <td>${esc(finding)}</td><td class="validation-sources">${sources}</td></tr>`;
      }).join("")}</tbody></table></div>`;
  }

  function validationMeterBars(bars, unit, label, yTitle) {
    const max = niceMax(Math.max(...bars.map(({ value, range }) => range?.[1] ?? value)) * 1.12);
    const frame = methodFrame("validation-meter-chart", label, 235, bars.length, max,
      { left: 54, right: 8, minWidth: 268, bottom: 57 });
    const { svg, x, y } = frame;
    methodGrid(frame, [], { yTitle, formatY: fmtInt });
    const half = Math.min(30, (x(1) - x(0)) * 0.27);
    bars.forEach(({ name, lines, value, color, additions = [], range }, i) => {
      const cx = x(i + 0.5);
      const group = svgEl("g");
      group.appendChild(svgEl("title", {}, `${name} · ${fmt(value)} ${unit}${range ? ` (${validationRange(range)})` : ""}`));
      let base = value - additions.reduce((sum, part) => sum + part.value, 0);
      group.appendChild(svgEl("rect", { x: cx - half, y: y(base), width: half * 2, height: y(0) - y(base), fill: color }));
      for (const part of additions) {
        const rect = svgEl("rect", {
          x: cx - half, y: y(base + part.value), width: half * 2, height: y(base) - y(base + part.value), fill: part.color,
        });
        rect.appendChild(svgEl("title", {}, `${part.name} · +${fmt(part.value)} ${unit}`));
        group.appendChild(rect);
        base += part.value;
      }
      if (range) {
        const rx = cx + half + 6;
        group.appendChild(svgEl("path", {
          d: `M${rx - 3} ${y(range[0])}h6m-3 0V${y(range[1])}m-3 0h6`,
          fill: "none", stroke: color, "stroke-width": 1.5,
        }));
      }
      group.appendChild(svgEl("text", {
        x: cx, y: y(value) - 6, "text-anchor": "middle", fill: "#334155", "font-weight": 700,
      }, fmt(value)));
      lines.forEach((line, j) => group.appendChild(svgEl("text", {
        x: cx, y: y(0) + 15 + j * 13, "text-anchor": "middle", fill: "#334155",
        "font-weight": range ? 700 : 500,
      }, line)));
      svg.appendChild(group);
    });
  }

  function renderValidationMeter({ vaud, stock }) {
    const mode = state.validation.meter;
    const isElectricity = mode === "electricity";
    const d = vaud[mode];
    const { low, central, high } = d.estimates;
    const errors = ["low", "central", "high"].map((scenario) => validationSigned(d.scenario_error_pct[scenario], 2));
    const unit = isElectricity ? "GWh" : t("GWh（燃料）", "GWh of fuel");
    const scope = {
      name: t("商住混合住宅", "Mixed-use housing"), color: "#b7aa90",
      value: isElectricity ? central.gkat1030_1040 : central.gkat1030_1040_GWh_fuel,
    };
    const additions = isElectricity ? [
      { name: t("公区用电", "Common areas"), color: "#e9dfca", value: central.common_areas_increment },
      { name: t("电热水", "Electric hot water"), color: "#d5c8ad", value: central.electric_dhw },
      scope,
    ] : [scope];
    const total = isElectricity ? "bridged_total" : "bridged_total_GWh_fuel";
    const range = [low[total], high[total]];
    const bars = [
      { name: t("纯住宅模拟（本模型）", "Residential only (ours)"),
        lines: t(["纯住宅模拟", "（本模型）"], ["Residential", "only (ours)"]), color: "#64748b",
        value: isElectricity ? central.gkat1020_net_grid_import : central.gkat1020_purchased_GWh_fuel },
      { name: t("本模型补齐后总计", "Ours total"),
        lines: t(["本模型补齐", "后总计"], ["Ours total"]), color: "#0f766e", value: central[total], additions, range },
    ];
    if (!isElectricity) bars.push({
      name: t("沃州 RegEner 参考", "Vaud RegEner"),
      lines: t(["沃州", "RegEner"], ["Vaud", "RegEner"]),
      color: "#475569", value: d.regener_gkat1020_GWh_fuel,
    });
    bars.push({
      name: t("沃州电网实测（居民）", "Vaud GRD metered (households)"),
      lines: t(["沃州电网实测", "（居民）"], ["Vaud GRD", "metered", "(households)"]),
      color: "#d97706", value: d.deliveries.menages_GWh,
    });
    validationMeterBars(bars, unit, isElectricity
      ? t("居民购电量，模拟与实测对比", "Household grid electricity purchases")
      : t("居民天然气用量，模拟与实测对比", "Household natural gas deliveries"),
      isElectricity ? t("电量 (GWhₑ)", "Electricity (GWhₑ)") : t("燃料 (GWh)", "Fuel (GWh)"));
    methodLegend("validation-meter-legend", additions.map(({ name, color, value }) =>
      barMark({ name: `${name} +${fmt(value)} GWh`, color })));
    $("#validation-meter-legend").setAttribute("aria-label", isElectricity
      ? t("口径补齐项（未建模的公区、电热水与商住混合住宅）", "Unmodeled common areas, electric hot water and mixed-use housing")
      : t("口径补齐项（商住混合住宅）", "Additional use from mixed-use housing"));
    $("#validation-meter-guide").textContent = isElectricity
      ? t("读图顺序（从左到右）：先看本模型直接算出的纯住宅用能，再补上未直接建模的公区、电热水和商住混合住宅得到「本模型补齐后总计」，最后与最右侧的沃州电网实测对比。",
        'How to read (left to right): our residential-only model, plus unmodeled common areas, electric hot water, and mixed-use housing to reach "Ours total", compared against Vaud metered household deliveries on the right.')
      : t("读图顺序（从左到右）：先看纯住宅燃气用量，再加上商住混合住宅得到「本模型补齐后总计」，最后对照 RegEner 的纯住宅估算和最右侧的沃州居民燃气实测。",
        'How to read (left to right): residential gas use, then "Ours total" with mixed-use housing included, followed by the RegEner residential estimate and Vaud metered household deliveries.');
    let note;
    if (isElectricity) {
      const tolerance = Math.abs(d.error_pct) <= 15
        ? t("在 ±15% 的容许范围内", "within the ±15% tolerance")
        : t("超出 ±15% 的容许范围", "outside the ±15% tolerance");
      note = t("在 {0} 个住户电表分类明确的市镇，补齐后的购电量为 {1} GWh（低至高情景范围 {2}），居民实测为 {3} GWh。低、中、高情景的偏差分别为 {4}、{5} 和 {6}，中间情景{7}。",
        "Across {0} communes with clear meter classifications, the model total is {1} GWh (range {2}) vs {3} GWh metered for households. Low, central and high errors are {4}, {5} and {6}. The central result is {7}.",
        d.n_communes, fmt(central[total]), validationRange(range), fmt(d.deliveries.menages_GWh), ...errors, tolerance);
    } else {
      note = t("纯住宅燃气量按（{0} GWh 供暖 + {1} GWh 热水）÷ {2} 的锅炉效率折算。RegEner 对同一批 26 个市镇（不含 Lutry）的纯住宅估算为 {3} GWh。低、中、高情景相对居民实测的偏差分别为 {4}、{5} 和 {6}。沃州按电表或燃气表的主客户归类，物业统一缴费的公寓锅炉可能计入非居民账户（共 {7} GWh）。公开数据无法确认其中有多少来自住宅。",
        "Residential gas use is ({0} GWh of space heat + {1} GWh of hot water) ÷ {2} boiler efficiency. The matched 26-commune RegEner estimate is {3} GWh of fuel, excluding Lutry. Low, central and high errors against household accounts are {4}, {5} and {6}. Vaud classifies meters by principal customer. Apartment boilers billed to property managers may fall under non-household accounts ({7} GWh in total). The published data cannot establish the residential share.",
        fmt(central.gkat1020_space_heat_GWh_th), fmt(central.gkat1020_dhw_GWh_th),
        fmt(central.gas_boiler_efficiency, 2), fmt(d.regener_gkat1020_GWh_fuel), ...errors, fmt(d.deliveries.hors_menages_GWh));
    }
    $("#validation-meter-note").textContent = note;
    const c = stock.coverage;
    $("#validation-meter-meta").textContent = t(
      "比较采用{0}。{4} 个市镇共有 {1} 户住宅，其中纯住宅建筑（GKAT 1020）有 {2} 户，占 {3}。",
      "The comparison uses the {0}. Across the {4}-commune study area, {2} of {1} dwellings ({3}) are in residential-only buildings (GKAT 1020).",
      validationWeatherRun(), fmtInt(c.existing_dwellings_all_residential), fmtInt(c.existing_dwellings_GKAT1020),
      fmtPct(c.existing_gkat1020_share), stock.communes);
  }

  function renderValidationHeating({ heating }) {
    const peak = state.validation.heating === "peak";
    const euiMetric = "useful_heat_kWh_th_m2_yr";
    const coldMetric = "cold_peak_W_th_m2";
    const pairedMetric = "paired_regener_GWh_th";
    const vintages = [...new Set(heating.vintage.map(({ group }) => group))]
      .filter((group) => group !== "Unknown");
    const byCohort = new Map(heating.vintage.map((row) => [`${row.year}|${row.group}|${row.metric}`, row]));
    const record = (year, group, metric) => byCohort.get(`${year}|${group}|${metric}`);
    const series = (year, metric, name, color, source = "modeled") => ({
      id: `${year}-${metric}-${source}`, name, color,
      data: vintages.map((vintage) => {
        const row = record(year, vintage, metric);
        const paired = record(year, vintage, pairedMetric);
        if (peak) return { value: row.median, row };
        if (paired.paired_era_m2 > 0) return { value: paired[source] * 1e6 / paired.paired_era_m2 };
        return { value: source === "modeled" ? row?.area_weighted_mean : null };
      }),
    });
    const design = t("模型设计供暖功率（本模型，−4.3°C 工况）", "Design heating power (ours, −4.3°C)");
    const cold = t("冷日实得峰值（本模型，<2°C）", "Cold-day peak (ours, <2°C)");
    const bars = peak ? [
      series(2024, "nameplate_W_th_m2", `2024 · ${design}`, "#6d28d9"),
      series(2024, coldMetric, `2024 · ${cold}`, "#be123c"),
      series(2050, "nameplate_W_th_m2", `2050 · ${design}`, "#a78bfa"),
      series(2050, coldMetric, `2050 · ${cold}`, "#fb7185"),
    ] : [
      series(2024, euiMetric, validationWeatherRun(), "#2563a0"),
      series(2024, euiMetric, t("沃州 RegEner（与 2024 年建筑匹配）", "Vaud RegEner (matched to 2024 buildings)"), "#b7791f", "observed"),
      series(2050, euiMetric, validationFutureRun(), "#7da9d7"),
      series(2050, euiMetric, t("沃州 RegEner（与 2050 年建筑匹配）", "Vaud RegEner (matched to 2050 buildings)"), "#e5ba75", "observed"),
    ];
    const qb = heating.matched_qbuildings.find((row) => row.metric === (peak ? coldMetric : euiMetric)).observed;
    const sia = heating.sizing[0].band_W_m2;
    const unit = peak ? "Wₜₕ/m²" : "kWhₜₕ/(m²·yr)";
    const chart = peak ? t("各建造年代的设计供暖功率与冷日峰值", "Design heating power and cold-day peaks by vintage")
      : t("各建造年代年供暖强度", "Annual heating intensity by vintage");
    const max = niceMax(Math.max(qb, ...(peak ? sia : []), ...bars.flatMap(({ data }) => data.map(({ value }) => value ?? 0))) * 1.04);
    const frame = methodFrame("validation-heating-chart", chart, 264, vintages.length, max,
      { left: 54, right: 10, bottom: 62, minWidth: 445 });
    const { svg, x, y, xMax } = frame;
    const qbLabel = t("QBuildings 中位数", "QBuildings median");
    const siaLabel = t("SIA 384/2 常见设计范围", "SIA 384/2 typical range");
    const benchmark = { id: "qbuildings", type: "line", name: `${qbLabel} (${fmt(qb)} ${unit})`, stroke: "#334155", dash: "4 4", strokeWidth: 1 };
    const band = { id: "sia", type: "window", name: `${siaLabel} (${validationRange(sia, 0)} ${unit})`, fill: "#f1f0ed" };
    if (peak) svg.appendChild(svgEl("rect", {
      x: x(0), y: y(sia[1]), width: x(xMax) - x(0), height: y(sia[0]) - y(sia[1]), fill: band.fill,
    }));
    methodGrid(frame, [], { yTitle: unit, formatY: fmtInt });
    const bw = (x(1) - x(0) - 6) / bars.length;
    vintages.forEach((vintage, i) => {
      const label = vintage === "Avant 1919" ? "≤1918" : vintage;
      svg.appendChild(svgEl("text", {
        x: x(i + 0.5), y: y(0) + 17 + 16 * (i % 2), "text-anchor": "middle", fill: "#486062",
      }, label));
      bars.forEach(({ data, color, name }, j) => {
        const { value, row } = data[i];
        if (!Number.isFinite(value)) return;
        const bar = svgEl("rect", {
          x: x(i + 0.5) + (j - bars.length / 2) * bw, y: y(value), width: bw - 1, height: y(0) - y(value), fill: color,
        });
        const iqr = row ? t("；四分位区间 {0}", " · IQR {0}", validationRange([row.q25, row.q75])) : "";
        bar.appendChild(svgEl("title", {}, `${label} · ${name} · ${fmt(value)} ${unit}${iqr}`));
        svg.appendChild(bar);
      });
    });
    svg.appendChild(svgEl("line", {
      x1: x(0), x2: x(xMax), y1: y(qb), y2: y(qb), ...strokeAttrs(benchmark),
    }));
    methodLegend("validation-heating-legend", [...bars.map(barMark), benchmark, ...(peak ? [band] : [])]);
    $("#validation-heating-note").textContent = peak
      ? t("每根柱显示同一建造年代建筑的中位数。模型设计供暖功率按室外 −4.3°C、室内 20°C 计算（C）。冷日峰值取日均室外温度低于 2°C 的日子里实际提供的最大供暖功率（P）。虚线是 QBuildings 中位数（S），阴影是设计参考范围（P）。",
        "Bars show medians by building vintage. Design heating power assumes −4.3°C outdoors and 20°C indoors (C). Cold-day peaks use the highest delivered load on days averaging below 2°C (P). The dashed line shows the QBuildings median (S). Shading marks the design range (P).")
      : t("模拟和 RegEner 对比时，用同一批建筑的供暖量除以这些建筑的加权面积。没有对应数据时，模拟值采用该年代的全部样本。2005 年后建成的建筑，单位面积的热损失系数由 1.52 降至 0.83 W/(m²·K)。Cozza 等（2020）发现，瑞士住宅的供暖和热水实际能耗相对理论值的偏差中位数为 {0}。",
        "Matched bars use the same buildings and weighted floor area. For groups without matches, the model bar uses the full group. Assumed heat loss per unit area falls from 1.52 to 0.83 W/(m²·K) for buildings built after 2005. Cozza et al. (2020) found a median actual-to-theoretical gap of {0} for Swiss space and water heating.",
        validationSigned(heating.cozza.median_actual_vs_theoretical_pct));
  }

  function renderValidationEkz({ ekz }) {
    const mode = state.validation.ekz;
    const selector = $("#validation-ekz-day");
    selector.hidden = mode === "hp";
    const { model, field, reference } = validationColors;
    const pair = (row, format) => t("{0} 对 {1}", "{0} vs {1}", format(row.modeled), format(row.observed));
    let lines, options, metrics, note, title;
    if (mode === "hp") {
      const { groups, temperature_bins: bins, scop } = ekz.hp;
      const types = ["SFH", "MFH"];
      const sample = (type) => groups.find(({ dwelling_type }) => dwelling_type === type);
      lines = types.flatMap((type, i) => {
        const data = bins.filter(({ dwelling_type }) => dwelling_type === type);
        const name = i ? t("多户住宅", "Multi-family") : t("独栋住宅", "Single-family");
        const color = i ? reference : model;
        return [
          { name: t("2024 年{0}热泵（本模型）", "2024 {0} heat pumps (ours)", name), color, data: data.map((bin) => bin.modeled) },
          { name: t("EKZ {0}热泵（{1} 块电表）", "EKZ {0} heat pumps ({1} meters)", name, sample(type).annual.n_EKZ_meters),
            color: i ? "#7e675d" : field, dash: "4 3", data: data.map((bin) => bin.observed) },
        ];
      });
      const ticks = bins.filter(({ dwelling_type }) => dwelling_type === "SFH").map(({ low_C, high_C }, i, arr) => [
        i, i === 0 ? `<${high_C}` : i === arr.length - 1 ? `≥${low_C}` : `${low_C}–${high_C}`,
      ]);
      title = t("热泵日用电量与室外温度", "Daily heat pump electricity by outdoor temperature");
      options = {
        ticks, unit: t("室外温度范围（°C）· 每户日用电量（kWhₑ）", "Outdoor temperature bins (°C) · kWhₑ/dwelling/day"),
        tooltipTitle: (i) => `${ticks[i][1]}°C`, formatValue: (v) => fmt(v, 2),
      };
      metrics = [
        [t("冷日（<2°C）功率第 95 百分位，按户数加权（kWₑ/户）", "Dwelling-weighted cold-day P95 (<2°C, kWₑ/dwelling)"),
          types.map((type, i) => {
            const peak = sample(type).cold_p95_kW_e_dw;
            const name = i ? t("多户住宅", "Multi-family") : t("独栋住宅", "Single-family");
            return `${name} ${pair(peak, (v) => fmt(v, 3))} (${validationSigned(peak.signed_error_pct)})`;
          }).join(" · ")],
        [t("供暖季性能系数（本模型）", "Heating SCOP (ours)"), scop.map((row) => `${row.year} · ${fmt(row.fleet_SCOP, 2)}`).join(" / ")],
        [t("OST/WPZ 实测供暖季性能系数", "OST/WPZ field SCOP"), validationRange(Object.values(scop[0].tolerance))],
      ];
      note = t("用 EKZ 热泵电表的读数减去夏季热水用电，估算供暖用电。模拟和实测均用总功率除以总户数，Kloten 的气温与各时段的开始时间对齐。若每块电表权重相同，冷日用电功率的第 95 百分位为独栋住宅 {0}、多户住宅 {1} kWₑ/户。2050 年建筑供暖季性能系数的第 75 百分位为 {2}。",
        "EKZ space-heating electricity is estimated by subtracting summer hot-water use from dedicated heat pump meter readings. Both datasets divide total power by the number of dwellings. Kloten weather is aligned to interval starts. Weighting each EKZ meter equally gives a cold-day 95th percentile of {0} for single-family and {1} kWₑ/dwelling for multi-family homes. The 2050 building SCOP is {2} at the 75th percentile.",
        ...types.map((type) => fmt(sample(type).cold_p95_kW_e_dw_meter_equal.observed, 4)),
        fmt(scop.find(({ year }) => year === 2050).building_SCOP.q75, 2));
    } else {
      const profile = ekz.mfh_profiles[2024][mode];
      const day = profile[selector.value];
      const annual = ekz.annual_mfh[2024];
      const future = ekz.annual_mfh[2050].modeled_kWh_dw;
      const quantiles = (row) => ["p05", "q25", "median", "q75", "p95"].map((key) => fmtInt(row[key])).join(" / ");
      const n = annual.n_EKZ_active;
      lines = [
        { name: t("2024 年公寓户内用电（本模型）", "2024 apartment electricity (ours)"), color: model,
          data: day.modeled_P_over_mean_96, raw: day.modeled_kW_dw_96 },
        { name: t("EKZ 实测（{0} 户瑞士公寓）", "EKZ meters ({0} Swiss apartments)", n), color: field,
          data: day.reference_P_over_mean_96, raw: day.reference_kW_dw_96 },
      ];
      title = t("15 分钟公寓用电曲线", "Quarter-hour apartment load profile");
      options = {
        holdLast: true, ticks: validationDayTicks, unit: t("当地时间 · 功率 / 日均功率", "Local time · power / daily mean power"),
        formatY: (v) => fmt(v, 1), tooltipTitle: validationClock,
        formatValue: (v, i, line) => t("{0}×（{1} kW/户）", "{0}× ({1} kW/dwelling)", fmt(v, 2), fmt(line.raw[i], 3)),
      };
      metrics = [
        [t("年用电量 (kWh/户)", "Annual electricity (kWh/dwelling)"),
          t("本模型均值：2024 年 {0}，2050 年 {1}。EKZ 中位数 {2}，均值 {3}。", "Model means are {0} (2024) and {1} (2050). The EKZ median is {2} and the mean is {3}.",
            fmtInt(annual.modeled_kWh_dw.mean), fmtInt(future.mean), fmtInt(annual.observed_kWh_dw.median), fmtInt(annual.observed_kWh_dw.mean))],
        [t("各户年用电量的分位数（本模型，kWh/户）", "Modeled individual-dwelling quantiles (kWh/dwelling)"),
          t("第 5 / 25 / 50 / 75 / 95 百分位。2024 年：{0}。2050 年：{1}。",
            "P05 / P25 / P50 / P75 / P95. 2024 · {0}. 2050 · {1}.",
            quantiles(annual.modeled_kWh_dw), quantiles(future))],
        [t("17:00–21:00 用电占比", "17:00–21:00 share"), pair(day.evening_17_21_pct, validationPercent)],
        [t("每周峰值与平均功率之比", "Weekly peak-to-average ratio"), pair(profile.weekly_peak_mean, (v) => fmt(v, 2))],
      ];
      if (isPublic()) {
        note = "The synthetic residential load profiles produce a somewhat sharper evening peak than the EKZ aggregate meter benchmark, reflecting lower diversity across the current residential activity templates.";
      } else {
        // @internal-begin
        note = t("本模型复用早期 {0} 户试点家庭的 {1} 天工作日用电曲线循环拼接，导致傍晚高峰比 EKZ 实测更集中。",
          "The model repeats {1}-day blocks of weekday load profiles from {0} pilot households. This produces a sharper evening peak than EKZ records.",
          ekz.replay.donor_households, ekz.replay.replay_days);
        // @internal-end
      }
    }
    lines = lines.map(profileMark);
    methodLineChart("validation-ekz-chart", title, lines, { height: 244, ...options });
    methodLegend("validation-ekz-legend", lines);
    validationMetrics("validation-ekz-metrics", metrics);
    $("#validation-ekz-note").textContent = note;
  }

  function renderValidationSion({ sion }) {
    const protocol = sion.protocols[state.validation.sion];
    const { curve_96: curve, scores, thermal_drop: drop, original_peak_shed: shed,
      n_sion_households: n, alpha_1_0: ideal } = protocol;
    const sources = [
      { name: t("锡永 {0} 户实测", "Sion {0}-home field test", n), color: "#d97706", prefix: "sion", curve,
        reference: t("锡永 {0} 户实测 · 参考日", "Sion {0}-home field test · reference day", n),
        cut: t("锡永 {0} 户实测 · 停机日", "Sion {0}-home field test · cut day", n) },
      { name: t("α=0.25 · 机械恒温阀（本模型）", "α=0.25 · Mechanical TRV (ours)"), color: "#0e7490", prefix: "model", curve,
        reference: t("α=0.25 · 机械恒温阀参考曲线（本模型）", "α=0.25 · TRV reference (ours)"),
        cut: t("α=0.25 · 机械恒温阀停机曲线（本模型）", "α=0.25 · TRV cut (ours)") },
    ];
    if (ideal) sources.push({
      name: t("α=1.0 · 理想温控器（本模型）", "α=1.0 · Ideal thermostat (ours)"), color: "#7c3aed", prefix: "model",
      curve: ideal.curve_96,
      reference: t("α=1.0 · 理想温控器参考曲线（本模型）", "α=1.0 · Ideal thermostat reference (ours)"),
      cut: t("α=1.0 · 理想温控器停机曲线（本模型）", "α=1.0 · Ideal thermostat cut (ours)"),
    });
    const lines = sources.flatMap(({ color, prefix, curve: values, reference, cut }) => [
      { name: reference, color, dash: "4 3", data: values[`${prefix}_reference_normalized`] },
      { name: cut, color, data: values[`${prefix}_cut_normalized`] },
    ]).map(profileMark);
    const off = { id: "heating-off", type: "window", name: t("停机时段", "Heating off"), fill: validationColors.cut };
    const windows = [];
    curve.cut_active.forEach((active, i) => {
      if (!active) return;
      if (curve.cut_active[i - 1]) windows[windows.length - 1].to = i + 1;
      else windows.push({ ...off, from: i, to: i + 1 });
    });
    methodLineChart("validation-sion-chart", t("锡永与洛桑停机试验，相对参考日均功率", "Sion and Lausanne heating cuts, normalized power"), lines, {
      height: 244, ticks: validationDayTicks, holdLast: true, windows,
      unit: t("当地时间 · 功率 ÷ 参考日平均功率", "Local time · power / reference day mean"),
      tooltipTitle: validationClock, formatY: (v) => fmt(v, 1), formatValue: (v) => `${fmt(v, 2)}×`,
    });
    methodLegend("validation-sion-legend", [...lines, ...(windows.length ? [off] : [])]);
    const compare = (base, thermostat, field) => [
      `α=0.25: ${base}`, ...(ideal ? [`α=1.0: ${thermostat}`] : []),
      ...(field ? [t("锡永：{0}", "Sion: {0}", field)] : []),
    ].join(" · ");
    const event = "evening_event_recovery_peak_vs_reference_daily_peak";
    const multiple = (value) => `${fmt(value, 2)}×`;
    const minutes = (row) => t("{0} 分钟", "{0} min", Math.abs(row.signed_error));
    const dropRange = (row) => `${fmt(row.median, 2)} / ${fmt(row.p90, 2)} K`;
    validationMetrics("validation-sion-metrics", [
      [t("停机后反弹峰值比", "Rebound peak ratio"), sionReboundText(protocol)],
      [t("18:00 停机时段的峰值削减", "Original-peak shed"), compare(fmtPct(shed.modeled), fmtPct(ideal?.original_peak_shed), fmtPct(shed.observed))],
      [t("停机及恢复期的最高负荷", "Full event + recovery max"),
        compare(multiple(scores[event].modeled), multiple(ideal?.scores[event].modeled), multiple(scores[event].observed))],
      [t("与实测峰值的时差", "Peak timing gap vs Sion"),
        compare(minutes(scores[sionTiming]), ideal && minutes(ideal.scores[sionTiming]))],
      [t("室温下降（中位数 / 第 90 百分位）", "Indoor drop (median / 90th percentile)"),
        compare(dropRange(drop), ideal && dropRange(ideal.thermal_drop))],
    ]);
    const { drop_K, nominal_C_over_UA_h } = sion.cooldown;
    const warmup = ideal ? t("理想温控器在试验前按相同设置预跑 {0} 天。", " The ideal thermostat runs for {0} days before the trial.", ideal.warmup_days) : "";
    $("#validation-sion-note").textContent = t(
      "锡永实测包含启停式热泵和生活热水罐，参考日选用天气相近的另一天。洛桑模拟记录的是热泵供暖压缩机的用电。{0}峰值削减以 18:00 起的停机时段为准，停机和恢复期的最高负荷以参考日全天峰值为基准，反弹峰值则与参考日 18:00–20:00 的平均功率相比。另做的自然降温测试中，没有内部或太阳热量时，两小时室温下降的中位数为 {1} K，名义热时间常数为 {2} 小时（参见 Meister 和 Schilt，2026）。",
      "The Sion field study included on/off heat pumps and hot-water tanks. It used another day with similar weather as the reference. The Lausanne model tracks compressor electricity for space heating.{0} Peak shed uses the cut window starting at 18:00. The event and recovery maximum is relative to the daily reference peak, and the rebound is relative to mean reference power from 18:00 to 20:00. In a separate cooldown test without internal or solar gains, the median two-hour drop is {1} K and the nominal thermal time constant is {2} h (Meister and Schilt, 2026).",
      warmup, fmt(drop_K.median, 2), fmt(nominal_C_over_UA_h.median));
  }

  function renderValidationAblation(ablation) {
    // @internal-begin
    const stageNames = {
      A0_legacy_baseline: t("A0 旧基线", "A0 Legacy baseline"),
      A1_era_repair: t("A1 修正异常建筑面积", "A1 Correct outlier floor areas"),
      A2_renov_ua: t("A2 按翻新情况调整建筑热损失", "A2 Use REAL renovation data to adjust heat loss"),
      A3_heating_season_prod: t("A3 用 48 小时平均气温控制供暖（现行基线）", "A3 Use a 48-hour outdoor average for seasonal heating (current baseline)"),
      A4_no_evening_vent: t("A4 关闭晚间开窗通风（对照）", "A4 Turn off evening airing (comparison)"),
    };
    const columns = [
      ["useful_heat_gwh", t("实际供热量（GWhₜₕ）", "Useful heat (GWhₜₕ)"), 1],
      ["eui_kwh_m2", t("年供暖强度 (kWh/m²)", "EUI (kWh/m²)"), 1],
      ["jun_aug_heat_gwh", t("6–8 月供暖 (GWh)", "Jun–Aug heat (GWh)"), 1],
      ["win_cool_mwh_e", t("冬季制冷 (MWhₑ)", "Winter cooling (MWhₑ)"), 1],
      ["max_15min_heat_ramp_mw_th", t("15 分钟内供暖功率最大增量（MWₜₕ）", "Largest 15-minute heating increase (MWₜₕ)"), 1],
      ["winter_2h_sync_cold19_dwkh", t("冬季停机 2 小时后低于 19°C 的冷暴露（千户·K·h）", "Exposure below 19°C after a 2-hour winter cut (thousand dwelling·K·h)"), 1000],
      ["summer_base_hot28_dwkh", t("夏季超过 28°C 的热暴露（千户·K·h）", "Summer exposure above 28°C (thousand dwelling·K·h)"), 1000],
    ];
    const a3 = ablation.findIndex(({ stage }) => stage === "A3_heating_season_prod");
    const a4 = ablation.find(({ stage }) => stage === "A4_no_evening_vent");
    $("#validation-ablation").innerHTML = methodTable([t("阶段", "Stage"), ...columns.map(([, label]) => label)],
      ablation.map((row) => [stageNames[row.stage], ...columns.map(([key, , scale]) => fmt(row[key] / scale))]), a3);
    const change = (key, digits) => {
      const value = 100 * (a4[key] / ablation[a3][key] - 1);
      return `${fmtSign(value, digits).replace("-", "−")}%`;
    };
    $("#validation-ablation-note").textContent = t(
      "基线假设有人在家时，晚间开窗每小时额外换气 0.25 次。关闭晚间开窗通风后，全年供暖量变化 {0}，冬季同步停机 2 小时后的冷暴露变化 {1}，夏季评估周的热暴露变化 {2}。",
      "The baseline adds 0.25 air changes per hour when homes are occupied in the evening. Turning off this airing changes annual heating by {0}, cold exposure after a synchronized 2-hour winter cut by {1}, and heat exposure in the summer assessment week by {2}.",
      change("useful_heat_gwh", 1), change("winter_2h_sync_cold19_dwkh", 0), change("summer_base_hot28_dwkh", 0));
    // @internal-end
  }

  function renderValidationDiagnostics({ ablation, pv, cooling }) {
    if (!isPublic()) renderValidationAblation(ablation);
    const { hindcast, vaud, production_PV50: future } = pv;
    $("#validation-pv").innerHTML = methodTable([
      t("对象", "Case"), t("按装机运行时长折算（kWh/kWp）", "Yield adjusted for time in service (kWh/kWp)"),
      t("按年末装机容量计算（kWh/kWp）", "Yield per year-end capacity (kWh/kWp)"), t("自用率", "Self-consumption"),
    ], [
      [validationWeatherRun(), fmtInt(hindcast.yield_exposure_kWh_kWp),
        fmtInt(hindcast.yield_year_end_kWh_kWp), validationPercent(hindcast.self_consumption_pct)],
      [t("2024 沃州 27 市镇全行业", "2024 Vaud 27 communes, all sectors"), fmtInt(vaud.yield_approx_midyear_kWh_kWp.value),
        fmtInt(vaud.yield_year_end_kWh_kWp), validationPercent(vaud.self_consumption_pct)],
      [t("2024 瑞士联邦能源局全国统计", "2024 SFOE national"), "—", fmtInt(pv.comparisons.SFOE_2024_compare_yield.observed), "—"],
      [validationFutureRun(), fmtInt(future.yield_exposure_kWh_kWp), fmtInt(future.yield_year_end_kWh_kWp),
        validationPercent(future.self_consumption_pct)],
    ]);
    $("#validation-pv-note").textContent = isPublic()
      ? "The 2024 Lausanne synthetic building stock records all rooftop solar capacity at the earliest installation date, so later additions may count too early. The 2050 projection uses typical Lausanne weather and 50% of suitable roof area. Vaud uses midyear capacity to estimate annual average capacity."
      : t(
      "PopSynth 把每栋建筑的全部光伏容量记在最早的安装日期，后续扩容有可能被提前计入 2024 年的发电量。模拟根据建筑编号分配 {0} 种朝向（南向、西南向、东西向），2050 年采用 PV50 情景和 TMYx 典型气象年。沃州用年中装机容量估算全年平均容量。Walch 等（2021）的平屋顶发电量估计比实测高 {1}%。",
      "PopSynth assigns a building’s total PV capacity to its earliest installation date, so later additions may count too early in the 2024 run. The model assigns one of {0} orientations (south, southwest and east–west) from the building ID. The 2050 run uses the PV50 scenario and typical-year TMYx weather. Vaud uses midyear capacity as a proxy for the annual average. Walch et al. (2021) estimated {1}% more annual generation than measured on flat roofs.",
      Object.keys(pv.orientations).length, pv.walch.Aargau_16_roofs_annual_bias_pct);

    const { passive, full_reversible_HP: full, legacy_A0: legacy } = cooling;
    const exposure = (row) => fmt(row.above_28_occupied_dwelling_K_h / 1e6, 2);
    $("#validation-cooling").innerHTML = methodTable([
      t("情景", "Case"), t("年制冷用电 (GWhₑ)", "Annual cooling (GWhₑ)"),
      t("6–8 月供暖 (GWhₜₕ)", "June–August heating (GWhₜₕ)"),
      t("有人在家且室温超过 28°C 的热暴露（百万户·K·h）", "Occupied exposure above 28°C (million dwelling·K·h)"),
    ], [
      [t("关闭制冷和夏季供暖（本模型）", "Free-running (no cooling or summer heating) (ours)"),
        fmt(passive.annual_cooling_GWh_e, 3), fmt(passive.jja_heating_GWh_th), exposure(passive)],
      [t("2050 年可逆热泵全部用于制冷（本模型）", "2050 cooling with all reversible heat pumps (ours)"),
        fmt(full.cooling_GWh_e, 3), fmt(full.jja_heating_GWh_th), exposure(full)],
    ]);
    $("#validation-cooling-note").textContent = isPublic()
      ? "Both cases use the same 2050 synthetic building stock and typical Lausanne weather. The free-running case starts from June 1 indoor conditions simulated without cooling."
      : t(
      "关闭制冷和夏季供暖的情景，以全年无制冷模拟在 6 月 1 日的室温为起点。修正编号为 {0} 的建筑面积后，用电最多的一栋建筑占总制冷用电的比例从 {1} 降至 {2}。两种情景采用同一批 2050 年建筑和 TMYx 典型气象年。",
      "The free-running scenario starts from the June 1 thermal state of the annual run with cooling off. After correcting floor area for building {0}, the largest single-building share of cooling electricity fell from {1} to {2}. Both cases use the same 2050 building stock and typical-year TMYx weather.",
      legacy.top_building_egid, validationPercent(legacy.top_building_share_pct), validationPercent(full.top_building_share_pct));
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
    const pv = { id: "pv50", name: t("屋顶光伏（50%）", "Rooftop PV (50%)"), type: "area",
      stroke: "#b87a1c", strokeWidth: 2, fill: "#b87a1c29", data: day.arms.baseline.pv_50_mw };
    const styles = {
      baseline: { stroke: "#647279", dash: "5 4", strokeWidth: 1.7 },
      voluntary_dual: { stroke: "#1b8a5a", strokeWidth: 2 },
      direct_2h_sync: { stroke: "#b54826", strokeWidth: 2 },
      direct_2h_staggered: { stroke: "#40648c", strokeWidth: 2 },
      direct_5h: { stroke: "#713348", strokeWidth: 2 },
    };
    const lines = ARMS.map((id) => ({
      id, name: ARM_META[id].label, type: "line", ...styles[id], data: day.arms[id][field],
    }));
    const mode = state.method.hvacMode;
    const modeLabel = $(`#method-day-mode-tabs [data-value="${mode}"]`).textContent;
    const visible = lines.filter(({ id }) => id === "baseline" || id === mode || mode === "all");
    const windows = Object.values(METHOD_WINDOWS);
    const yMax = niceMax(Math.max(...[pv, ...lines].flatMap(({ data }) => data)) * 1.06, 0.1);
    $("#method-day-caption").textContent = t("{0} · {1} · {2}°C · {3}与光伏发电 · {4}", "{0} · {1} ({2}°C) · {3} and PV generation · {4}", day.date, winter ? t("评估周日均室外温度最低日", "Lowest daily mean outdoor temperature in the week") : t("评估周日均室外温度最高日", "Highest daily mean outdoor temperature in the week"), fmt(day.mean_t_out_C, 1), description, modeLabel);
    const options = methodDayOptions(day, windows);
    methodLineChart("method-day-chart", t("{0}与光伏发电 · {1}", "{0} and PV generation · {1}", description, modeLabel),
      [pv, ...visible.slice(1), visible[0]], {
        ...options, yMax, tooltipLines: [...visible, pv],
        tooltipTitle: (i) => t("{0} · 室外 {1}°C", "{0} · Outdoors {1}°C", options.tooltipTitle(i), fmt(day.arms.baseline.t_out_C[i], 1)),
      });
    methodLegend("method-day-legend", [...visible, pv, ...windows]);
  }

  function methodSurveyBars(id, label, categories, series) {
    const frame = methodFrame(id, label, 201, categories.length, 1, { left: 62, right: 10, top: 16, bottom: 27 });
    methodGrid(frame, categories.map((name, i) => [i + 0.5, name]), { yTitle: t("受访者占比 (%)", "Share of respondents (%)"), formatY: (v) => fmtPct(v, 0) });
    const { svg, x, y } = frame;
    const bw = Math.min(27, (x(1) - x(0) - 16) / series.length);
    for (let i = 0; i < categories.length; i++) {
      series.forEach(({ data, color, name }, j) => {
        const value = data[i];
        if (!Number.isFinite(value)) return;
        const bar = svgEl("rect", {
          x: x(i + 0.5) + (j - series.length / 2) * bw, y: y(value),
          width: bw - 2, height: y(0) - y(value), fill: color,
        });
        bar.appendChild(svgEl("title", {}, `${categories[i]} · ${name} · ${fmtPct(value)}`));
        svg.appendChild(bar);
      });
    }
    const legend = document.createElement("div");
    legend.id = `${id}-legend`;
    legend.className = "legend-row";
    frame.box.appendChild(legend);
    methodLegend(legend, series.map(barMark));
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
    // @internal-begin
    const trajectories = state.core.meta.appliance_trajectories_per_season || {};
    $("#method-replay-summary").textContent =
      t("GMM 读取 13 项社会人口学输入，下游加入聚类标签形成 14 项。16 户洛桑住户各生成 10 条随机轨迹，冬季 {0} 条、春季 {1} 条。夏季采用对齐星期的春季回放。", "The GMM takes 13 demographic features. The occupancy and appliance models also receive the derived cluster label. Each of 16 Lausanne households has 10 stochastic profiles, with {0} winter and {1} spring profiles. Summer uses spring profiles aligned by weekday.", fmtInt(trajectories.winter), fmtInt(trajectories.spring));
    // @internal-end
  }

  function renderWetDay() {
    const day = state.core.method_reference.single_day_demo.non_hvac_day;
    if (!day) return;
    const base = day.arms.baseline;
    const stacked = state.method.wetBasis === "stacked";
    const mode = state.method.wetMode;
    const quantity = stacked ? "non_hvac_mw" : "wet_mw";
    const dry = { id: "baseload", name: t("基础负荷", "Baseload"), type: "area", data: base.base_dry_mw,
      fill: "#CFD8E1", stroke: "#526778", strokeWidth: 2 };
    const baseline = { id: "baseline", name: t("基准湿家电", "Baseline wet appliances"), type: "area",
      fill: "#9AC4DF", stroke: "#1D4E73", dash: "5 4", strokeWidth: 1.8,
      data: base[quantity], lower: stacked ? dry.data : undefined };
    const voluntary = { id: "voluntary_dual", name: t("自愿", "Voluntary"), type: "line",
      stroke: "#127A4D", dash: "2 3", strokeWidth: 2, linecap: "round", data: day.arms.voluntary_dual[quantity] };
    const direct = { id: "direct_2h_staggered", name: t("强制直控", "Direct"), type: "line",
      stroke: "#B54826", strokeWidth: 2.2, data: day.arms.direct_2h_staggered[quantity] };
    const responses = { voluntary: [voluntary], direct: [direct], both: [voluntary, direct] }[mode];
    const baseSeries = stacked ? [dry] : [];
    const windows = [METHOD_WINDOWS.solar, METHOD_WINDOWS.evening];
    const yMax = niceMax(Math.max(...[baseline, voluntary, direct].flatMap(({ data }) => data)) * 1.06, 0.1);
    $("#method-nonhvac-caption").textContent = stacked
      ? t("{0} · 春季直控移峰变化最大日。每条曲线都包含同一基础负荷，蓝色区域表示基准湿家电用电。",
        "{0} · Spring day with the largest direct-control shift. Each curve includes the same baseload. The blue band shows baseline wet-appliance demand.", day.date)
      : t("{0} · 春季直控移峰变化最大日。曲线从零绘制湿家电功率，蓝色区域表示基准用电。",
        "{0} · Spring day with the largest direct-control shift. Wet-appliance power is plotted from zero. The blue area shows baseline demand.", day.date);
    const schedules = [baseline, ...responses];
    const options = methodDayOptions(day, windows);
    const tooltipLines = [...baseSeries, ...schedules];
    methodLineChart("method-nonhvac-chart",
      stacked ? t("基础负荷上叠加湿家电功率", "Wet-appliance power stacked on baseload")
        : t("仅看湿家电功率", "Wet-appliance power only"),
      [...baseSeries, ...responses, baseline], {
        ...options, yMax, tooltipLines,
        formatValue: (value, i, line) => stacked && line !== dry
          ? t("总负荷 {0} · 其中湿家电 {1}", "Total {0} · Wet appliances {1}",
            options.formatValue(value), options.formatValue(day.arms[line.id].wet_mw[i]))
          : options.formatValue(value),
      });
    methodLegend("method-nonhvac-legend", [...tooltipLines, ...windows]);
  }

  init();
})();
