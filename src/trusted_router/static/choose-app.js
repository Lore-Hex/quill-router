(() => {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";
  const CATALOG_URL = "/choose/catalog.json";
  const VALUE_PRICE_LIMIT = 300_000; // Microdollars per million, 25% input / 75% output.
  function displayLevelOf(level) {
    return Number.isInteger(level) && level > 0 && level <= 4 ? level : 0;
  }

  const DISPLAY_NAMES = ["Unranked", "C: Efficient", "B: Professional", "A: Advanced", "AAA: SOTA"];
  const CURVE = 0.24;
  const VERTICES = {
    quality: { x: 500, y: 74 },
    cost: { x: 92, y: 757 },
    speed: { x: 908, y: 757 },
  };
  const QUALITY_LEVELS = [
    { key: "simple", label: "All tiers", detail: "Graded models", floor: 1 },
    { key: "balanced", label: "Balanced", detail: "Professional+", floor: 2 },
    { key: "smart", label: "Smart", detail: "Advanced+", floor: 3 },
    { key: "frontier", label: "SOTA", detail: "SOTA only", floor: 4 },
  ];
  const METRICS = [
    { key: "ttlt", label: "Full answer", detail: "Est. TTLT · 1K tokens" },
    { key: "ttft", label: "First token", detail: "Median TTFT" },
  ];
  function speedLevels() {
    const full = state.metric === "ttlt";
    return [
      { key: "realtime", label: "Quick", detail: full ? "Up to 10 s" : "Up to 500 ms", limit: full ? 10000 : 500 },
      { key: "seconds", label: "Responsive", detail: full ? "Up to 30 s" : "Up to 2 s", limit: full ? 30000 : 2000 },
      { key: "relaxed", label: "Relaxed", detail: full ? "Up to 60 s" : "Up to 5 s", limit: full ? 60000 : 5000 },
      { key: "any", label: "Any", detail: "No limit", limit: null },
    ];
  }
  const EXAMPLES = [
    "Refactor a React component and write tests",
    "Extract invoice fields into JSON",
    "Analyze a hard proof",
    "Run an interactive support chat",
  ];
  const TASK_KEYWORDS = {
    frontier: ["proof", "theorem", "research", "novel", "architect", "distributed", "rigorous", "cryptograph"],
    smart: ["code", "debug", "refactor", "analyze", "reason", "plan", "implement", "review", "math", "legal"],
    balanced: ["summar", "rewrite", "draft", "translate", "explain", "outline", "classif", "extract"],
  };
  const DOMAIN_KEYWORDS = {
    coding: ["code", "debug", "refactor", "react", "javascript", "typescript", "python", "sql", "test", "api"],
    math: ["math", "theorem", "proof", "equation", "algebra", "calculus"],
    vision: ["image", "photo", "ocr", "screenshot", "diagram", "visual"],
    reasoning: ["reason", "strategy", "plan", "analyze", "decision", "legal"],
    writing: ["write", "draft", "rewrite", "essay", "blog"],
  };
  const SPEED_KEYWORDS = {
    realtime: ["real time", "realtime", "interactive", "chat", "autocomplete", "voice", "live"],
    any: ["overnight", "batch", "offline", "nightly", "background"],
    relaxed: ["deep", "thorough", "report", "agent"],
  };
  const PRIVACY_COPY = {
    4: {
      title: "Trusted operators only",
      body: "Confidential routes from operators reviewed for physical security and reliability.",
    },
    0: {
      title: "Open upstream routing",
      body: "The gateway remains attested and stores no prompt or output. Upstream retention follows the exact provider route shown.",
    },
    2: {
      title: "Provider policy filter",
      body: "These providers commit to zero retention. That alone does not verify how they run inference.",
    },
    3: {
      title: "Confidential",
      body: "Every displayed endpoint requires verified provider confidential compute, end-to-end encryption and explicit zero data retention.",
    },
  };

  const DEFAULT_MIX = { quality: 0.34, cost: 0.33, speed: 0.33 };
  const state = {
    catalog: null,
    privacy: 0,
    quality: "simple",
    speed: "any",
    metric: "ttlt",
    finishWeight: 0.6,
    domain: null,
    byPosition: false,
    selected: null,
    comparison: null,
    preference: DEFAULT_MIX,
    dragging: false,
  };

  const dom = {};

  function byId(id) {
    return document.getElementById(id);
  }

  function htmlElement(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function svgElement(tag, attributes = {}) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [name, value] of Object.entries(attributes)) {
      node.setAttribute(name, String(value));
    }
    return node;
  }

  function safeUrl(value) {
    try {
      const url = new URL(String(value));
      return url.protocol === "https:" ? url.href : null;
    } catch (_error) {
      return null;
    }
  }

  function finiteNumber(value) {
    if (value == null || value === "") return null;
    const number = Number(value);
    return Number.isFinite(number) ? number : null;
  }

  function validEndpoint(endpoint) {
    return endpoint
      && typeof endpoint.provider === "string"
      && typeof endpoint.provider_name === "string"
      && typeof endpoint.usage_type === "string"
      && Number.isInteger(endpoint.privacy_tier)
      && Number.isInteger(endpoint.prompt_price_microdollars_per_million_tokens)
      && Number.isInteger(endpoint.completion_price_microdollars_per_million_tokens)
      && endpoint.prompt_price_microdollars_per_million_tokens >= 0
      && endpoint.completion_price_microdollars_per_million_tokens >= 0;
  }

  function normalizeCatalog(payload) {
    if (!payload || !Array.isArray(payload.models) || !Array.isArray(payload.routes)) {
      throw new Error("The model catalog returned an invalid response.");
    }
    const models = payload.models.map((model) => {
      const score = finiteNumber(model?.quality?.score);
      const endpoints = Array.isArray(model?.endpoints) ? model.endpoints.filter(validEndpoint).map((endpoint) => {
        // An old tier number alone is not evidence of verified inference.
        if (endpoint.privacy_tier < 3 || isConfidential(endpoint)) return endpoint;
        return { ...endpoint, privacy_tier: endpoint.zero_data_retention === true ? 2 : 0 };
      }) : [];
      const unranked = model?.quality === null;
      if (!model || typeof model.id !== "string" || typeof model.name !== "string" || !endpoints.length
        || (!unranked && (!model.quality?.tier || !Number.isInteger(score) || score < 1 || score > 4))) {
        return null;
      }
      // The grade drives only the picker. Never rewrite the catalog's route tier.
      const grade = displayLevelOf(payload.picker_grades?.[model.id]) || displayLevelOf(score);
      return { ...model, grade, endpoints, eci: finiteNumber(payload.picker_eci?.[model.id]) };
    }).filter(Boolean);
    if (!models.length) throw new Error("No comparable routes are currently available.");

    const routes = payload.routes.filter((route) => {
      if (!route
        || typeof route.id !== "string"
        || !Number.isInteger(route.min_privacy_tier)
        || typeof route.description !== "string") return false;
      if (route.pricing_mode === "component_usage") return true;
      return route.pricing_mode === "selected_route" && [
        route.prompt_price_min_microdollars_per_million_tokens,
        route.prompt_price_max_microdollars_per_million_tokens,
        route.completion_price_min_microdollars_per_million_tokens,
        route.completion_price_max_microdollars_per_million_tokens,
      ].every((price) => Number.isInteger(price) && price >= 0);
    });
    if (!routes.length) throw new Error("The routing catalog is currently unavailable.");
    const decisions = Array.isArray(payload.decisions) ? payload.decisions.filter((item) =>
      typeof item?.id === "string" && item.id && ["client", "host"].includes(item.timing_scope)
      && Number.isFinite(item.decision_ms) && item.decision_ms > 0
      && Number.isFinite(item.usd_per_1k_decisions) && item.usd_per_1k_decisions > 0) : [];
    const highlights = Array.isArray(payload.picker_highlights) ? payload.picker_highlights : [];
    const priority = new Map(highlights.map((id, index) => [id, index]));
    // Count measured model/provider pairs before grading or shortlisting.
    // Credits and BYOK can both advertise the same provider's timing.
    const coverage = {};
    for (const { key } of METRICS) {
      let pairs = 0;
      let measured = 0;
      for (const model of models) {
        const hosts = new Set(model.endpoints.filter((e) => routeTime(e, key)).map((e) => e.provider));
        pairs += hosts.size;
        if (hosts.size) measured++;
      }
      coverage[key] = `Catalog: ${pairs} timed route${pairs === 1 ? "" : "s"} across ${measured} chat model${measured === 1 ? "" : "s"}`;
    }
    return { ...payload, models: models.filter((m) => m.grade), routes, decisions, priority, coverage };
  }

  function isConfidential(endpoint) {
    return endpoint.confidential_compute === true && endpoint.e2ee === true && endpoint.zero_data_retention === true;
  }

  function endpointsFor(model) {
    return model.endpoints.filter((endpoint) => {
      if (state.privacy === 4) return endpoint.privacy_tier === 4 && isConfidential(endpoint);
      if (state.privacy === 1) return endpoint.stores_content === false;
      if (state.privacy === 2) return endpoint.zero_data_retention === true;
      if (state.privacy === 3) return isConfidential(endpoint);
      return true;
    });
  }

  function routePrice(endpoint) {
    return Math.round(
      endpoint.prompt_price_microdollars_per_million_tokens * 0.25
      + endpoint.completion_price_microdollars_per_million_tokens * 0.75,
    );
  }

  function routeTime(endpoint, metric) {
    const data = endpoint.performance;
    const value = metric === "ttft" ? data?.p50_ttft_ms : data?.estimated_ttlt_ms;
    return Number.isFinite(value) && value > 0 ? value : null;
  }

  function speedText(facts) {
    if (!facts.fastest) return state.metric === "ttft" ? "TTFT not measured" : "Task time unavailable";
    const { endpoint } = facts.fastest;
    const first = routeTime(endpoint, "ttft");
    const full = routeTime(endpoint, "ttlt");
    const parts = [];
    if (first) parts.push(`${first} ms TTFT`);
    if (full) parts.push(`~${(full / 1000).toFixed(1)} s TTLT (1K)`);
    if (state.metric === "ttlt") parts.reverse();
    return `${parts.join(" · ")} via ${endpoint.provider_name}`;
  }
  function modelFacts(model) {
    if (!model) return null;
    const { limit } = speedLevel();
    let fastest = null;
    const endpoints = endpointsFor(model).filter((endpoint) => {
      const ms = routeTime(endpoint, state.metric);
      if (limit !== null && (ms === null || ms > limit)) return false;
      if (ms !== null && (!fastest || ms < fastest.ms)) fastest = { endpoint, ms };
      return true;
    });
    if (!endpoints.length) return null;
    if (!model.quality && !model.client_test_only && !endpoints.some((e) => routeTime(e, "ttft") || routeTime(e, "ttlt"))) return null;
    const pricedEndpoint = [...endpoints].sort((left, right) => routePrice(left) - routePrice(right))[0];
    return {
      model,
      endpoints,
      pricedEndpoint,
      blendedPrice: routePrice(pricedEndpoint),
      fastest,
    };
  }

  function qualityLevel() {
    return QUALITY_LEVELS.find((level) => level.key === state.quality) || QUALITY_LEVELS[1];
  }

  function speedLevel() {
    return speedLevels().find((level) => level.key === state.speed);
  }

  function passesRequirements(facts) {
    return facts.model.grade >= qualityLevel().floor;
  }

  // Midranks keep ties together and prevent one outlier compressing the field.
  function lowerIsBetter(values) {
    const sorted = values.sort((a, b) => a - b);
    const scores = new Map();
    for (let i = 0; i < sorted.length;) {
      let end = i + 1;
      while (sorted[end] === sorted[i]) end += 1;
      scores.set(sorted[i], 1 - (i + end) / (2 * sorted.length));
      i = end;
    }
    return scores;
  }

  // Anchor each unit to its measured fastest decile, not the single fastest outlier.
  function scale(samples) {
    const values = samples.filter((v) => v > 0).sort((a, b) => a - b);
    const reference = values[Math.floor(values.length / 10)];
    return (value) => value === 0 ? 1 : Math.min(1, reference / value);
  }

  function fastestStart(facts) {
    let start = facts.fastest.endpoint;
    for (const endpoint of facts.endpoints) {
      const ms = routeTime(endpoint, "ttft");
      if (ms && ms < (routeTime(start, "ttft") ?? Infinity)) start = endpoint;
    }
    return start;
  }

  function speedScores(timed) {
    const first = scale(timed.map((f) => routeTime(fastestStart(f), "ttft")));
    const last = scale(timed.map((f) => routeTime(f.fastest.endpoint, "ttlt")));
    // TTLT already includes startup. Blend dimensionless scores, never add the times.
    return (endpoint) => {
      const ms = routeTime(endpoint, "ttft");
      if (state.metric === "ttft") return first(ms);
      const complete = last(routeTime(endpoint, "ttlt"));
      if (!ms || state.finishWeight === 1) return complete;
      return (1 - state.finishWeight) * first(ms) + state.finishWeight * complete;
    };
  }

  function timedOffer(facts, score) {
    let best = null;
    for (const endpoint of facts.endpoints) {
      const ms = routeTime(endpoint, state.metric);
      if (!ms) continue;
      const speed = score(endpoint);
      const compare = best && (routePrice(endpoint) - routePrice(best.endpoint)
        || Number(best.endpoint.usage_type === "Credits") - Number(endpoint.usage_type === "Credits"));
      if (!best || speed > best.speed || (speed === best.speed && (ms < best.ms
          || (ms === best.ms && compare < 0)))) {
        best = { ms, endpoint, speed };
      }
    }
    return best;
  }

  function balance(speed, cost) {
    return (speed ** 2 - cost ** 2) / (speed ** 2 + cost ** 2);
  }

  function rankBalance(speed, affordability) {
    return 0.75 * (2 * speed - 1) + 0.25 * (1 - 2 * affordability);
  }

  function scoreFacts(factsList) {
    const prices = lowerIsBetter(factsList.map((facts) => facts.blendedPrice));
    return factsList.map((facts) => {
      const qualityScore = facts.model.grade / 4;
      const costScore = prices.get(facts.blendedPrice);
      const speedScore = facts.fastest?.speed ?? null;
      const matchScore = (
        qualityScore * state.preference.quality
        + costScore * state.preference.cost
        + (speedScore ?? 0) * state.preference.speed
      );
      return { ...facts, scores: { quality: qualityScore, cost: costScore, speed: speedScore }, matchScore };
    });
  }

  function evaluatedFacts() {
    if (!state.catalog) return [];
    return state.catalog.models.map(modelFacts).filter(Boolean);
  }

  function barycentricPoint(weights) {
    const { quality: a, cost: b, speed: c } = weights;
    // Bend each edge out with the same quadratic used by the pointer inverse.
    const bend = (u, v, w) => u + CURVE * (u * (v + w) - 2 * v * w);
    const left = bend(b, a, c);
    const right = bend(c, a, b);
    return {
      x: VERTICES.quality.x + (VERTICES.speed.x - VERTICES.quality.x) * (right - left),
      y: VERTICES.quality.y + (VERTICES.cost.y - VERTICES.quality.y) * (left + right),
    };
  }

  function pointWeights(x, y) {
    const height = VERTICES.cost.y - VERTICES.quality.y;
    const width = VERTICES.speed.x - VERTICES.cost.x;
    let weights = { quality: 1 / 3, cost: 1 / 3, speed: 1 / 3 };
    // Iteratively undo the small warp, projecting out-of-bounds drags onto the simplex.
    for (let i = 0; i < 16; i++) {
      const p = barycentricPoint(weights);
      const dy = (y - p.y) / height;
      const dx = (x - p.x) / width;
      const quality = Math.max(0, weights.quality - dy * 0.75);
      const cost = Math.max(0, weights.cost + (dy / 2 - dx) * 0.75);
      const speed = Math.max(0, weights.speed + (dy / 2 + dx) * 0.75);
      const total = quality + cost + speed;
      weights = { quality: quality / total, cost: cost / total, speed: speed / total };
    }
    return weights;
  }

  function curvePath(start, end) {
    const a = barycentricPoint(start);
    const b = barycentricPoint(end);
    const mid = barycentricPoint({
      quality: (start.quality + end.quality) / 2,
      speed: (start.speed + end.speed) / 2,
      cost: (start.cost + end.cost) / 2,
    });
    const cx = 2 * mid.x - (a.x + b.x) / 2;
    const cy = 2 * mid.y - (a.y + b.y) / 2;
    return `Q${cx} ${cy} ${b.x} ${b.y}`;
  }

  function tierClass(tier) {
    if (tier >= 3) return "tier-3";
    if (tier >= 2) return "tier-2";
    return "tier-0";
  }

  function tierShortLabel(tier) {
    if (tier === 4) return "Trusted";
    if (tier >= 3) return "Confidential";
    if (tier >= 2) return "ZDR policy";
    if (tier === 1) return "No-store";
    return "Open";
  }

  function drawScaffold() {
    dom.triangle.replaceChildren();
    const top = { quality: 1, cost: 0, speed: 0 };
    const left = { quality: 0, cost: 1, speed: 0 };
    const right = { quality: 0, cost: 0, speed: 1 };
    dom.triangle.appendChild(svgElement("path", {
      d: `M${VERTICES.quality.x} ${VERTICES.quality.y} ${curvePath(top, left)} ${curvePath(left, right)} ${curvePath(right, top)}Z`,
      fill: "var(--surface)", stroke: "var(--text)", "stroke-width": 2.5, "stroke-linejoin": "round",
    }));
    for (const amount of [0.2, 0.4, 0.6, 0.8]) {
      for (const axis of ["quality", "cost", "speed"]) {
        const other = ["quality", "cost", "speed"].filter((name) => name !== axis);
        const from = { [axis]: amount, [other[0]]: 1 - amount, [other[1]]: 0 };
        const to = { [axis]: amount, [other[0]]: 0, [other[1]]: 1 - amount };
        const p = barycentricPoint(from);
        dom.triangle.appendChild(svgElement("path", {
          d: `M${p.x} ${p.y} ${curvePath(from, to)}`, fill: "none", stroke: "var(--border)", "stroke-width": 1,
        }));
      }
    }
    const labels = [
      ["Intelligence", 500, 42, "var(--quality)", "middle"],
      ["Low cost", 60, 898, "var(--text)", "start"],
      ["Speed", 940, 898, "var(--text)", "end"],
    ];
    for (const [label, x, y, fill, anchor] of labels) {
      const text = svgElement("text", { x, y, fill, "text-anchor": anchor, "font-size": 28, "font-weight": 600 });
      text.textContent = label;
      if (anchor === "end") dom.speedAxis = text;
      dom.triangle.appendChild(text);
    }
    dom.linksLayer = svgElement("g", { "aria-hidden": "true" });
    dom.pointsLayer = svgElement("g");
    dom.preferenceLayer = svgElement("g", { "aria-hidden": "true", "pointer-events": "none" });
    dom.triangle.append(dom.linksLayer, dom.pointsLayer, dom.preferenceLayer);
  }

  function chartPoint({ displayLevel, balance, model }, positions) {
    // An exact Epoch result refines position inside a NYTE grade only.
    const eci = model?.eci;
    const middle = [0, 145, 157, 165, 171][displayLevel];
    const offset = eci ? Math.max(-0.065, Math.min(0.065, (eci - middle) * 0.012)) : 0;
    const quality = model?.client_test_only ? 0.02 : [0, 0.13, 0.38, 0.62, 0.855][displayLevel] + offset;
    const place = (q, side) => barycentricPoint({
      quality: q, cost: (1 - q - side) / 2, speed: (1 - q + side) / 2,
    });
    const target = (1 - quality - 0.07) * balance;
    const home = barycentricPoint(DEFAULT_MIX);
    // Try nearby lanes within this grade. Never cross the curved boundary.
    for (let shift = 0; shift < 2; shift += 0.092) {
      for (const delta of model?.client_test_only ? [0] : [0, -0.055, 0.055, -0.10, 0.10]) {
        const q = quality + delta;
        if ((!model?.client_test_only && q < 0.035) || q > 0.94 || Math.abs(offset + delta) > 0.105) continue;
        const edge = Math.max(0, 1 - q - 0.055);
        for (const side of [target - shift, target + shift]) {
          const point = place(q, Math.max(-edge, Math.min(edge, side)));
          if (Math.hypot(point.x - home.x, point.y - home.y + 8) < 47) continue;
          if (positions.every((p) => Math.hypot(p.x - point.x, p.y - point.y) >= 38)) return point;
        }
      }
    }
    return place(quality, target);
  }

  function calloutSpot(x, y, fits) {
    // Search outward for a nearby opening. The upper shoulders are outside the plot.
    for (let radius = 44; radius <= 300; radius += 8) {
      for (let i = 0; i < 16; i++) {
        const angle = i * Math.PI / 8;
        const spot = [x + radius * Math.cos(angle), y + radius * Math.sin(angle)];
        if (fits(spot)) return spot;
      }
    }
    return [x < 500 ? 150 : 850, 95];
  }

  function labelPoints(positions, handle) {
    const occupied = [{ x: 500, y: 42, w: 290, h: 48 }, { ...handle, w: 68, h: 90 }, ...positions.map(({ x, y }) => ({ x, y, w: 52, h: 52 }))];
    // Try each side of a marker. Leave dense labels to the tooltip.
    const boxes = positions.map(({ caption }) => caption.getBBox());
    for (const [index, { x, y, caption, keepLabel }] of positions.entries()) {
      const box = boxes[index];
      const w = box.width + 16;
      const h = box.height + 10;
      const fits = ([cx, cy]) => cx - w / 2 >= 4 && cx + w / 2 <= 996 && cy - h / 2 >= 4 && cy + h / 2 < 848
        && occupied.every((p) => Math.abs(p.x - cx) >= (p.w + w) / 2 || Math.abs(p.y - cy) >= (p.h + h) / 2);
      let spot = [
        [x, y - 26 - h / 2], [x, y + 26 + h / 2],
        [x - 26 - w / 2, y], [x + 26 + w / 2, y],
        [x - w / 3, y - 26 - h / 2], [x + w / 3, y - 26 - h / 2],
        [x - w / 3, y + 26 + h / 2], [x + w / 3, y + 26 + h / 2],
        [x - w / 2, y - 32 - h / 2], [x + w / 2, y - 32 - h / 2],
        [x - w / 2, y + 32 + h / 2], [x + w / 2, y + 32 + h / 2],
        [x - 30 - w / 2, y - 42], [x + 30 + w / 2, y - 42],
        [x - 30 - w / 2, y + 42], [x + 30 + w / 2, y + 42],
      ].find(fits);
      if (!spot && keepLabel) {
        spot = calloutSpot(x, y, fits);
        const dx = spot[0] - x;
        const dy = spot[1] - y;
        // End at the edge of the padded caption, not through the letters.
        const inset = 0.5 / Math.max(Math.abs(dx) / w, Math.abs(dy) / h);
        dom.linksLayer.appendChild(svgElement("line", {
          x1: x, y1: y, x2: spot[0] - dx * inset, y2: spot[1] - dy * inset,
          stroke: "var(--text)", "stroke-width": 2, "pointer-events": "none",
        }));
      }
      if (!spot) {
        caption.remove();
        continue;
      }
      occupied.push({ x: spot[0], y: spot[1], w, h });
      caption.setAttribute("x", spot[0] - x);
      caption.setAttribute("y", spot[1] - y - box.y - box.height / 2);
    }
  }

  function gradeLabel(model) {
    return model.client_test_only ? "Client test only · lowest assumed" : DISPLAY_NAMES[model.grade];
  }

  // Only the route with the quoted price and qualifying time can earn a value marker.
  function comparisonRoute(facts) {
    const value = !!facts.fastest && facts.fastest.endpoint.usage_type === "Credits"
      && facts.blendedPrice <= VALUE_PRICE_LIMIT && facts.fastest.ms <= speedLevels()[0].limit;
    const displayLevel = facts.model.grade;
    const displayTier = gradeLabel(facts.model);
    return { ...facts, value, displayLevel, displayTier };
  }

  function comparisonRow({ model, fastest, blendedPrice, value, displayTier }) {
    const row = htmlElement("tr");
    const name = htmlElement("td");
    const pick = htmlElement("button", "", model.name);
    pick.type = "button";
    pick.title = model.id;
    if (value) pick.prepend(htmlElement("i", "value-key"));
    pick.appendChild(htmlElement("small", "", `${fastest.endpoint.provider_name} · ${displayTier}`));
    if (state.metric === "ttlt" && state.finishWeight < 1) {
      const first = routeTime(fastest.endpoint, "ttft");
      pick.appendChild(htmlElement("small", "", first ? first + " ms TTFT" : "TTLT only"));
    }
    name.appendChild(pick);
    row.append(name, htmlElement("td", "", formatDollars(blendedPrice)), htmlElement("td", "", timeLabel(fastest.ms)));
    return { row, pick };
  }

  function decisionRows() {
    const { limit } = speedLevel();
    const eligible = state.privacy === 0 && state.metric === "ttlt"
      ? state.catalog.decisions.filter((d) => displayLevelOf(d.picker_grade) >= qualityLevel().floor
        && (!limit || d.decision_ms <= limit)) : [];
    dom.decisionToggle.hidden = !eligible.length;
    dom.decisionCount.textContent = `${eligible.length} decision models`;
    const decisions = dom.includeDecisions.checked ? eligible : [];
    dom.decisionKey.hidden = dom.decisionComparison.hidden = !decisions.length;
    dom.decisionRows.replaceChildren();
    const time = lowerIsBetter(decisions.map((d) => d.decision_ms));
    const cost = lowerIsBetter(decisions.map((d) => d.usd_per_1k_decisions));
    const high = Math.max(...decisions.map((d) => d.decision_index?.score || 0));
    return decisions.sort((a, b) => (b.decision_index?.score || 0) - (a.decision_index?.score || 0)
      || a.decision_ms - b.decision_ms).map((d) => {
      const index = d.decision_index;
      const leader = high > 0 && index?.score === high;
      const label = index?.label || d.id.split("/").pop().replace(/-1\.0$/, "").toUpperCase();
      const scope = d.timing_scope === "client" ? "Client" : "Host";
      const price = formatDollars(d.usd_per_1k_decisions * 1_000_000);
      const displayLevel = displayLevelOf(d.picker_grade);
      const tier = index
        ? `${leader ? "Highest shown · " : ""}${index.reference} · Decision Index ${index.score.toFixed(2)} (#${index.rank})`
        : `Base model: ${DISPLAY_NAMES[displayLevel]}`;
      const detail = `${tier} · ${scope} median · ${d.decision_ms} ms · ${price} / 1K decisions`;
      const row = htmlElement("tr");
      const name = htmlElement("td");
      const pick = htmlElement("button", "", d.id);
      pick.type = "button";
      pick.appendChild(htmlElement("small", "", index ? tier : `${scope} timing · ${tier}`));
      name.appendChild(pick);
      row.append(name, htmlElement("td", "", price), htmlElement("td", "", d.decision_ms + " ms"));
      dom.decisionRows.appendChild(row);
      const item = {
        id: d.id, label, detail, displayLevel, leader, indexed: !!index,
        balance: rankBalance(time.get(d.decision_ms), cost.get(d.usd_per_1k_decisions)),
      };
      pick.addEventListener("click", () => focusMarker(item));
      return item;
    });
  }

  function fusionRows() {
    const task = state.catalog.fusion_task;
    const eligible = state.privacy === 0 && state.metric === "ttlt" && speedLevel().limit === null
      && Array.isArray(task?.models) && task.baseline?.ms > 0 && task.baseline.cost_usd > 0
      ? task.models.filter((m) => displayLevelOf(m.panel_grade) >= qualityLevel().floor
        && m.ms > 0 && m.cost_usd > 0) : [];
    dom.fusionToggle.hidden = !eligible.length;
    const shown = dom.includeFusion.checked ? eligible : [];
    dom.fusionComparison.hidden = dom.fusionKey.hidden = !shown.length;
    dom.fusionRows.replaceChildren();
    if (!shown.length) return [];
    const seconds = (m) => (m.ms / 1000).toFixed(1) + " s";
    const cost = (m) => "$" + m.cost_usd.toFixed(3);
    const ref = task.baseline;
    dom.fusionSummary.textContent = `Library handbook · ${task.date} · 2,000-token limit. Averages exclude timeouts. Fable 5.2: ${seconds(ref)}, ${cost(ref)} for one run. Height is the highest panel grade, not a Fusion score.`;
    return shown.map((model) => {
      const label = model.id.split("/")[1].replace("-", " ").replace(/^./, (c) => c.toUpperCase());
      const tier = DISPLAY_NAMES[model.panel_grade];
      const limit = model.limited ? ` · ${model.limited}/${model.runs} hit limit` : "";
      const timeout = model.timeouts ? ` · ${model.timeouts} timeout` : "";
      const panel = `Panel high: ${tier} · ${model.runs} run${model.runs === 1 ? "" : "s"}${limit}${timeout}`;
      const item = {
        id: model.id, label, displayLevel: model.panel_grade, fusion: true,
        detail: `${panel} · ${seconds(model)} · ${cost(model)} per task`,
        balance: balance(ref.ms / model.ms, ref.cost_usd / model.cost_usd),
      };
      const row = htmlElement("tr");
      const name = htmlElement("td");
      const pick = htmlElement("button", "", label);
      pick.type = "button";
      pick.appendChild(htmlElement("small", "", panel));
      name.appendChild(pick);
      row.append(name, htmlElement("td", "", cost(model)), htmlElement("td", "", seconds(model)));
      dom.fusionRows.appendChild(row);
      pick.addEventListener("click", () => focusMarker(item));
      return item;
    });
  }

  function focusMarker(item) {
    dom.triangle.focus({ preventScroll: true });
    dom.triangle.scrollIntoView({ block: "center" });
    const bounds = item.point.getBoundingClientRect();
    markerTooltip(item, bounds.left, bounds.top);
  }

  // Special markers never enter per-token comparisons or chat recommendations.
  function plotMarkers(positions) {
    for (const item of state.comparison.markers) {
      const { x, y } = chartPoint(item, positions);
      const attributes = item.fusion ? { "data-fusion-id": item.id }
        : { "data-decision-id": item.id, "data-decision-tier": "graded" };
      const group = svgElement("g", {
        transform: "translate(" + x + "," + y + ")", ...attributes, role: "img",
        "aria-label": item.id + ", " + item.detail,
      });
      item.point = svgElement("rect", { x: -20, y: -20, width: 40, height: 40, fill: "transparent" });
      if (item.leader) {
        group.setAttribute("data-decision-leader", "true");
        group.appendChild(svgElement("rect", {
          x: -17, y: -17, width: 34, height: 34, fill: "none", stroke: "var(--text)", "stroke-width": 2,
        }));
      }
      const marker = item.fusion ? svgElement("path", {
        d: "M-5 -16H5V-5H16V5H5V16H-5V5H-16V-5H-5Z",
        fill: "var(--text)", stroke: "var(--surface)", "stroke-width": 1.5,
      }) : svgElement("rect", {
        x: -11, y: -11, width: 22, height: 22, fill: "var(--yellow)", stroke: "var(--text)", "stroke-width": 2,
      });
      const caption = svgElement("text", { class: "model-caption", "aria-hidden": "true" });
      caption.textContent = item.label;
      group.append(item.point, marker, caption);
      group.addEventListener("pointerdown", (event) => {
        event.stopPropagation();
        markerTooltip(item, event.clientX, event.clientY);
      });
      dom.pointsLayer.appendChild(group);
      const keepLabel = item.id === "typesafe-ai/jev";
      positions.push({ x, y, caption, keepLabel, priority: keepLabel ? 10 : item.leader ? 8 : item.fusion ? 4 : item.indexed ? 3 : 0 });
    }
  }

  function markerTooltip(item, x, y) {
    dom.tooltip.replaceChildren(htmlElement("h3", "", item.id), htmlElement("p", "", item.detail));
    positionTooltip(x, y);
  }

  function drawComparison(weighted, metric) {
    // Exact offers and coordinates depend on filters, not the draggable weights.
    const key = [state.metric, state.privacy, state.speed, state.quality, state.finishWeight, dom.includeDecisions.checked, dom.includeFusion.checked].join("/");
    if (state.comparison?.key === key) return state.comparison.routes;
    const quickLimit = speedLevels()[0].limit;
    const routes = weighted.filter((facts) => facts.fastest).map(comparisonRoute)
      .sort((a, b) => b.fastest.speed - a.fastest.speed || a.fastest.ms - b.fastest.ms || a.blendedPrice - b.blendedPrice || a.model.id.localeCompare(b.model.id));
    const cost = lowerIsBetter(routes.map((r) => r.blendedPrice));
    const speedRank = lowerIsBetter(routes.map((r) => -r.fastest.speed));
    const { priority } = state.catalog;
    const leaders = new Set();
    // Retain the speed and cost extremes of each grade, even for older models.
    for (const level of [1, 2, 3, 4]) {
      const tier = routes.filter((r) => r.displayLevel === level);
      if (!tier.length) continue;
      leaders.add(tier[0]);
      leaders.add(tier.reduce((a, b) => a.blendedPrice <= b.blendedPrice ? a : b));
    }
    for (const route of routes) {
      const { speed } = route.fastest;
      // Compare like percentiles. Speed drives lateral position; price still
      // separates similarly fast models without pulling a bargain to the slow edge.
      route.balance = rankBalance(speedRank.get(-speed), cost.get(route.blendedPrice));
      route.featured = route.model.client_test_only || routes.length <= 40 || route.displayLevel >= 3 || priority.has(route.model.id) || leaders.has(route);
    }
    // Untimed client models sit on the cost axis without entering speed ranks,
    // value badges or the timing table. Speed limits already exclude them.
    const untimed = weighted.filter((f) => f.model.client_test_only && !f.fastest).map(comparisonRoute);
    if (untimed.length) {
      const prices = lowerIsBetter(weighted.map((f) => f.blendedPrice));
      for (const item of untimed) item.balance = 1 - 2 * prices.get(item.blendedPrice);
    }
    const byId = new Map([...routes, ...untimed].map((facts) => [facts.model.id, facts]));
    state.comparison = { key, routes, untimed, byId, markers: [...fusionRows(), ...decisionRows()] };
    if (!byId.has(state.selected)) state.selected = null;
    hideTooltip();
    dom.compareLink.hidden = dom.routeComparison.hidden = !routes.length;
    dom.routeRows.replaceChildren();
    if (!routes.length) return routes;
    const count = `${routes.length} timed model${routes.length === 1 ? "" : "s"}`;
    dom.compareLink.textContent = `Compare ${count} with grades`;
    dom.routeMetric.textContent = metric === "TTLT" ? "Est. TTLT · 1K" : "TTFT";
    const values = routes.filter((row) => row.value);
    const price = "$" + (VALUE_PRICE_LIMIT / 1_000_000).toFixed(2);
    const limit = metric === "TTLT" ? `${quickLimit / 1000} s` : `${quickLimit} ms`;
    dom.valueKey.title = `At most ${price}/M blended and ${limit} ${metric} on the same provider.`;
    dom.valueSummary.textContent = `${values.length} fast & low cost · ≤ ${limit} ${metric} · ≤ ${price}/M blended`;
    for (const route of routes) {
      const { row, pick } = comparisonRow(route);
      pick.addEventListener("click", () => {
        selectModel(route.model.id);
        dom.triangle.focus({ preventScroll: true });
        dom.triangle.scrollIntoView({ block: "center" });
        const bounds = route.point.getBoundingClientRect();
        renderTooltip(route, bounds.left, bounds.top);
      });
      route.row = row;
      dom.routeRows.appendChild(row);
    }
    filterRows();
    return routes;
  }

  function filterRows() {
    const query = dom.routeSearch.value.trim().toLowerCase();
    let visible = 0;
    for (const { row, model, fastest } of state.comparison.routes) {
      row.hidden = ![model.id, model.name, fastest.endpoint.provider_name, fastest.endpoint.provider]
        .some((s) => s.toLowerCase().includes(query));
      if (!row.hidden) visible++;
    }
    dom.routeEmpty.hidden = visible !== 0;
  }

  function layoutChat(weighted, routes) {
    // Keep the shortlist fixed while dragging. A table pick may add one
    // unfeatured dot, placed last so it cannot displace the existing ones.
    const plotted = [...state.comparison.untimed, ...routes.filter((route) => route.featured)];
    const include = state.byPosition ? state.selected : weighted[0]?.model.id;
    const extra = state.comparison.byId.get(include);
    if (extra && extra.fastest && !extra.featured) state.comparison.extra = extra;
    if (state.comparison.extra) plotted.push(state.comparison.extra);
    const positions = [];
    for (const facts of plotted) {
      const point = chartPoint(facts, positions);
      positions.push({ ...point, facts });
      if (facts.model.id === state.selected) state.preference = pointWeights(point.x, point.y);
    }
    const handle = barycentricPoint(state.preference);
    if (!state.byPosition) return { positions, handle, ranked: weighted };
    // Use the actual curved, collision-spaced coordinates. Weighted scores
    // still break ties and order the remainder outside the visible chart.
    const distances = new Map(positions.map(({ facts, x, y }) =>
      [facts.model.id, facts.model.id === state.selected ? -1 : Math.hypot(x - handle.x, y - handle.y)]));
    const distance = (facts) => distances.get(facts.model.id) ?? Number.MAX_VALUE;
    const ranked = [...weighted].sort((a, b) => distance(a) - distance(b));
    return { positions, handle, ranked };
  }

  function drawChart(weighted) {
    dom.linksLayer.replaceChildren();
    dom.pointsLayer.replaceChildren();
    dom.preferenceLayer.replaceChildren();
    const full = state.metric === "ttlt";
    const metric = full ? "TTLT" : "TTFT";
    dom.speedAxis.textContent = full ? "Speed" : "First token";
    dom.speedLabel.textContent = dom.speedAxis.textContent;
    dom.triangle.setAttribute("aria-label", `Intelligence by NYTE grade, low cost and speed by ${full ? "weighted start and estimated finish for 1,000 tokens" : "median time to first token"}`);
    const routes = drawComparison(weighted, metric);
    dom.catalogCoverage.textContent = state.catalog.coverage[state.metric];
    // Client tests can be inspected, but never recommend one unless explicitly selected.
    const candidates = weighted.filter(({ model }) => !model.client_test_only || model.id === state.selected);
    const { positions, handle: preferencePoint, ranked } = layoutChat(candidates, routes);
    dom.chartSummary.textContent = `${positions.length} graded chat model${positions.length === 1 ? "" : "s"} plotted`;
    dom.chartSummary.title = `${weighted.length - routes.length} without ${metric}`;
    for (const route of routes) route.row.classList.toggle("active", state.byPosition && route.model.id === ranked[0]?.model.id);
    for (const point of positions) {
      const { facts } = point;
      const top = facts.model.id === ranked[0]?.model.id;
      const detail = `${facts.model.name}, ${facts.displayTier}, ${speedText(facts)}`;
      const group = svgElement("g", {
        transform: `translate(${point.x},${point.y})`,
        "data-model-id": facts.model.id,
        "data-class": "tier",
        role: "img",
        "aria-label": detail,
      });
      group.style.cursor = "pointer";
      const title = svgElement("title");
      title.textContent = detail;
      group.appendChild(title);
      const radius = top ? 14 : 11;
      facts.point = svgElement("circle", { r: 19, fill: "transparent" });
      group.appendChild(facts.point);
      if (top) {
        group.appendChild(svgElement("circle", { r: radius + 8, fill: "none", stroke: "var(--text)", "stroke-width": 2, opacity: 0.75, "pointer-events": "none" }));
      }
      const tier = facts.pricedEndpoint.privacy_tier;
      const color = facts.value ? "var(--value)" : tier >= 3 ? "var(--tee)" : tier >= 2 ? "var(--zdr)" : "var(--open)";
      if (facts.value) group.setAttribute("data-value", "true");
      group.appendChild(svgElement(facts.value ? "rect" : "circle", {
        ...(facts.value ? {
          x: -radius, y: -radius, width: radius * 2, height: radius * 2, transform: "rotate(45)",
        } : { r: radius }),
        fill: facts.fastest ? color : "var(--surface)",
        stroke: "var(--text)",
        "stroke-width": top ? 3 : 1.5,
      }));
      const caption = svgElement("text", { class: "model-caption", "aria-hidden": "true" });
      caption.textContent = facts.model.name.replace(/^[^:]+: |^Hixtube /, "");
      group.appendChild(caption);
      const popularity = 1 / (1 + (state.catalog.priority.get(facts.model.id) ?? Infinity));
      point.caption = caption;
      point.priority = top ? 9 : facts.model.client_test_only ? 7 : facts.displayLevel + popularity;
      dom.pointsLayer.prepend(group);
      if (top) {
        dom.linksLayer.appendChild(svgElement("line", {
          x1: preferencePoint.x, y1: preferencePoint.y, x2: point.x, y2: point.y,
          stroke: "var(--text)", "stroke-width": 1.5, "stroke-dasharray": "5 6", opacity: 0.5,
        }));
      }
    }
    plotMarkers(positions);
    labelPoints(positions.sort((a, b) => b.priority - a.priority), preferencePoint);
    const handle = svgElement("g", { transform: `translate(${preferencePoint.x},${preferencePoint.y})` });
    handle.appendChild(svgElement("circle", { r: 22, fill: "var(--text)", "fill-opacity": 0.12 }));
    if (state.selected) {
      handle.appendChild(svgElement("circle", { r: 19, fill: "none", stroke: "var(--yellow)", "stroke-width": 4 }));
    } else {
      handle.appendChild(svgElement("circle", { r: 12, fill: "var(--yellow)", stroke: "var(--text)", "stroke-width": 3 }));
      handle.appendChild(svgElement("circle", { r: 4, fill: "var(--text)" }));
    }
    const label = svgElement("text", { x: 0, y: -27, fill: "var(--text)", "text-anchor": "middle", "font-size": 13, "font-weight": 800 });
    label.textContent = "YOU";
    handle.appendChild(label);
    dom.preferenceLayer.appendChild(handle);
    return ranked;
  }

  function formatDollars(microdollars) {
    const dollars = microdollars / 1_000_000;
    if (dollars >= 100) return `$${dollars.toFixed(0)}`;
    if (dollars >= 1) return `$${dollars.toFixed(2).replace(/\.00$/, "")}`;
    return `$${dollars.toFixed(6).replace(/0+$/, "").replace(/\.$/, "")}`;
  }

  function formatContext(tokens) {
    const value = finiteNumber(tokens) || 0;
    if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(value % 1_000_000 ? 1 : 0)}M`;
    if (value >= 1000) return `${Math.round(value / 1000)}K`;
    return String(value);
  }

  function providerRoute(endpoint) {
    const url = safeUrl(endpoint.provider_policy_url);
    const node = htmlElement(url ? "a" : "span", `provider-route ${tierClass(endpoint.privacy_tier)}`);
    node.textContent = `${endpoint.provider_name} · ${tierShortLabel(endpoint.privacy_tier)}`;
    if (url) {
      node.href = url;
      node.target = "_blank";
      node.rel = endpoint.provider_policy_rel || "nofollow noopener";
      node.title = `${endpoint.provider_name} provider policy`;
    }
    return node;
  }

  function reasonFor(facts, ranked) {
    if (facts.model.id === state.selected) return "your selection";
    if (state.byPosition && facts.model.id === ranked[0]?.model.id && facts.fastest) return "closest on the chart";
    if (state.domain && facts.model.tags.includes(state.domain)) return `strong ${state.domain} fit`;
    if (facts.model.id === ranked[0]?.model.id) return "best match for your mix";
    if (state.preference.cost >= 0.45) return "low-cost qualifying route";
    if (state.preference.speed >= 0.45 && facts.fastest) return state.metric === "ttft" ? "fast start" : "fast answer";
    return "qualified alternative";
  }

  function renderModelCard(facts, rank, ranked) {
    const card = htmlElement("article", `model-card${rank === 0 ? " top" : ""}`);
    const rankNode = htmlElement("div", "rank", rank === 0 ? "1" : String(rank + 1));
    const body = htmlElement("div", "model-body");
    const name = htmlElement("h3", "model-name", facts.model.name);
    name.appendChild(htmlElement("span", "tier-label", gradeLabel(facts.model)));
    name.appendChild(htmlElement("span", "reason-badge", reasonFor(facts, ranked)));
    body.append(name, htmlElement("div", "model-id", facts.model.id));

    const tags = htmlElement("div", "tags");
    for (const tag of facts.model.tags.slice(0, 5)) tags.appendChild(htmlElement("span", "tag", tag));
    if (facts.model.open_weights) tags.appendChild(htmlElement("span", "tag", "open weights"));
    body.appendChild(tags);

    const routes = htmlElement("div", "provider-routes");
    // The same provider can have different policies for different payment
    // methods. Show the quoted offer first and never borrow another offer's tier.
    const providers = new Map([[facts.pricedEndpoint.provider, facts.pricedEndpoint]]);
    for (const endpoint of facts.endpoints) {
      if (endpoint.provider === facts.pricedEndpoint.provider) continue;
      if (!providers.has(endpoint.provider) || endpoint.usage_type === "Credits") {
        providers.set(endpoint.provider, endpoint);
      }
    }
    for (const endpoint of providers.values()) routes.appendChild(providerRoute(endpoint));
    body.appendChild(routes);
    body.appendChild(htmlElement(
      "div",
      "route-guard",
      state.privacy === 4
        ? "Filtered to confidential routes from Trusted operators."
        : state.privacy >= 3
        ? "Filtered to verified confidential compute + E2EE + ZDR provider routes."
        : state.privacy >= 2
          ? "Filtered by provider retention policy, not by verified compute."
          : "No upstream retention floor. Check each provider route above.",
    ));

    const metrics = htmlElement("div", "model-metrics");
    metrics.appendChild(htmlElement("strong", "", `${formatDollars(facts.pricedEndpoint.completion_price_microdollars_per_million_tokens)}/M out`));
    metrics.appendChild(htmlElement("span", "", `${formatDollars(facts.pricedEndpoint.prompt_price_microdollars_per_million_tokens)}/M in via ${facts.pricedEndpoint.provider_name}`));
    metrics.appendChild(htmlElement("span", "", `${formatContext(facts.model.context_length)} context`));
    metrics.appendChild(htmlElement("span", "route-latency", speedText(facts)));
    const tier = facts.pricedEndpoint.privacy_tier;
    if (tier >= 3) metrics.appendChild(htmlElement("span", `privacy-badge ${tierClass(tier)}`, tierShortLabel(tier)));
    card.append(rankNode, body, metrics);
    return card;
  }

  function routeById(id) {
    return state.catalog.routes.find((route) => route.id === id) || null;
  }

  function recommendedRoutes() {
    const confidential = routeById("trustedrouter/confidential") || routeById("trustedrouter/e2e");
    if (state.privacy === 4) return [routeById("trustedrouter/trusted")].filter(Boolean);
    if (state.privacy >= 3) return [confidential].filter(Boolean);
    if (state.privacy === 2) return [confidential, routeById("trustedrouter/trusted")].filter(Boolean);
    if (state.quality === "frontier" || state.preference.quality >= 0.5) {
      return [routeById("trustedrouter/synth"), routeById("trustedrouter/auto"), routeById("trustedrouter/frontier"), routeById("trustedrouter/advanced")].filter(Boolean);
    }
    if (state.preference.cost >= 0.45) {
      return [routeById("trustedrouter/cheap"), routeById("trustedrouter/auto"), routeById("trustedrouter/efficient")].filter(Boolean);
    }
    if (state.preference.speed >= 0.45 && state.metric === "ttft") {
      return [routeById("trustedrouter/fast"), routeById("trustedrouter/auto")].filter(Boolean);
    }
    return [routeById("trustedrouter/auto"), routeById("trustedrouter/cheap"), routeById("trustedrouter/professional"), routeById("trustedrouter/advanced")].filter(Boolean);
  }

  function routePriceLabel(route) {
    if (route.pricing_mode === "component_usage") return "component usage";
    const promptMin = route.prompt_price_min_microdollars_per_million_tokens;
    const promptMax = route.prompt_price_max_microdollars_per_million_tokens;
    const outputMin = route.completion_price_min_microdollars_per_million_tokens;
    const outputMax = route.completion_price_max_microdollars_per_million_tokens;
    const range = (low, high) => low === high ? formatDollars(low) : `${formatDollars(low)}–${formatDollars(high)}`;
    return `${range(promptMin, promptMax)}/M in · ${range(outputMin, outputMax)}/M out`;
  }

  function renderRouteRecommendation() {
    const routes = recommendedRoutes();
    dom.routeRecommendation.replaceChildren();
    dom.routeRecommendation.appendChild(htmlElement("div", "kicker", "Routing shortcut"));
    dom.routeRecommendation.appendChild(htmlElement("h2", "", state.privacy ? "Route with verified privacy." : "Let the router choose per request."));
    dom.routeRecommendation.appendChild(htmlElement(
      "p",
      "",
      state.privacy === 2
        ? "For more than a provider policy, use Confidential or Trusted."
        : state.privacy
          ? "The gateway enforces your privacy floor on every attempt, including fallbacks."
          : "These shortcuts have no upstream privacy floor. For privacy, choose Confidential or Trusted.",
    ));
    for (const [index, route] of routes.entries()) {
      const card = htmlElement("div", `alias-card${index === 0 ? " primary" : ""}`);
      const head = htmlElement("div", "alias-head");
      head.appendChild(htmlElement("code", "", route.id));
      head.appendChild(htmlElement("span", "alias-price", routePriceLabel(route)));
      card.append(head, htmlElement("p", "", route.description));
      dom.routeRecommendation.appendChild(card);
    }
    const actions = htmlElement("div", "route-actions");
    const consoleLink = htmlElement("a", "", "Get an API key");
    consoleLink.href = "https://trustedrouter.com/console/api-keys";
    consoleLink.target = "_blank";
    consoleLink.rel = "noopener";
    const docsLink = htmlElement("a", "", "Routing docs");
    docsLink.href = "https://trustedrouter.com/docs/agent-setup";
    docsLink.target = "_blank";
    docsLink.rel = "noopener";
    actions.append(consoleLink, docsLink);
    dom.routeRecommendation.appendChild(actions);
  }

  function timeLabel(ms) {
    return state.metric === "ttlt" ? `~${(ms / 1000).toFixed(1)} s` : `${ms} ms`;
  }

  function renderTimings(matches) {
    dom.timingList.replaceChildren();
    const full = state.metric === "ttlt";
    const longest = Math.max(0, ...matches.map((facts) => facts.fastest?.ms ?? 0));
    if (!longest) {
      dom.timingList.textContent = `No ${full ? "TTLT estimates" : "TTFT measurements"} for this selection.`;
      return;
    }
    for (const facts of matches) {
      const row = htmlElement("div", "timing-row");
      const name = htmlElement("span", "timing-name", facts.model.name);
      name.title = facts.model.name;
      const track = htmlElement("span", "timing-track");
      const time = htmlElement("strong", "timing-value", "Unknown");
      if (facts.fastest) {
        const { ms, endpoint } = facts.fastest;
        const bar = htmlElement("span", "timing-bar");
        bar.style.width = `${100 * ms / longest}%`;
        track.appendChild(bar);
        time.textContent = timeLabel(ms);
        row.title = speedText(facts);
        if (full && endpoint.performance.ttlt_source === "prepaid_7d") row.title += " · 7-day route data";
      }
      row.append(name, track, time);
      dom.timingList.appendChild(row);
    }
  }

  function renderResults(ranked) {
    renderTimings(ranked.slice(0, 3));
    dom.modelResults.replaceChildren();
    dom.resultsTitle.textContent = ranked.length
      ? `Matches · ${ranked.length} comparable model${ranked.length === 1 ? "" : "s"}`
      : "No comparable model meets every requirement";
    if (!ranked.length) {
      dom.modelResults.appendChild(htmlElement(
        "div",
        "empty-state",
        "Relax the quality or speed requirement, or choose a broader upstream privacy floor. No route is silently substituted.",
      ));
    } else {
      ranked.slice(0, 3).forEach((facts, index) => dom.modelResults.appendChild(renderModelCard(facts, index, ranked)));
    }
    renderRouteRecommendation();
  }

  function renderTooltip(facts, clientX, clientY) {
    dom.tooltip.replaceChildren();
    dom.tooltip.appendChild(htmlElement("h3", "", facts.model.name));
    const evidence = facts.model.eci ? " · Epoch ECI " + facts.model.eci : "";
    dom.tooltip.appendChild(htmlElement("p", "", `${facts.model.id} · ${facts.displayTier}${evidence}`));
    dom.tooltip.appendChild(htmlElement("p", "", `${tierShortLabel(facts.pricedEndpoint.privacy_tier)} · ${formatDollars(facts.blendedPrice)}/M blended`));
    dom.tooltip.appendChild(htmlElement("p", "", `${formatDollars(facts.pricedEndpoint.prompt_price_microdollars_per_million_tokens)}/M in · ${formatDollars(facts.pricedEndpoint.completion_price_microdollars_per_million_tokens)}/M out via ${facts.pricedEndpoint.provider_name}`));
    dom.tooltip.appendChild(htmlElement("p", "", speedText(facts)));
    positionTooltip(clientX, clientY);
  }

  function positionTooltip(clientX, clientY) {
    const host = dom.tooltip.offsetParent || dom.triangle.parentElement;
    const bounds = host.getBoundingClientRect();
    const width = 260;
    const left = Math.max(10, Math.min(clientX - bounds.left + 14, bounds.width - width - 10));
    const top = Math.max(10, clientY - bounds.top + 14);
    dom.tooltip.style.left = `${left}px`;
    dom.tooltip.style.top = `${top}px`;
    dom.tooltip.classList.add("visible");
  }

  function hideTooltip() {
    dom.tooltip.classList.remove("visible");
  }

  function renderPrivacyNote() {
    const copy = PRIVACY_COPY[state.privacy];
    const eligibleModels = evaluatedFacts().length;
    dom.privacyNote.textContent = `${copy.title}. ${copy.body} ${eligibleModels} comparable model${eligibleModels === 1 ? "" : "s"} currently qualify.`;
  }

  function render() {
    if (!state.catalog) return;
    const facts = evaluatedFacts().filter(passesRequirements);
    const timed = facts.filter((f) => f.fastest);
    const score = speedScores(timed);
    for (const f of timed) {
      f.fastest = timedOffer(f, score);
      f.pricedEndpoint = f.fastest.endpoint;
      f.blendedPrice = routePrice(f.pricedEndpoint);
    }
    const byMatch = (left, right) => right.matchScore - left.matchScore;
    const weighted = state.preference.speed > 0
      ? [
        ...scoreFacts(timed).sort(byMatch),
        ...scoreFacts(facts.filter((f) => !f.fastest)).sort(byMatch),
      ]
      : scoreFacts(facts).sort(byMatch);
    const ranked = drawChart(weighted);
    renderResults(ranked);
    renderPrivacyNote();
    dom.qualityWeight.textContent = String(Math.round(state.preference.quality * 100));
    dom.costWeight.textContent = String(Math.round(state.preference.cost * 100));
    dom.speedWeight.textContent = String(Math.round(state.preference.speed * 100));
    postHeight();
  }

  function buildSegments(container, values, stateKey) {
    container.replaceChildren();
    for (const value of values) {
      const button = htmlElement("button", "segment-button");
      button.type = "button";
      button.setAttribute("aria-pressed", String(state[stateKey] === value.key));
      button.append(htmlElement("strong", "", value.label), htmlElement("small", "", value.detail));
      button.addEventListener("click", () => {
        if (stateKey === "metric") setWeight(value.key === "ttft" ? 0 : Number(dom.weight.value) || 60);
        state[stateKey] = value.key;
        buildSegments(container, values, stateKey);
        if (stateKey === "metric") buildSegments(dom.speedSegments, speedLevels(), "speed");
        render();
      });
      container.appendChild(button);
    }
  }

  function keywordMatch(text, keyword) {
    return text.includes(keyword);
  }

  function classifyTask(text) {
    const lowered = text.trim().toLowerCase();
    let quality = lowered.length > 180 ? "smart" : "balanced";
    for (const level of ["frontier", "smart", "balanced"]) {
      if (TASK_KEYWORDS[level].some((keyword) => keywordMatch(lowered, keyword))) {
        quality = level;
        break;
      }
    }
    let domain = null;
    let bestMatches = 0;
    for (const [name, keywords] of Object.entries(DOMAIN_KEYWORDS)) {
      const matches = keywords.filter((keyword) => keywordMatch(lowered, keyword)).length;
      if (matches > bestMatches) {
        domain = name;
        bestMatches = matches;
      }
    }
    let speed = "any";
    for (const key of ["realtime", "any", "relaxed"]) {
      if (SPEED_KEYWORDS[key].some((keyword) => keywordMatch(lowered, keyword))) {
        speed = key;
        break;
      }
    }
    return { quality, domain, speed };
  }

  function applyTask() {
    const text = dom.problem.value.trim();
    if (!text) {
      dom.rationale.textContent = "Describe a task first.";
      return;
    }
    const result = classifyTask(text);
    state.selected = null;
    state.byPosition = false;
    state.comparison = null;
    state.quality = result.quality;
    state.domain = result.domain;
    state.speed = result.speed;
    state.preference = result.quality === "frontier" || result.quality === "smart"
      ? { quality: 0.54, cost: 0.22, speed: 0.24 }
      : { quality: 0.3, cost: 0.4, speed: 0.3 };
    if (result.speed === "realtime") state.preference = { quality: 0.25, cost: 0.2, speed: 0.55 };
    buildSegments(dom.qualitySegments, QUALITY_LEVELS, "quality");
    buildSegments(dom.metricSegments, METRICS, "metric");
    buildSegments(dom.speedSegments, speedLevels(), "speed");
    dom.rationale.textContent = `${result.domain ? `${result.domain} · ` : ""}${qualityLevel().label} quality · ${speedLevel().label} ${state.metric.toUpperCase()}`;
    render();
  }

  function svgPoint(event) {
    const point = dom.triangle.createSVGPoint();
    point.x = event.clientX;
    point.y = event.clientY;
    return point.matrixTransform(dom.triangle.getScreenCTM().inverse());
  }

  function selectModel(id) {
    state.byPosition = true;
    state.selected = id;
    render();
  }

  function updatePreferenceFromPointer(event) {
    const point = svgPoint(event);
    state.byPosition = true;
    state.selected = null;
    state.preference = pointWeights(point.x, point.y);
    render();
  }

  function adjustPreference(axis, amount) {
    state.byPosition = true;
    state.selected = null;
    hideTooltip();
    const next = { ...state.preference };
    if (axis === "balanced") {
      state.preference = { quality: 1 / 3, cost: 1 / 3, speed: 1 / 3 };
      render();
      return;
    }
    next[axis] = Math.min(1, next[axis] + amount);
    const others = Object.keys(next).filter((key) => key !== axis);
    const remaining = 1 - next[axis];
    const existing = next[others[0]] + next[others[1]];
    if (existing <= 0) {
      next[others[0]] = remaining / 2;
      next[others[1]] = remaining / 2;
    } else {
      next[others[0]] = remaining * next[others[0]] / existing;
      next[others[1]] = remaining * next[others[1]] / existing;
    }
    state.preference = next;
    render();
  }

  function wireChart() {
    dom.triangle.addEventListener("pointerdown", (event) => {
      state.dragging = true;
      dom.triangle.setPointerCapture?.(event.pointerId);
      const modelNode = event.target.closest?.("[data-model-id]");
      if (modelNode) {
        selectModel(modelNode.dataset.modelId);
        const facts = state.comparison.byId.get(state.selected);
        if (facts) renderTooltip(facts, event.clientX, event.clientY);
        return;
      }
      hideTooltip();
      updatePreferenceFromPointer(event);
    });
    dom.triangle.addEventListener("pointermove", (event) => {
      if (state.dragging) {
        hideTooltip();
        updatePreferenceFromPointer(event);
        return;
      }
      const modelNode = event.target.closest?.("[data-model-id]");
      const marker = event.target.closest?.("[data-decision-id], [data-fusion-id]");
      if (marker) {
        const id = marker.dataset.decisionId || marker.dataset.fusionId;
        const item = state.comparison.markers.find((d) => d.id === id);
        markerTooltip(item, event.clientX, event.clientY);
        return;
      }
      if (!modelNode || !state.catalog) {
        hideTooltip();
        return;
      }
      const facts = state.comparison.byId.get(modelNode.dataset.modelId);
      if (facts) renderTooltip(facts, event.clientX, event.clientY);
    });
    dom.triangle.addEventListener("pointerup", () => { state.dragging = false; });
    dom.triangle.addEventListener("pointercancel", () => { state.dragging = false; });
    dom.triangle.addEventListener("pointerleave", () => { if (!state.dragging) hideTooltip(); });
    dom.triangle.addEventListener("keydown", (event) => {
      const actions = {
        ArrowUp: ["quality", 0.08],
        ArrowLeft: ["cost", 0.08],
        ArrowRight: ["speed", 0.08],
        ArrowDown: ["balanced", 0],
      };
      if (!actions[event.key]) return;
      event.preventDefault();
      adjustPreference(...actions[event.key]);
    });
  }

  function renderExamples() {
    for (const example of EXAMPLES) {
      const button = htmlElement("button", "example-button", example);
      button.type = "button";
      button.addEventListener("click", () => {
        dom.problem.value = example;
        applyTask();
      });
      dom.examples.appendChild(button);
    }
  }

  function setLoadState(message, error = false) {
    dom.loadText.textContent = message;
    dom.loadState.classList.toggle("error", error);
    dom.retryCatalog.hidden = !error;
  }

  async function loadCatalog() {
    setLoadState("Loading verified route data...");
    try {
      const response = await fetch(CATALOG_URL, { cache: "no-cache", headers: { accept: "application/json" } });
      if (!response.ok) throw new Error(`Catalog request failed with HTTP ${response.status}.`);
      state.catalog = normalizeCatalog(await response.json());
      state.comparison = null;
      const breadth = state.catalog.catalog_breadth_label || "the model catalog";
      dom.liveCount.textContent = breadth;
      dom.providerCount.textContent = "100+";
      dom.evaluatedCount.textContent = String(state.catalog.evaluated_model_count);
      setLoadState(`${state.catalog.evaluated_model_count} comparable models matched against ${breadth} across 100+ providers.`);
      render();
    } catch (error) {
      state.catalog = null;
      dom.modelResults.replaceChildren(htmlElement("div", "empty-state", "Recommendations are unavailable until verified route data loads."));
      dom.routeRecommendation.replaceChildren();
      setLoadState(error instanceof Error ? error.message : "The verified route catalog is unavailable.", true);
      postHeight();
    }
  }

  function postHeight() {
    if (window.self === window.top) return;
    try {
      window.parent.postMessage({ type: "tr-choose-height", height: Math.ceil(document.body.scrollHeight) }, "*");
    } catch (_error) {
      // Height reporting is best-effort and contains no catalog or user data.
    }
  }

  function cacheDom() {
    for (const id of [
      "triangle", "tooltip", "privacy", "privacyNote", "problem", "examples", "guess", "rationale",
      "catalogCoverage", "chartSummary", "speedLabel", "timingList",
      "compareLink", "routeRows", "routeMetric", "routeSearch", "routeEmpty",
      "routeComparison", "valueKey", "valueSummary", "weight", "startWeight", "finishWeight",
      "fusionKey", "fusionToggle", "fusionComparison", "includeFusion", "fusionRows", "fusionSummary",
      "decisionKey", "decisionCount", "decisionToggle", "includeDecisions", "decisionRows", "decisionComparison",
      "qualitySegments", "metricSegments", "speedSegments", "qualityWeight", "costWeight", "speedWeight", "loadState",
      "loadText", "resultsTitle", "modelResults", "routeRecommendation", "liveCount",
      "providerCount", "evaluatedCount",
    ]) dom[id] = byId(id);
    dom.retryCatalog = byId("retry-catalog");
  }

  function setWeight(percent) {
    state.finishWeight = percent / 100;
    state.metric = percent === 0 ? "ttft" : "ttlt";
    dom.weight.value = percent;
    dom.startWeight.textContent = "Start " + (100 - percent) + "%";
    dom.finishWeight.textContent = "Finish " + percent + "%";
    dom.weight.setAttribute("aria-valuetext", dom.startWeight.textContent + ", " + dom.finishWeight.textContent);
  }

  function boot() {
    cacheDom();
    if (window.self !== window.top) document.documentElement.classList.add("embedded");
    drawScaffold();
    wireChart();
    // Re-measure SVG labels if the catalog rendered before the brand fonts loaded.
    document.fonts?.addEventListener("loadingdone", render, { once: true });
    window.matchMedia("(max-width: 620px)").addEventListener("change", render);
    renderExamples();
    buildSegments(dom.qualitySegments, QUALITY_LEVELS, "quality");
    buildSegments(dom.metricSegments, METRICS, "metric");
    buildSegments(dom.speedSegments, speedLevels(), "speed");
    setWeight(60);
    dom.weight.addEventListener("input", () => {
      const previous = state.metric;
      setWeight(Number(dom.weight.value));
      if (previous !== state.metric) {
        buildSegments(dom.metricSegments, METRICS, "metric");
        buildSegments(dom.speedSegments, speedLevels(), "speed");
      }
      render();
    });
    dom.routeSearch.addEventListener("input", filterRows);
    dom.includeFusion.addEventListener("change", render);
    dom.includeDecisions.addEventListener("change", render);
    dom.privacy.addEventListener("change", () => {
      state.privacy = Number(dom.privacy.value);
      state.selected = null;
      render();
    });
    dom.guess.addEventListener("click", applyTask);
    dom.problem.addEventListener("keydown", (event) => {
      if ((event.metaKey || event.ctrlKey) && event.key === "Enter") applyTask();
    });
    dom.retryCatalog.addEventListener("click", loadCatalog);
    if (window.ResizeObserver) new ResizeObserver(postHeight).observe(document.body);
    window.addEventListener("resize", postHeight);
    loadCatalog();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
