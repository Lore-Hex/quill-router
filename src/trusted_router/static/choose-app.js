(() => {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";
  const CATALOG_URL = "/choose/catalog.json";
  const VALUE_PRICE_LIMIT = 300_000; // Microdollars per million, 25% input / 75% output.
  // Display-only editorial guide, separate from catalog tiers and routing.
  // Use exact IDs: variants and fine-tunes never inherit the base model's class.
  const DISPLAY_CLASSES = new Map([
    // Sonnet between Opus and Haiku; Sol follows the Sol line. The code
    // frontier group includes Gemini Pro and Kimi Code (catalog_data.py).
    ["anthropic/claude-sonnet-5.5", 3],
    ["openai/gpt-6.1-sol", 3],
    ["google/gemini-3.1-pro-preview", 3],
    ["moonshotai/kimi-k2.7-code", 3],
    // General-purpose peers of GLM 5.2 on Fusion Quality and Prometheus.
    ["deepseek/deepseek-v4-pro", 2],
    ["deepseek/deepseek-v4.1-flash", 2],
    ["minimax/minimax-m3", 2],
    ["minimax/minimax-m4", 2],
    ["google/gemma-4-31b-it", 2],
    ["xiaomi/mimo-v2.6-pro", 2],
    ["z-ai/glm-5.3", 2],
    // Compact, small-active-parameter and lightweight worker models.
    ["cohere/command-r7b-12-2024", 1],
    ["deepseek/deepseek-v4-flash", 1],
    ["google/gemma-4-26b-a4b-it", 1],
    ["openai/gpt-oss-20b", 1],
    ["qwen/qwen4-35b-a3b", 1],
    ["thinkingmachines/inkling-2-small", 1],
    ["upstage/solar-mini-4-5", 1],
  ]);
  const DISPLAY_NAMES = ["Unranked", "Efficient", "Professional", "Advanced", "Frontier"];
  const VERTICES = {
    quality: { x: 500, y: 74 },
    cost: { x: 92, y: 824 },
    speed: { x: 908, y: 824 },
  };
  const QUALITY_LEVELS = [
    { key: "simple", label: "All tiers", detail: "Incl. unranked", floor: 0 },
    { key: "balanced", label: "Balanced", detail: "Professional+", floor: 2 },
    { key: "smart", label: "Smart", detail: "Advanced+", floor: 3 },
    { key: "frontier", label: "Frontier", detail: "Frontier only", floor: 4 },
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
      body: "Verified inference from operators selected by TrustedRouter for operator physical security and reliability history.",
    },
    0: {
      title: "Open upstream routing",
      body: "The gateway remains attested and stores no prompt or output. Upstream retention follows the exact provider route shown.",
    },
    2: {
      title: "Zero-retention routes only",
      body: "Every displayed endpoint has an explicit zero-retention commitment in its provider-specific catalog policy.",
    },
    3: {
      title: "Verified provider compute only",
      body: "Every displayed endpoint requires verified provider confidential compute, end-to-end encryption and explicit zero data retention.",
    },
  };

  const state = {
    catalog: null,
    privacy: 0,
    quality: "simple",
    speed: "any",
    metric: "ttlt",
    finishWeight: 0.6,
    same: false,
    domain: null,
    selected: null,
    comparison: null,
    preference: { quality: 0.34, cost: 0.33, speed: 0.33 },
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
      const endpoints = Array.isArray(model?.endpoints) ? model.endpoints.filter(validEndpoint) : [];
      const unranked = model?.quality === null;
      if (!model || typeof model.id !== "string" || typeof model.name !== "string" || !endpoints.length
        || (!unranked && (!model.quality?.tier || !Number.isInteger(score) || score < 1 || score > 4))) {
        return null;
      }
      const quality = unranked ? { tier: "Unranked", score: 0 } : model.quality;
      return { ...model, quality, endpoints };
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
    return { ...payload, models, routes, decisions };
  }

  function endpointsFor(model) {
    return model.endpoints.filter((endpoint) => {
      if (state.privacy === 4) return endpoint.privacy_tier === 4;
      if (state.privacy === 1) return endpoint.stores_content === false;
      if (state.privacy === 2) return endpoint.zero_data_retention === true;
      if (state.privacy === 3) {
        return endpoint.confidential_compute === true && endpoint.e2ee === true && endpoint.zero_data_retention === true;
      }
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
    if (facts.fastest.first && facts.fastest.first !== endpoint) {
      const start = facts.fastest.first;
      return `~${(full / 1000).toFixed(1)} s TTLT (1K) via ${endpoint.provider_name} · ${routeTime(start, "ttft")} ms TTFT via ${start.provider_name}`;
    }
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
      if (state.same && state.finishWeight > 0 && state.finishWeight < 1
          && (!ms || !routeTime(endpoint, "ttft"))) return false;
      if (limit !== null && (ms === null || ms > limit)) return false;
      if (ms !== null && (!fastest || ms < fastest.ms)) fastest = { endpoint, ms };
      return true;
    });
    if (!endpoints.length) return null;
    if (!model.quality.score && !endpoints.some((e) => routeTime(e, "ttft") || routeTime(e, "ttlt"))) return null;
    const cheapest = [...endpoints].sort((left, right) => routePrice(left) - routePrice(right))[0];
    return {
      model,
      endpoints,
      cheapest,
      blendedPrice: routePrice(cheapest),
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
    return facts.model.quality.score >= qualityLevel().floor;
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
    return (finish, start) => {
      const ms = routeTime(start, "ttft");
      if (state.metric === "ttft") return first(ms);
      const complete = last(routeTime(finish, "ttlt"));
      if (!ms || state.finishWeight === 1) return complete;
      return (1 - state.finishWeight) * first(ms) + state.finishWeight * complete;
    };
  }

  function timedOffer(facts, score, valueOnly = false) {
    const start = !state.same && state.metric === "ttlt" && state.finishWeight < 1 ? fastestStart(facts) : null;
    const firstMs = start && routeTime(start, "ttft");
    let best = null;
    for (const endpoint of facts.endpoints) {
      const ms = routeTime(endpoint, state.metric);
      if (!ms) continue;
      if (valueOnly && (endpoint.usage_type !== "Credits" || routePrice(endpoint) > VALUE_PRICE_LIMIT
          || ms > speedLevels()[0].limit)) continue;
      const first = firstMs && firstMs < (routeTime(endpoint, "ttft") ?? Infinity) ? start : endpoint;
      const speed = score(endpoint, first);
      if (!best || speed > best.speed || (speed === best.speed && (ms < best.ms
          || (ms === best.ms && routePrice(endpoint) < routePrice(best.endpoint))))) {
        best = { ms, endpoint, first, speed };
      }
    }
    return best;
  }

  function balance(speed, cost) {
    return (speed ** 2 - cost ** 2) / (speed ** 2 + cost ** 2);
  }

  function scoreFacts(factsList) {
    const prices = lowerIsBetter(factsList.map((facts) => facts.blendedPrice));
    return factsList.map((facts) => {
      // Unranked models can compete on price and speed, never on an invented grade.
      const qualityScore = facts.model.quality.score / 4;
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
    return {
      x: weights.quality * VERTICES.quality.x + weights.cost * VERTICES.cost.x + weights.speed * VERTICES.speed.x,
      y: weights.quality * VERTICES.quality.y + weights.cost * VERTICES.cost.y + weights.speed * VERTICES.speed.y,
    };
  }

  function pointWeights(x, y) {
    const a = VERTICES.quality;
    const b = VERTICES.cost;
    const c = VERTICES.speed;
    const denominator = (b.y - c.y) * (a.x - c.x) + (c.x - b.x) * (a.y - c.y);
    let quality = ((b.y - c.y) * (x - c.x) + (c.x - b.x) * (y - c.y)) / denominator;
    let cost = ((c.y - a.y) * (x - c.x) + (a.x - c.x) * (y - c.y)) / denominator;
    let speed = 1 - quality - cost;
    quality = Math.max(0, quality);
    cost = Math.max(0, cost);
    speed = Math.max(0, speed);
    const total = quality + cost + speed || 1;
    return { quality: quality / total, cost: cost / total, speed: speed / total };
  }

  function tierClass(tier) {
    if (tier >= 3) return "tier-3";
    if (tier >= 2) return "tier-2";
    return "tier-0";
  }

  function tierShortLabel(tier) {
    if (tier === 4) return "Trusted";
    if (tier >= 3) return "Verified";
    if (tier >= 2) return "ZDR";
    if (tier === 1) return "No-store";
    return "Open";
  }

  function drawScaffold() {
    dom.triangle.replaceChildren();
    dom.triangle.appendChild(svgElement("polygon", {
      points: `${VERTICES.quality.x},${VERTICES.quality.y} ${VERTICES.cost.x},${VERTICES.cost.y} ${VERTICES.speed.x},${VERTICES.speed.y}`,
      fill: "var(--surface)",
      stroke: "var(--text)",
      "stroke-width": 2.5,
    }));
    for (const amount of [0.2, 0.4, 0.6, 0.8]) {
      for (const axis of ["quality", "cost", "speed"]) {
        const other = ["quality", "cost", "speed"].filter((name) => name !== axis);
        const start = barycentricPoint({ [axis]: amount, [other[0]]: 1 - amount, [other[1]]: 0 });
        const end = barycentricPoint({ [axis]: amount, [other[0]]: 0, [other[1]]: 1 - amount });
        dom.triangle.appendChild(svgElement("line", {
          x1: start.x, y1: start.y, x2: end.x, y2: end.y,
          stroke: "var(--border)", "stroke-width": 1,
        }));
      }
    }
    const labels = [
      ["Intelligence", 500, 42, "var(--quality)", "middle"],
      ["Low cost", 60, 880, "var(--text)", "start"],
      ["Speed", 940, 880, "var(--text)", "end"],
    ];
    for (const [label, x, y, fill, anchor] of labels) {
      const text = svgElement("text", { x, y, fill, "text-anchor": anchor, "font-size": 28, "font-weight": 600 });
      text.textContent = label;
      if (anchor === "end") dom.speedAxis = text;
      dom.triangle.appendChild(text);
    }
    dom.linksLayer = svgElement("g", { "aria-hidden": "true" });
    dom.pointsLayer = svgElement("g");
    dom.preferenceLayer = svgElement("g", { "aria-hidden": "true" });
    dom.triangle.append(dom.linksLayer, dom.pointsLayer, dom.preferenceLayer);
  }

  function chartPoint({ displayLevel, balance }, positions) {
    // Each tier owns a band. Stagger near-ties within that band instead
    // of drawing them on top of one another or moving them to the next tier.
    const quality = displayLevel ? displayLevel * 0.185 + 0.115 : state.comparison.decisions.length ? 0.14 : 0.105;
    const center = VERTICES.quality.x;
    const base = VERTICES.cost.y;
    const height = base - VERTICES.quality.y;
    const half = VERTICES.speed.x - center;
    const x = center + (half * (1 - quality) - 19) * balance;
    const y = base - height * quality;
    const dense = !displayLevel && state.comparison.routes.length > 50;
    const gap = dense ? 19 : 40;
    for (let shift = 0; shift < 2 * half; shift += gap) {
      const lanes = dense ? [0, -19, 19, -38, 38, -57, 57] : [0, -40, 40];
      for (const dy of lanes) {
        if (!displayLevel && (y + dy < 671 || (state.comparison.decisions.length && y + dy > 752))) continue;
        const width = half * (y + dy - VERTICES.quality.y) / height - 16;
        for (const candidate of [x - shift, x + shift]) {
          const cx = Math.min(center + width, Math.max(center - width, candidate));
          if (positions.every((p) => Math.hypot(p.x - cx, p.y - y - dy) >= gap - 1)) {
            return { x: cx, y: y + dy };
          }
        }
      }
    }
    return { x, y };
  }

  function labelPoints(positions, handle) {
    const occupied = [{ ...handle, w: 68, h: 90 }, ...positions.map(({ x, y }) => ({ x, y, w: 52, h: 52 }))];
    if (state.comparison.decisions.length) occupied.push({ x: 500, y: 770, w: 760, h: 2 });
    // Try each side of a marker. Leave dense labels to the tooltip.
    const boxes = positions.map(({ caption }) => caption.getBBox());
    for (const [index, { x, y, caption }] of positions.entries()) {
      const box = boxes[index];
      const w = box.width + 16;
      const h = box.height + 10;
      const spot = [
        [x, y - 26 - h / 2], [x, y + 26 + h / 2],
        [x - 26 - w / 2, y], [x + 26 + w / 2, y],
        [x - w / 3, y - 26 - h / 2], [x + w / 3, y - 26 - h / 2],
        [x - w / 3, y + 26 + h / 2], [x + w / 3, y + 26 + h / 2],
      ].find(([cx, cy]) => cx - w / 2 >= 4 && cx + w / 2 <= 996 && cy + h / 2 < 848
        && occupied.every((p) => Math.abs(p.x - cx) >= (p.w + w) / 2 || Math.abs(p.y - cy) >= (p.h + h) / 2));
      if (!spot) {
        caption.remove();
        continue;
      }
      occupied.push({ x: spot[0], y: spot[1], w, h });
      caption.setAttribute("x", spot[0] - x);
      caption.setAttribute("y", spot[1] - y - box.y - box.height / 2);
    }
  }

  // Only the route with the quoted price and qualifying time can earn a value marker.
  function comparisonRoute(facts, score) {
    const offer = timedOffer(facts, score, true);
    const best = offer || facts.fastest;
    const value = Boolean(offer);
    const estimate = !facts.model.quality.score && DISPLAY_CLASSES.get(facts.model.id);
    const displayLevel = estimate || facts.model.quality.score;
    const displayTier = estimate ? `${DISPLAY_NAMES[estimate]} (estimate)` : facts.model.quality.tier;
    return {
      ...facts, fastest: best, cheapest: best.endpoint, blendedPrice: routePrice(best.endpoint),
      value, displayLevel, displayTier,
    };
  }

  function comparisonRow({ model, fastest, blendedPrice, value, displayTier }) {
    const row = htmlElement("tr");
    const name = htmlElement("td");
    const pick = htmlElement("button", "", model.name);
    pick.type = "button";
    pick.title = model.id;
    if (value) pick.prepend(htmlElement("i", "value-key"));
    const { provider_name: provider, usage_type: usage } = fastest.endpoint;
    pick.appendChild(htmlElement("small", "", `${provider}${usage === "Credits" ? "" : " (" + usage + ")"} · ${displayTier}`));
    if (state.metric === "ttlt" && state.finishWeight < 1) {
      const first = routeTime(fastest.first, "ttft");
      const via = fastest.first !== fastest.endpoint ? " via " + fastest.first.provider_name : "";
      pick.appendChild(htmlElement("small", "", first ? first + " ms TTFT" + via : "TTLT only"));
    }
    name.appendChild(pick);
    row.append(name, htmlElement("td", "", formatDollars(blendedPrice)), htmlElement("td", "", timeLabel(fastest.ms)));
    return { row, pick };
  }

  function decisionRows() {
    const { limit } = speedLevel();
    const eligible = state.privacy === 0 && qualityLevel().floor === 0 && state.metric === "ttlt"
      ? state.catalog.decisions.filter((d) => !limit || d.decision_ms <= limit) : [];
    dom.decisionToggle.hidden = !eligible.length;
    dom.decisionCount.textContent = `${eligible.length} decision models`;
    const decisions = dom.includeDecisions.checked ? eligible : [];
    dom.decisionKey.hidden = dom.decisionComparison.hidden = !decisions.length;
    dom.decisionRows.replaceChildren();
    const time = scale(decisions.map((d) => d.decision_ms));
    const cost = scale(decisions.map((d) => d.usd_per_1k_decisions));
    return decisions.sort((a, b) => a.decision_ms - b.decision_ms).map((d) => {
      const label = d.id.split("/").pop().replace(/-1\.0$/, "").toUpperCase();
      const scope = d.timing_scope === "client" ? "Client" : "Host";
      const price = formatDollars(d.usd_per_1k_decisions * 1_000_000);
      const detail = `${scope} median · ${d.decision_ms} ms · ${price} / 1K decisions`;
      const row = htmlElement("tr");
      const name = htmlElement("td");
      const pick = htmlElement("button", "", d.id);
      pick.type = "button";
      pick.appendChild(htmlElement("small", "", scope + " timing"));
      name.appendChild(pick);
      row.append(name, htmlElement("td", "", price), htmlElement("td", "", d.decision_ms + " ms"));
      dom.decisionRows.appendChild(row);
      const item = { id: d.id, label, detail, balance: balance(time(d.decision_ms), cost(d.usd_per_1k_decisions)) };
      pick.addEventListener("click", () => {
        dom.triangle.focus({ preventScroll: true });
        dom.triangle.scrollIntoView({ block: "center" });
        const bounds = item.point.getBoundingClientRect();
        decisionTooltip(item, bounds.left, bounds.top);
      });
      return item;
    });
  }

  // Decisions share neither the units nor the intelligence scale of chat.
  function plotDecisions(positions) {
    const decisions = state.comparison.decisions;
    if (!decisions.length) return;
    dom.linksLayer.appendChild(svgElement("line", {
      x1: 120, x2: 880, y1: 770, y2: 770, stroke: "var(--muted)", "stroke-width": 2,
    }));
    for (const item of decisions) {
      const ideal = 500 + 368 * item.balance;
      let x = ideal;
      for (let i = 0; i < 40; i++) {
        const candidate = ideal + (i % 2 ? 1 : -1) * Math.ceil(i / 2) * 45;
        if (candidate < 132 || candidate > 868 || positions.some((p) => Math.abs(p.x - candidate) < 44 && p.y === 797)) continue;
        x = candidate;
        break;
      }
      const group = svgElement("g", {
        transform: `translate(${x},797)`, "data-decision-id": item.id, role: "img",
        "aria-label": item.id + ", " + item.detail,
      });
      item.point = svgElement("rect", { x: -20, y: -20, width: 40, height: 40, fill: "transparent" });
      const marker = svgElement("rect", {
        x: -11, y: -11, width: 22, height: 22, fill: "var(--yellow)", stroke: "var(--text)", "stroke-width": 2,
      });
      const caption = svgElement("text", { class: "model-caption", "aria-hidden": "true" });
      caption.textContent = item.label;
      group.append(item.point, marker, caption);
      group.addEventListener("pointerdown", (event) => {
        event.stopPropagation();
        decisionTooltip(item, event.clientX, event.clientY);
      });
      dom.pointsLayer.appendChild(group);
      positions.push({ x, y: 797, caption, priority: 0 });
    }
  }

  function decisionTooltip(item, x, y) {
    dom.tooltip.replaceChildren(htmlElement("h3", "", item.id), htmlElement("p", "", item.detail));
    positionTooltip(x, y);
  }

  function drawComparison(timed, metric, score) {
    // Exact offers and coordinates depend on filters, not the draggable weights.
    const key = [state.metric, state.privacy, state.speed, state.quality, state.same, state.finishWeight, dom.includeDecisions.checked].join("/");
    if (state.comparison?.key === key) return state.comparison.routes;
    const quickLimit = speedLevels()[0].limit;
    const routes = timed.map((facts) => comparisonRoute(facts, score))
      .sort((a, b) => b.fastest.speed - a.fastest.speed || a.fastest.ms - b.fastest.ms || a.blendedPrice - b.blendedPrice || a.model.id.localeCompare(b.model.id));
    const cost = scale(routes.map((r) => r.blendedPrice));
    for (const route of routes) {
      const { speed } = route.fastest;
      route.balance = (balance(speed, cost(route.blendedPrice)) + 2 * speed - 1) / 2;
    }
    const byId = new Map(routes.map((facts) => [facts.model.id, facts]));
    state.comparison = { key, routes, byId, decisions: decisionRows() };
    const split = routes.filter((r) => r.fastest.first !== r.fastest.endpoint).length;
    dom.splitSummary.textContent = split ? `${split} ${split === 1 ? "model uses" : "models use"} different start and finish routes` : "";
    if (!byId.has(state.selected)) state.selected = null;
    hideTooltip();
    dom.compareLink.hidden = dom.routeComparison.hidden = !routes.length;
    dom.routeRows.replaceChildren();
    if (!routes.length) return routes;
    const count = `${routes.length} timed model${routes.length === 1 ? "" : "s"}`;
    dom.compareLink.textContent = `List all ${count}`;
    dom.routeMetric.textContent = metric === "TTLT" ? "Est. TTLT · 1K" : "TTFT";
    const values = routes.filter((row) => row.value);
    const price = (VALUE_PRICE_LIMIT / 1_000_000).toFixed(2);
    const limit = metric === "TTLT" ? `${quickLimit / 1000} s` : `${quickLimit} ms`;
    dom.valueSummary.textContent = `${values.length} value pick${values.length === 1 ? "" : "s"} · ≤ ${limit} ${metric} · ≤ $${price}/M blended`;
    for (const route of routes) {
      const { row, pick } = comparisonRow(route);
      pick.addEventListener("click", () => {
        state.selected = route.model.id;
        render();
        dom.triangle.focus({ preventScroll: true });
        dom.triangle.scrollIntoView({ block: "center" });
        const bounds = route.point.getBoundingClientRect();
        renderTooltip(route, bounds.left, bounds.top);
      });
      route.row = row;
      dom.routeRows.appendChild(row);
    }
    return routes;
  }

  function drawChart(ranked, score) {
    dom.linksLayer.replaceChildren();
    dom.pointsLayer.replaceChildren();
    dom.preferenceLayer.replaceChildren();
    const full = state.metric === "ttlt";
    const metric = full ? "TTLT" : "TTFT";
    dom.speedAxis.textContent = full ? "Speed" : "First token";
    dom.speedLabel.textContent = dom.speedAxis.textContent;
    dom.triangle.setAttribute("aria-label", `Intelligence by model tier, low cost and speed by ${full ? "weighted start and estimated finish for 1,000 tokens" : "median time to first token"}`);
    const timed = ranked.filter((facts) => facts.fastest);
    const routes = drawComparison(timed, metric, score);
    dom.chartTitle.textContent = full ? "Time to last token · 1K tokens" : "Time to first token";
    const counts = [`${routes.length} plotted`];
    const unknown = routes.filter((r) => !r.displayLevel).length;
    if (unknown) {
      counts.push(`${unknown} below line: no tier`);
      dom.linksLayer.appendChild(svgElement("line", {
        x1: 185, x2: 815, y1: 654, y2: 654, stroke: "var(--muted)", "stroke-width": 2, "stroke-dasharray": "7 7",
      }));
    }
    counts.push(`${ranked.length - timed.length} without ${metric}`);
    dom.chartSummary.textContent = counts.join(" · ");
    const preferencePoint = barycentricPoint(state.preference);
    // Missing timings have no speed coordinate. Never put them at Low Cost.
    const positions = [];
    for (const facts of routes) {
      const point = chartPoint(facts, positions);
      const top = facts.model.id === ranked[0]?.model.id;
      const selected = facts.model.id === state.selected;
      facts.row.classList.toggle("active", selected);
      const detail = `${facts.model.name}, ${facts.displayTier}, ${speedText(facts)}`;
      const group = svgElement("g", {
        transform: `translate(${point.x},${point.y})`,
        "data-model-id": facts.model.id,
        "data-class": facts.model.quality.score ? "tier" : facts.displayLevel ? "estimated" : "unknown",
        role: "img",
        "aria-label": detail,
      });
      group.style.cursor = "pointer";
      const title = svgElement("title");
      title.textContent = detail;
      group.appendChild(title);
      const radius = top ? 14 : !facts.displayLevel && routes.length > 50 ? 7 : 11;
      facts.point = svgElement("circle", { r: radius === 7 ? 10 : 19, fill: "transparent" });
      group.appendChild(facts.point);
      if (top) {
        group.appendChild(svgElement("circle", { r: radius + 8, fill: "none", stroke: "var(--text)", "stroke-width": 2, opacity: 0.75 }));
      }
      if (selected && !top) {
        group.appendChild(svgElement("circle", { r: radius + 5, fill: "none", stroke: "var(--quality)", "stroke-width": 1.5, opacity: 0.7 }));
      }
      const tier = facts.fastest.endpoint.privacy_tier;
      const color = facts.value ? "var(--value)" : tier >= 3 ? "var(--tee)" : tier >= 2 ? "var(--zdr)" : "var(--open)";
      const outline = !facts.model.quality.score && facts.displayLevel;
      if (facts.value) group.setAttribute("data-value", "true");
      group.appendChild(svgElement(facts.value ? "rect" : "circle", {
        ...(facts.value ? {
          x: -radius, y: -radius, width: radius * 2, height: radius * 2, transform: "rotate(45)",
        } : { r: radius }),
        fill: outline ? "var(--surface)" : color,
        stroke: outline ? color : "var(--text)",
        "stroke-width": outline ? 4 : top ? 3 : 1.5,
      }));
      const caption = svgElement("text", { class: "model-caption", "aria-hidden": "true" });
      caption.textContent = facts.model.name.replace(/^[^:]+: /, "");
      group.appendChild(caption);
      positions.push({ ...point, caption, priority: selected ? 4 : top ? 3 : facts.value ? 2 : facts.displayLevel ? 1 : 0 });
      dom.pointsLayer.prepend(group);
      if (top) {
        dom.linksLayer.appendChild(svgElement("line", {
          x1: preferencePoint.x, y1: preferencePoint.y, x2: point.x, y2: point.y,
          stroke: "var(--text)", "stroke-width": 1.5, "stroke-dasharray": "5 6", opacity: 0.5,
        }));
      }
    }
    plotDecisions(positions);
    labelPoints(positions.sort((a, b) => b.priority - a.priority), preferencePoint);
    const handle = svgElement("g", { transform: `translate(${preferencePoint.x},${preferencePoint.y})` });
    handle.appendChild(svgElement("circle", { r: 22, fill: "var(--text)", "fill-opacity": 0.12 }));
    handle.appendChild(svgElement("circle", { r: 12, fill: "var(--yellow)", stroke: "var(--text)", "stroke-width": 3 }));
    handle.appendChild(svgElement("circle", { r: 4, fill: "var(--text)" }));
    const label = svgElement("text", { x: 0, y: -27, fill: "var(--text)", "text-anchor": "middle", "font-size": 13, "font-weight": 800 });
    label.textContent = "YOU";
    handle.appendChild(label);
    dom.preferenceLayer.appendChild(handle);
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
    node.textContent = `${endpoint.provider_name} · ${endpoint.usage_type} · ${tierShortLabel(endpoint.privacy_tier)}`;
    if (url) {
      node.href = url;
      node.target = "_blank";
      node.rel = endpoint.provider_policy_rel || "nofollow noopener";
      node.title = `${endpoint.provider_name} provider policy`;
    }
    return node;
  }

  function reasonFor(facts, ranked) {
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
    name.appendChild(htmlElement("span", "tier-label", facts.model.quality.tier));
    name.appendChild(htmlElement("span", "reason-badge", reasonFor(facts, ranked)));
    body.append(name, htmlElement("div", "model-id", facts.model.id));

    const tags = htmlElement("div", "tags");
    for (const tag of facts.model.tags.slice(0, 5)) tags.appendChild(htmlElement("span", "tag", tag));
    if (facts.model.open_weights) tags.appendChild(htmlElement("span", "tag", "open weights"));
    body.appendChild(tags);

    const routes = htmlElement("div", "provider-routes");
    for (const endpoint of facts.endpoints) routes.appendChild(providerRoute(endpoint));
    body.appendChild(routes);
    body.appendChild(htmlElement(
      "div",
      "route-guard",
      state.privacy === 4
        ? "Filtered to confidential routes from Trusted operators."
        : state.privacy >= 3
        ? "Filtered to verified confidential compute + E2EE + ZDR provider routes."
        : state.privacy >= 2
          ? "Filtered to provider routes with an explicit zero-retention guarantee."
          : "No upstream retention floor. Check each provider route above.",
    ));

    const metrics = htmlElement("div", "model-metrics");
    metrics.appendChild(htmlElement("strong", "", `${formatDollars(facts.cheapest.completion_price_microdollars_per_million_tokens)}/M out`));
    metrics.appendChild(htmlElement("span", "", `${formatDollars(facts.cheapest.prompt_price_microdollars_per_million_tokens)}/M in via ${facts.cheapest.provider_name}`));
    metrics.appendChild(htmlElement("span", "", `${formatContext(facts.model.context_length)} context`));
    metrics.appendChild(htmlElement("span", "route-latency", speedText(facts)));
    metrics.appendChild(htmlElement("span", `privacy-badge ${tierClass(state.privacy)}`, `${tierShortLabel(state.privacy)} qualified`));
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
    if (state.privacy >= 2) return [routeById("trustedrouter/zdr")].filter(Boolean);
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
    dom.routeRecommendation.appendChild(htmlElement("h2", "", state.privacy ? "Keep the privacy floor automatic." : "Let the router choose per request."));
    dom.routeRecommendation.appendChild(htmlElement(
      "p",
      "",
      state.privacy
        ? "These aliases enforce the selected upstream privacy level in the gateway before provider authorization."
        : "These aliases optimize routes without claiming an upstream privacy guarantee. Select ZDR or Verified when that guarantee is required.",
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
        if (full && endpoint.performance.ttlt_source === "prepaid_7d") row.title += " · 7-day credit routes";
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
    dom.tooltip.appendChild(htmlElement("p", "", `${facts.model.id} · ${facts.displayTier}`));
    dom.tooltip.appendChild(htmlElement("p", "", `${facts.fastest.endpoint.usage_type} · ${tierShortLabel(facts.fastest.endpoint.privacy_tier)} · ${formatDollars(facts.blendedPrice)}/M blended`));
    dom.tooltip.appendChild(htmlElement("p", "", `${formatDollars(facts.cheapest.prompt_price_microdollars_per_million_tokens)}/M in · ${formatDollars(facts.cheapest.completion_price_microdollars_per_million_tokens)}/M out via ${facts.cheapest.provider_name}`));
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
      if (state.same) {
        f.cheapest = f.fastest.endpoint;
        f.blendedPrice = routePrice(f.cheapest);
      }
    }
    const byMatch = (left, right) => right.matchScore - left.matchScore;
    const ranked = state.preference.speed > 0
      ? [
        ...scoreFacts(timed).sort(byMatch),
        ...scoreFacts(facts.filter((f) => !f.fastest)).sort(byMatch),
      ]
      : scoreFacts(facts).sort(byMatch);
    drawChart(ranked, score);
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

  function updatePreferenceFromPointer(event) {
    const point = svgPoint(event);
    state.preference = pointWeights(point.x, point.y);
    render();
  }

  function adjustPreference(axis, amount) {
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
      const modelNode = event.target.closest?.("[data-model-id]");
      if (modelNode) {
        state.selected = modelNode.dataset.modelId;
        render();
        const facts = state.comparison.byId.get(state.selected);
        if (facts) renderTooltip(facts, event.clientX, event.clientY);
        return;
      }
      hideTooltip();
      state.dragging = true;
      dom.triangle.setPointerCapture?.(event.pointerId);
      updatePreferenceFromPointer(event);
    });
    dom.triangle.addEventListener("pointermove", (event) => {
      if (state.dragging) {
        updatePreferenceFromPointer(event);
        return;
      }
      const modelNode = event.target.closest?.("[data-model-id]");
      const decision = event.target.closest?.("[data-decision-id]");
      if (decision) {
        const item = state.comparison.decisions.find((d) => d.id === decision.dataset.decisionId);
        decisionTooltip(item, event.clientX, event.clientY);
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
      "chartTitle", "chartSummary", "speedLabel", "timingList",
      "compareLink", "routeRows", "routeMetric",
      "routeComparison", "valueSummary", "weight", "startWeight", "finishWeight", "same", "splitSummary",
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
    dom.same.addEventListener("change", () => {
      state.same = dom.same.checked;
      render();
    });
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
