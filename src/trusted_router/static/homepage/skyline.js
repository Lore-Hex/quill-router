// Homepage hero: a night skyline drawn from the live catalog.
// A building per lab, a window per model. Blinds close as the model's most private route gets more private.
(() => {
"use strict";
const top = document.getElementById("top");
const data = document.getElementById("skyline-data");
const canvas = document.getElementById("skyline");
const filter = top && top.querySelector(".sky-filter");
const key = top && top.querySelector(".sky-key");
if (!data || !canvas || !filter || !key) return;
const MODELS = JSON.parse(data.textContent);
const ctx = canvas.getContext("2d");
if (!ctx || !MODELS.length) return;

const INK = "#151311", CREAM = "#FAF8F4", GLOW = "#C8963A", FURNITURE = "#6f4a12", YELLOW = "#FFC800", STREET_LINE = "#3a352f";
const LEVELS = ["Open", "ZDR", "Confidential", "Trusted"];
const LEVEL_COLORS = ["#d8d2c8", "#9B93F5", "#BFE3EC", "#C9E265"];
const WALLS = ["#2b2622", "#231f1b", "#312b26"];
const SANS = '"ABC Pelikan",Helvetica,Arial,sans-serif';
const OTHER_LABS = "More labs";

// Labs kept as the screen narrows, first to last. Every size mixes open models from
// China, closed models, and open models from the US and Europe. Never labelled on the page.
const KEEP = ["DeepSeek", "Anthropic", "NVIDIA", "Qwen", "OpenAI", "Mistral", "Z.ai", "Google", "Thinking Machines", "Moonshot", "Grok", "Amazon", "MiniMax", "Meta", "Reflection", "Xiaomi", "IBM", "Tencent", "StepFun", "ByteDance"];
// Order along the street: beside the copy the tall buildings stand on the right; under centered copy, at both ends.
const STREET = {
  left: [OTHER_LABS, "StepFun", "IBM", "Reflection", "Tencent", "ByteDance", "Xiaomi", "MiniMax", "Amazon", "NVIDIA", "Mistral", "Thinking Machines", "Moonshot", "Anthropic", "Meta", "Qwen", "OpenAI", "Z.ai", "Google", "DeepSeek", "Grok"],
  center: ["Qwen", "Anthropic", "Mistral", "DeepSeek", "NVIDIA", "Xiaomi", "IBM", OTHER_LABS, "Reflection", "Tencent", "Amazon", "ByteDance", "StepFun", "MiniMax", "Thinking Machines", "Moonshot", "Meta", "Z.ai", "Grok", "OpenAI", "Google"],
};
// Share of the free height a building may use where nothing sits above it.
const TALL = {
  left: { NVIDIA: .4, Mistral: .5, "Thinking Machines": .35, Moonshot: .62, Anthropic: .8, Meta: .55, Qwen: 1, OpenAI: .74, "Z.ai": .6, Google: .92, DeepSeek: 1, Grok: .6 },
  center: { Qwen: .9, Anthropic: 1, Mistral: .6, DeepSeek: .8, NVIDIA: .5, Moonshot: .6, Meta: .7, "Z.ai": .5, Grok: .7, OpenAI: 1, Google: .9 },
};
// Steps down in detail until windows are big enough: [labs, windows per lab, windows in "More labs"].
const STEPS = [[20, 99, 99], [20, 16, 40], [20, 14, 24], [18, 12, 18], [16, 12, 14], [14, 12, 12], [12, 12, 0], [11, 10, 0], [10, 10, 0], [9, 9, 0], [8, 9, 0], [7, 8, 0], [6, 8, 0], [6, 6, 0], [5, 6, 0]];

// ZDR is a promise. Confidential can be checked. Trusted adds our own review of the operator.
const WORDS = [
  "Choose how private your prompts need to be.",
  "ZDR: the provider commits to zero data retention. You take their word for it.",
  "Confidential: ZDR, plus end-to-end encryption to hardware that proves what it’s running.",
  "Trusted: Confidential, from operators we reviewed for physical security and reliability.",
];

const clamp = (value, low = 0, high = 1) => Math.max(low, Math.min(high, value));
const randomFrom = (seed) => () => (seed = seed * 16807 % 2147483647) / 2147483647;
const easing = (rate, dt) => 1 - Math.pow(rate, dt);
const signLines = (lab) => lab === "Thinking Machines" ? lab.split(" ") : [lab];
const still = matchMedia("(prefers-reduced-motion: reduce)");
const wide = matchMedia("(min-width: 1000px)"); // same breakpoint as skyline.css
const copy = top.querySelector(".copy");
const buttons = [...filter.querySelectorAll("button")];

let W, H, D, C; // hero size, device pixel ratio (2 at most), and the box around the copy
let phone = false, side = "left", signSize = 13;
let floor = 0; // lowest privacy level shown
let pointer = null, keyWindow = null; // where the mouse is; the window reached by arrow keys
let frameId = 0, lastFrame = 0, inView = true, clock = 0, opened = false;

const boxOf = (el) => {
  const r = el.getBoundingClientRect(), t = top.getBoundingClientRect();
  return { x: r.left - t.left, y: r.top - t.top, r: r.right - t.left, b: r.bottom - t.top };
};
const measure = () => {
  const t = top.getBoundingClientRect();
  W = t.width; H = t.height; D = Math.min(2, devicePixelRatio || 1); phone = W < 700;
  signSize = phone ? 11 : H < 780 ? 12 : 13;
  canvas.width = Math.round(W * D); canvas.height = Math.round(H * D);
  const heading = boxOf(copy.querySelector("h1")), actions = [...copy.querySelectorAll(".button")].map(boxOf);
  const range = document.createRange(); range.selectNodeContents(copy.querySelector(".sub"));
  const text = boxOf(range);
  C = {
    x: Math.min(heading.x, text.x, ...actions.map((a) => a.x)), y: heading.y,
    r: Math.max(heading.r, text.r, ...actions.map((a) => a.r)),
    b: Math.max(...actions.map((a) => a.b)) + (phone ? 8 : 14),
  };
};
const distanceToCopy = (x, y, w = 0, h = 0) => Math.hypot(Math.max(C.x - (x + w), x - C.r, 0), Math.max(C.y - (y + h), y - C.b, 0));

// ---- Privacy filter and its one-line key
let told = null, keyTimer = 0;
const explain = (level) => { clearTimeout(keyTimer); if (told !== level) { told = level; key.textContent = WORDS[level]; } };
const explainSoon = (level, wait) => { clearTimeout(keyTimer); keyTimer = setTimeout(explain, wait, level); };
buttons.forEach((button, level) => {
  button.addEventListener("click", () => {
    floor = level; explain(level);
    buttons.forEach((other) => other.setAttribute("aria-pressed", String(other === button)));
    city.refilter(); wake();
  });
  button.addEventListener("focus", () => explain(level));
  button.addEventListener("pointerenter", () => explainSoon(level, 140));
  for (const event of ["pointerleave", "blur"]) button.addEventListener(event, () => { clearTimeout(keyTimer); keyTimer = setTimeout(() => explain(floor), 200); });
});

// ---- Model card. Strictest first; providers are named for Trusted and Confidential, counted below that.
const card = document.createElement("div");
card.className = "sky-card"; card.setAttribute("aria-hidden", "true"); top.append(card);
const spoken = document.createElement("p");
spoken.className = "sky-spoken"; spoken.setAttribute("role", "status"); top.append(spoken);
let shown = null;
const rowText = (row) => `${LEVELS[row.level]}, ${row.provider || `${row.providers} provider${row.providers > 1 ? "s" : ""}${row.price ? " from" : ""}`}`;
const checkpointCredit = (model) => model.checkpoint_publisher ? `Third-party checkpoint by ${model.checkpoint_publisher}. ` : "";
const fillCard = (model) => {
  if (shown !== model) {
    shown = model; card.textContent = "";
    const name = document.createElement("b"); name.textContent = model.name; card.append(name);
    for (const row of model.rows) {
      const line = document.createElement("div"), price = document.createElement("span");
      line.style.setProperty("--level", row.level ? LEVEL_COLORS[row.level] : "#857c72");
      price.textContent = row.price; line.append(rowText(row), price); card.append(line);
    }
    const note = document.createElement("small");
    note.textContent = checkpointCredit(model) + (model.rows.every((row) => row.level) ? "" : "Open means the provider’s own policy applies. ") + "Price per 1M input tokens.";
    card.append(note);
  }
  card.classList.add("on");
};
const hideCard = () => { shown = null; card.classList.remove("on"); };
const placeCard = (w) => {
  const cw = card.offsetWidth, ch = card.offsetHeight;
  const move = (x, y) => { card.style.transform = `translate(${Math.round(x)}px,${Math.round(y)}px)`; };
  if (phone) return move((W - cw) / 2, Math.max(C.b - 24, w.y - ch - 10));
  const [f, k] = city.controls;
  const hits = (box, x, y) => x < box.r + 6 && x + cw > box.x - 6 && y < box.b + 4 && y + ch > box.y - 4;
  const spots = [
    [w.x + w.w + 12, w.y - 10], [w.x - cw - 12, w.y - 10], [w.x - cw / 2, w.y - ch - 12], [w.x - cw / 2, w.y + w.h + 12],
    [8, w.y - ch - 12], [W - cw - 8, w.y - ch - 12], [f.x - cw - 8, w.y - 40], [f.r + 8, w.y - 40],
    [Math.max(C.r, f.r, k.r) + 12, w.y - ch / 2], [w.x + w.w + 12, H], [w.x - cw - 12, H],
  ];
  let best = null;
  for (const [x0, y0] of spots) {
    const x = clamp(x0, 8, W - cw - 8), y = clamp(y0, 12, H - ch - 8);
    const coversWindow = x < w.x + w.w + 3 && x + cw > w.x - 3 && y < w.y + w.h + 3 && y + ch > w.y - 3;
    const cost = (hits(C, x, y) ? 3000 : 0) + (hits(f, x, y) ? 2000 : 0) + (coversWindow ? 700 : 0) + (hits(k, x, y) ? 300 : 0)
      + Math.hypot(x + cw / 2 - w.x, y + ch / 2 - w.y) * .3;
    if (!best || cost < best[0]) best = [cost, x, y];
  }
  move(best[1], best[2]);
};

// Soft noise that repeats every 256 cells, so the clouds can drift forever.
const NOISE = (() => {
  const size = 256, field = new Float32Array(size * size), random = randomFrom(41), smooth = (a) => a * a * (3 - 2 * a);
  let amplitude = .5;
  for (const period of [8, 16, 32, 64]) {
    const lattice = Array.from({ length: period * period }, random);
    for (let y = 0; y < size; y++) for (let x = 0; x < size; x++) {
      const u = x * period / size, v = y * period / size, i = u | 0, j = v | 0, a = smooth(u - i), b = smooth(v - j), i2 = (i + 1) % period, j2 = (j + 1) % period;
      field[x + y * size] += amplitude * ((lattice[i + j * period] * (1 - a) + lattice[i2 + j * period] * a) * (1 - b) + (lattice[i + j2 * period] * (1 - a) + lattice[i2 + j2 * period] * a) * b);
    }
    amplitude /= 2;
  }
  return field;
})();
const noise = (x, y) => {
  const i = Math.floor(x), j = Math.floor(y), a = x - i, b = y - j, p = i & 255, p2 = (i + 1) & 255, q = (j & 255) << 8, q2 = ((j + 1) & 255) << 8;
  return (NOISE[p + q] * (1 - a) + NOISE[p2 + q] * a) * (1 - b) + (NOISE[p + q2] * (1 - a) + NOISE[p2 + q2] * a) * b;
};

const lamp = { x: 0, y: 0, strength: 0, on: false }; // follows the cursor: clouds part and windows warm around it
const taxi = { x: -60, wait: 2.5, done: false }; // one trip per page load
const plane = { x: -1, y: 0, wait: 5, fade: 1 };
const pick = randomFrom(11);

const city = {
  buildings: [], windows: [], hot: null, flagged: null, idle: 1.2, picks: 0,

  // Lay one street of labs at this window size. The caller searches for the size that fills the width.
  plan(models, size) {
    const byLab = {}, rowHeight = size * 1.12, base = H - 13, out = [];
    for (const model of models) (byLab[model.lab] ||= []).push(model);
    let x = 0;
    ctx.font = `500 ${signSize}px ${SANS}`;
    for (const lab of STREET[side]) {
      const own = byLab[lab];
      if (!own) continue;
      const lines = signLines(lab), sign = (phone ? 20 : 30) + (lines.length - 1) * 14;
      const signWidth = Math.max(...lines.map((line) => ctx.measureText(line).width));
      let columns = Math.max(1, Math.ceil((signWidth - size * .3 - this.gap * (phone ? 1 : 1.6)) / size)), rows = 1;
      for (; columns < 40; columns++) {
        const w = columns * size + size * .3, under = phone || (x + w > this.copyLeft && x < this.copyRight);
        const share = under ? 1 : TALL[side][lab] || .4, room = base - (under ? this.low : C.y + 4) - sign;
        rows = Math.ceil(own.length / columns);
        if (rows <= Math.max(1, Math.floor((room * share - size * .3) / rowHeight))) break;
      }
      const w = columns * size + size * .3;
      out.push({ lab, models: own, x, w, columns, h: rows * rowHeight + size * .42 });
      x += w + this.gap;
    }
    return { out, width: x - this.gap };
  },

  layout() {
    const f = boxOf(filter), k = boxOf(key), left = side === "left";
    this.controls = [f, k];
    this.quiet = { x: Math.min(C.x, f.x), y: f.y, r: Math.max(C.r, f.r), b: k.b + 16 };
    this.low = Math.round(k.b + (phone ? 6 : 12)) + 4; // highest point for anything standing under the copy
    this.copyLeft = left ? -99 : Math.min(C.x, k.x, f.x) - 16;
    this.copyRight = left ? Math.max(C.r, f.r, k.r) + 20 : W - this.copyLeft;
    this.gap = phone ? 5 : 9;
    let best = null, size = 0, smallest = null;
    for (const [labs, perLab, others] of STEPS) {
      const count = {}, keep = KEEP.slice(0, labs);
      const models = MODELS.filter((m) => {
        const i = count[m.lab] = (count[m.lab] || 0) + 1;
        return m.lab === OTHER_LABS ? i <= others : keep.includes(m.lab) && i <= perLab;
      }).sort((a, b) => b.level - a.level);
      let low = 8, high = phone ? 26 : 34;
      for (let i = 0; i < 18; i++) {
        const middle = (low + high) / 2, plan = this.plan(models, middle);
        if (plan.width <= W - 12) { low = middle; best = plan; size = middle; } else high = middle;
      }
      smallest = this.plan(models, 8);
      if (size >= (phone ? 19 : H < 700 ? 24 : 27)) break;
    }
    if (!best) { best = smallest; size = 8; }
    const spread = Math.max(0, W - 12 - best.width) / Math.max(1, best.out.length - 1), base = H - 13, random = randomFrom(31);
    this.size = size; this.hot = null; this.flagged = null; this.idle = 1.2; this.windows = []; keyWindow = null;
    this.buildings = best.out;
    best.out.forEach((b, i) => {
      b.x += 6 + i * spread; b.y = base - b.h; b.wall = WALLS[i % 3]; b.tankRight = random() > .5;
      b.models.forEach((model, j) => {
        const column = j % b.columns, row = Math.floor(j / b.columns), x = b.x + size * .3 + column * size;
        this.windows.push({
          model, x, y: b.y + size * .34 + row * size * 1.12, w: size * .7, h: size * .8,
          // Blinds close in a wave when the page opens. A later resize keeps them as they were.
          blind: (still.matches || opened) && model.level && model.level >= floor ? 1 : 0, light: opened && model.level < floor ? 0 : 1, highlight: 0, room: Math.floor(random() * 6),
          delay: opened ? 0 : .5 + (b.x + column * size) / W * 1.1 + random() * .35,
        });
      });
    });
    this.drawBackdrop();
  },

  // Drawn once per layout: horizon glow, moon, star positions, and a faint far skyline with some familiar tops.
  drawBackdrop() {
    const layer = () => {
      const c = document.createElement("canvas"); c.width = canvas.width; c.height = canvas.height;
      const q = c.getContext("2d"); q.scale(D, D); return [c, q];
    };
    const base = H - 13, left = side === "left", random = randomFrom(77);
    const clear = (x, y, margin) => distanceToCopy(x, y) > margin
      && !(x > this.quiet.x - margin && x < this.quiet.r + margin && y > this.quiet.y - margin && y < this.quiet.b + margin);
    let q;
    [this.sky, q] = layer();
    q.fillStyle = "#17172180"; q.fillRect(0, 0, W, base);
    for (let i = 0; i < 5; i++) { q.fillStyle = "rgba(64,66,128,.05)"; q.fillRect(0, 0, W, H * (.62 - i * .12)); } // night blue overhead, in flat steps
    const reach = phone ? H - this.low + 30 : H * .62;
    for (let i = 0; i < 7; i++) { const h = reach * Math.pow(1 - i / 7, 1.35); q.fillStyle = "rgba(122,92,118,.045)"; q.fillRect(0, base - h, W, h); } // brightest at the street

    let moon = null;
    const mx = Math.round(left ? this.copyRight + (W - this.copyRight) * .4 : W * .9), my = Math.round(left ? Math.max(70, H * .14) : 74);
    if (!phone && (left || clear(mx, my, 46))) {
      moon = { x: mx, y: my };
      for (let y = -8; y < 8; y++) for (let x = -8; x < 8; x++) if (Math.hypot(x + .5, y + .5) < 8) {
        q.fillStyle = Math.hypot(x + 4.3, y + 1.9) < 7.6 ? "#232236" : "#ece5d6"; q.fillRect(mx + x * 4, my + y * 4, 4, 4);
      }
    }
    // Stars are small crosses and squares, well spaced, so none reads as a speck on the screen. Shy ones only show near the cursor.
    this.stars = [];
    const wanted = phone ? 9 : Math.round(W / 38), spacing = phone ? 40 : 62;
    for (let i = 0; i < 900 && this.stars.length < wanted; i++) {
      const n = this.stars.length, big = n % 4 === 0, x = Math.round(random() * W), y = Math.round(18 + random() * H * .5);
      if (!clear(x, y, phone ? 12 : 26) || (moon && Math.hypot(x - moon.x, y - moon.y) < 70) || this.stars.some((s) => Math.hypot(s.x - x, s.y - y) < spacing)) continue;
      this.stars.push({ x, y, big, color: [CREAM, CREAM, "#ffe3ae", "#cfd6ff"][Math.floor(random() * 4)], bright: big ? .95 : .5 + random() * .3, phase: random() * 7, shy: n % 3 === 2 });
    }
    // Two decks of cloud, each a coarse grid of flat blocks: the far one slower, the near one faster.
    this.decks = [[.16, 0, 5, .55], [.3, 80, 9, .515]].map(([alpha, offset, speed, cut]) => {
      const cw = phone ? 16 : 28, ch = phone ? 8 : 14, w = Math.ceil(W / cw) + 2, h = Math.ceil(H * .74 / ch);
      return { alpha, offset, speed, cut, cw, ch, w, h, column: null, shift: 0, cover: new Float32Array(w * h).fill(-1), open: new Float32Array(w * h) };
    });

    [this.far, q] = layer();
    this.beacons = [];
    const FAR = "#262434", NEARER = "#2d2a3e";
    const lights = (x, y, w) => {
      for (let j = y + 7; j < base - 6; j += 9) for (let i = x + 4; i < x + w - 3; i += 6) if (random() < .1) { q.fillStyle = `rgba(214,164,84,${.2 + random() * .25})`; q.fillRect(i, j, 1.6, 2.4); }
    };
    for (const [color, low, high] of [[FAR, .5, 1], [NEARER, .25, .62]]) for (let x = -10; x < W;) {
      const w = (phone ? 12 : 22) + random() * (phone ? 16 : 34), under = x + w > this.copyLeft && x < this.copyRight;
      const roof = under ? this.low + 4 : left ? H * .3 : Math.max(C.y, H * .3), beside = x > this.copyRight || x < this.copyLeft;
      const h = (base - roof) * (low + (high - low) * random()) * (beside ? .62 : .8);
      q.fillStyle = color; q.fillRect(x, base - h, w, h);
      if (random() < .3) q.fillRect(x + w * .3, base - h - 6, w * .3, 6);
      lights(x, base - h, w); x += w + random() * 6;
    }
    if (phone || !left) return;
    const at = (share) => this.copyRight + (W - this.copyRight) * share;
    const block = (x, w, h) => { q.fillStyle = NEARER; q.fillRect(x - w / 2, base - h, w, h); };
    const shape = (...points) => { q.fillStyle = NEARER; q.beginPath(); points.forEach(([x, y], i) => i ? q.lineTo(x, base - y) : q.moveTo(x, base - y)); q.fill(); };
    { // Empire State
      const x = at(.085), h = H * .6;
      for (const [w, share] of [[64, .52], [50, .7], [38, .82], [24, .87], [12, .91]]) block(x, w, h * share);
      block(x, 3, h); lights(x - 19, base - h * .8, 38); this.beacons.push([x, base - h]);
    }
    { // Chrysler
      const x = at(.36), h = H * .55; block(x, 40, h * .72);
      shape([x - 20, h * .72], [x - 13, h * .8], [x - 8, h * .87], [x, h], [x + 8, h * .87], [x + 13, h * .8], [x + 20, h * .72]); lights(x - 20, base - h * .7, 40);
    }
    { // Citigroup's slanted roof
      const x = at(.235), h = H * .46; shape([x - 22, 0], [x - 22, h * .86], [x + 22, h], [x + 22, 0]); lights(x - 22, base - h * .84, 44);
    }
    { // One World Trade Center
      const x = at(.76), h = H * .72; shape([x - 26, 0], [x - 17, h * .84], [x + 17, h * .84], [x + 26, 0]); block(x, 2.5, h); lights(x - 16, base - h * .8, 32); this.beacons.push([x, base - h]);
    }
  },

  cloudAt(x, y) {
    let cover = 0;
    for (const d of this.decks) {
      const i = Math.floor((x + d.shift) / d.cw), j = Math.floor(y / d.ch);
      if (j < d.h && i >= 0 && i < d.w) cover = Math.max(cover, d.cover[i + j * d.w]);
    }
    return cover;
  },
  // Blocky clouds glide across the stars and the moon, step apart around the cursor, then close again.
  moveClouds(dt) {
    const closing = Math.pow(.4, dt), ease = easing(.02, dt);
    for (const d of this.decks) {
      const run = clock * d.speed, column = Math.floor(run / d.cw);
      d.shift = Math.round((run - column * d.cw) * D) / D; // whole device pixels, so blocks never show seams
      if (d.column !== null && column !== d.column) for (const grid of [d.cover, d.open]) for (let j = 0; j < d.h; j++) { // blocks keep their state as they slide along
        grid.copyWithin(j * d.w, j * d.w + 1, (j + 1) * d.w); grid[(j + 1) * d.w - 1] = grid === d.cover ? -1 : 0;
      }
      d.column = column;
      for (let j = 0, i = 0; j < d.h; j++) for (let k = 0; k < d.w; k++, i++) {
        d.open[i] *= closing;
        if (lamp.strength > .02) {
          const near = 1 - Math.hypot(k * d.cw - d.shift + d.cw / 2 - lamp.x, j * d.ch + d.ch / 2 - lamp.y) / 150, open = Math.min(1, near * 1.8) * lamp.strength;
          if (near > 0 && open > d.open[i]) d.open[i] += (open - d.open[i]) * ease;
        }
        const density = noise((k + column) * 1.7 + d.offset, j * 3.1 + d.offset) - d.open[i] * .34 - Math.max(0, j / d.h - .45) * .42;
        const tone = density > d.cut + .13 ? 1 : density > d.cut + .06 ? .66 : density > d.cut ? .33 : 0; // three flat tones, no blur
        d.cover[i] = d.cover[i] < 0 || still.matches ? tone : d.cover[i] + (tone - d.cover[i]) * ease;
      }
    }
  },
  drawSky(dt) {
    this.moveClouds(dt);
    for (const s of this.stars) {
      const open = Math.max(0, 1 - this.cloudAt(s.x, s.y) * 1.5), near = s.shy ? clamp((1 - Math.hypot(s.x - lamp.x, s.y - lamp.y) / 190) * 2.5) * lamp.strength : 1;
      const twinkle = still.matches ? .9 : .74 + .26 * Math.sin(clock * (s.big ? 1.1 : .7) + s.phase), alpha = s.bright * twinkle * open * near;
      if (alpha < .02) continue;
      ctx.globalAlpha = alpha; ctx.fillStyle = s.color; ctx.fillRect(s.x, s.y, 3, 3);
      if (s.big) { ctx.globalAlpha = alpha * .55; for (const [dx, dy] of [[-3, 0], [3, 0], [0, -3], [0, 3]]) ctx.fillRect(s.x + dx, s.y + dy, 3, 3); }
    }
    ctx.globalAlpha = 1;
    this.drawPlane(dt);
    for (const d of this.decks) for (let j = 0, i = 0; j < d.h; j++) {
      const y = j * d.ch, lit = j / d.h; // lit from below by the city
      ctx.fillStyle = `rgb(${84 + 62 * lit | 0},${82 + 20 * lit | 0},${128 - 8 * lit | 0})`;
      for (let k = 0; k < d.w; k++, i++) {
        if (d.cover[i] < .02) continue;
        const x = k * d.cw - d.shift, thin = .3 + .7 * clamp(distanceToCopy(x, y, d.cw, d.ch) / 120); // thinner behind the copy
        ctx.globalAlpha = d.cover[i] * d.alpha * thin * 1.5; ctx.fillRect(x, y, d.cw, d.ch);
      }
    }
    ctx.globalAlpha = 1;
  },
  drawPlane(dt) { // now and then one crosses high up, wing light blinking
    if (still.matches || phone) return;
    if (plane.x < 0) { plane.wait -= dt; if (plane.wait > 0) return; plane.x = W + 20; plane.y = H * .09; plane.fade = 1; }
    plane.x -= dt * 34;
    if (plane.x < (side === "left" ? this.copyRight : W * .72)) { plane.fade -= dt * .8; if (plane.fade <= 0) { plane.x = -1; plane.wait = 22; return; } }
    const { x, fade } = plane, y = plane.y - (W - x) * .03 + 30;
    ctx.globalAlpha = .75 * fade; ctx.fillStyle = "#8f8aa3"; ctx.fillRect(x, y, 15, 3); ctx.fillRect(x + 12, y - 3, 3, 3); ctx.fillRect(x + 6, y + 3, 6, 3);
    ctx.globalAlpha = fade * (clock % 1.2 < .16 ? 1 : .15); ctx.fillStyle = "#ff7a66"; ctx.fillRect(x + 6, y + 6, 3, 3);
    ctx.globalAlpha = fade * ((clock + .6) % 1.2 < .1 ? 1 : .2); ctx.fillStyle = "#fff"; ctx.fillRect(x - 3, y, 3, 3);
    ctx.globalAlpha = 1;
  },
  moveLamp(dt) {
    if (pointer && !lamp.on) { lamp.x = pointer.x; lamp.y = pointer.y; }
    lamp.on = !!pointer;
    if (pointer) { const ease = easing(.02, dt); lamp.x += (pointer.x - lamp.x) * ease; lamp.y += (pointer.y - lamp.y) * ease; }
    lamp.strength += ((pointer ? 1 : 0) - lamp.strength) * easing(.06, dt);
  },

  draw(dt) {
    const base = H - 13, instant = still.matches, busy = pointer || keyWindow;
    if (!instant) this.moveLamp(dt);
    ctx.fillStyle = INK; ctx.fillRect(0, 0, W, H);
    ctx.drawImage(this.sky, 0, 0, W, H); this.drawSky(dt); ctx.drawImage(this.far, 0, 0, W, H);
    for (const [x, y] of this.beacons) { ctx.globalAlpha = instant ? .6 : .25 + .6 * Math.pow(Math.max(0, Math.sin(clock * 1.6 + x)), 3); ctx.fillStyle = "#d9614c"; ctx.fillRect(x - 1.5, y - 2, 3, 3); }
    ctx.globalAlpha = 1;
    for (const b of this.buildings) { ctx.fillStyle = b.wall; ctx.fillRect(b.x, b.y, b.w, base - b.y + 1); this.drawRoof(b); }
    const ease = instant ? 1 : easing(.004, dt), shine = (clock * 260) % (W * 2.6) - W * .3;
    for (const w of this.windows) {
      const level = w.model.level, visible = level >= floor, looked = w === this.hot || (!busy && w === this.flagged);
      if (w.delay > 0 && !instant) w.delay -= dt; else w.blind += ((visible && level ? 1 : 0) - w.blind) * ease;
      w.light += ((visible ? 1 : 0) - w.light) * ease;
      w.highlight += ((looked ? 1 : 0) - w.highlight) * ease;
      this.drawWindow(w, shine);
    }
    ctx.fillStyle = STREET_LINE; ctx.fillRect(0, base, W, 1);
    this.drawTaxi(dt, base);
    if (busy) return;
    if (instant) { if (!this.flagged) { this.flagNext(); if (this.flagged) this.flagged.highlight = 1; } }
    else if ((this.idle -= dt) < 0) { this.idle = 3.4; this.flagNext(); }
    if (this.flagged && this.flagged.model.level >= floor) this.drawFlag(this.flagged);
  },
  // With nobody pointing, label one model at a time. Two in three are Confidential or Trusted.
  flagNext() {
    const open = this.windows.filter((w) => w.model.level >= floor && w !== this.flagged && distanceToCopy(w.x, w.y, w.w, w.h) > 34);
    const strong = open.filter((w) => w.model.level > 1), pool = ++this.picks % 3 && strong.length ? strong : open;
    const free = pool.filter((w) => this.flagSpot(w, phone ? 210 : 260).cost < 10), from = free.length ? free : pool;
    this.flagged = from[Math.floor(pick() * from.length)] || null;
  },
  flagSpot(w, width) { // beside the window, clear of the copy, the key and the roof signs
    const middle = w.x + w.w / 2;
    let best = null;
    for (const y of [w.y - 36, w.y + w.h + 10]) for (const x0 of [middle - 20, middle - width + 20, middle - width / 2]) {
      const x = clamp(x0, 8, Math.max(8, W - width - 8)), over = (l, t, r, b) => x < r && x + width > l && y < b && y + 26 > t;
      const cost = (distanceToCopy(x, y, width, 26) < 8 || this.controls.some((b) => over(b.x, b.y, b.r, b.b)) || y + 26 > H - 4 ? 100 : 0)
        + this.buildings.filter((b) => over(b.x - 4, b.y - 26, b.x + b.w + 4, b.y)).length * 10 + (y > w.y ? 1 : 0);
      if (!best || cost < best.cost) best = { x, y, cost };
    }
    return best;
  },
  drawFlag(w) {
    const { name, level, rows } = w.model, detail = LEVELS[level] + (level > 1 ? `, ${rows[0].provider}` : "");
    const nameFont = `500 14px ${SANS}`, detailFont = `400 13px ${SANS}`;
    ctx.font = nameFont; const nameWidth = ctx.measureText(name).width;
    ctx.font = detailFont; const detailWidth = ctx.measureText(detail).width;
    const width = nameWidth + detailWidth + 34, { x, y } = this.flagSpot(w, width);
    ctx.globalAlpha = clamp(w.highlight * 1.5);
    ctx.fillStyle = CREAM; ctx.fillRect(x, y, width, 26);
    ctx.fillStyle = level ? LEVEL_COLORS[level] : GLOW; ctx.fillRect(x + nameWidth + 18, y, detailWidth + 16, 26);
    ctx.fillStyle = INK; ctx.textAlign = "left"; ctx.textBaseline = "middle";
    ctx.font = nameFont; ctx.fillText(name, x + 9, y + 14);
    ctx.font = detailFont; ctx.fillText(detail, x + nameWidth + 26, y + 14);
    ctx.globalAlpha = 1;
  },
  drawRoof(b) {
    const lines = signLines(b.lab);
    let px = signSize, width;
    do { ctx.font = `500 ${px}px ${SANS}`; width = Math.max(...lines.map((line) => ctx.measureText(line).width)); } while (width > b.w + this.gap - 4 && --px >= 9);
    const middle = b.x + b.w / 2, y = b.y;
    if (!phone) { ctx.fillStyle = "#6b6259"; ctx.fillRect(middle - width / 2 + 4, y - 7, 1.5, 7); ctx.fillRect(middle + width / 2 - 5, y - 7, 1.5, 7); ctx.fillRect(middle - width / 2, y - 8, width, 1.5); }
    ctx.fillStyle = CREAM; ctx.textAlign = "center"; ctx.textBaseline = "bottom";
    lines.forEach((line, i) => ctx.fillText(line, middle, y - (phone ? 3 : 10) - (lines.length - 1 - i) * 14));
    if (phone || b.w - width <= 64) return;
    const x = b.x + (b.tankRight ? b.w - 30 : 8); // water tank
    ctx.fillStyle = b.wall; ctx.fillRect(x + 2, y - 10, 2, 10); ctx.fillRect(x + 17, y - 10, 2, 10); ctx.fillRect(x, y - 28, 21, 18);
    ctx.beginPath(); ctx.moveTo(x - 1, y - 28); ctx.lineTo(x + 10.5, y - 36); ctx.lineTo(x + 22, y - 28); ctx.fill();
  },
  drawWindow(w, shine) {
    const { x, y, h, w: width, blind } = w, level = w.model.level, slat = h / 5;
    if (w.highlight > .02) { ctx.globalAlpha = w.highlight; ctx.fillStyle = CREAM; ctx.fillRect(x - 2, y - 2, width + 4, h + 4); ctx.globalAlpha = 1; }
    ctx.fillStyle = "#15110f"; ctx.fillRect(x, y, width, h);
    if (w.light < .02) return;
    ctx.save(); ctx.beginPath(); ctx.rect(x, y, width, h); ctx.clip();
    ctx.globalAlpha = w.light; ctx.fillStyle = GLOW; ctx.fillRect(x, y, width, h);
    if (blind < .98 || level < 2) this.drawRoom(w);
    ctx.fillStyle = LEVEL_COLORS[level];
    if (level === 1) { // ZDR: half drawn
      const drop = h * .58 * blind; ctx.fillRect(x, y, width, drop); ctx.fillStyle = "#7469cf";
      for (let i = 1; i < 3; i++) if (i * slat < drop - 2) ctx.fillRect(x, y + i * slat - .5, width, 1);
      ctx.fillRect(x, y + drop - 1.5, width, 1.5);
    } else if (level === 2) { // Confidential: closed
      ctx.fillRect(x, y, width, h * blind); ctx.fillStyle = "#7fb0bd";
      for (let i = 1; i < 5; i++) if (i / 5 < blind) ctx.fillRect(x, y + i * slat - .5, width, 1);
    } else if (level === 3) { // Trusted: shuttered
      const panel = width / 2 * blind; ctx.fillRect(x, y, panel, h); ctx.fillRect(x + width - panel, y, panel, h); ctx.fillStyle = "#86a02b"; ctx.fillRect(x + panel - .75, y, 1.5, h);
      if (blind > .9) { ctx.fillRect(x + width / 2 - 5, y + h * .48, 3, 3); ctx.fillRect(x + width / 2 + 2, y + h * .48, 3, 3); }
    }
    if (lamp.strength > .01) {
      const d = Math.hypot(x + width / 2 - lamp.x, y + h / 2 - lamp.y) / (phone ? 90 : 170);
      if (d < 1) { ctx.globalAlpha = (1 - d) * (1 - d) * (1 + 2 * d) * .5 * lamp.strength * w.light; ctx.fillStyle = "#FFE9BF"; ctx.fillRect(x, y, width, h); }
    }
    const gleam = 1 - Math.abs(x + (y - H / 2) * .25 - shine) / 90;
    if (gleam > 0 && !still.matches) { ctx.globalAlpha = gleam * .4 * w.light; ctx.fillStyle = CREAM; ctx.fillRect(x, y, width, h); }
    ctx.restore();
  },
  drawRoom(w) { // what you can see when the blinds are up
    const u = w.w / 10, part = (x, y, width, height) => ctx.fillRect(w.x + x * u, w.y + w.h - (y + height) * u, width * u, height * u);
    ctx.fillStyle = FURNITURE;
    if (w.room === 0) { part(2, 0, 1, 5); part(.8, 5, 3.4, 2.2); } // lamp
    if (w.room === 1) { part(6, 0, 2.6, 2); part(7, 2, .6, 2); part(5.6, 3.2, 1.5, 2.4); part(7.6, 3.6, 1.5, 2.6); } // plant
    if (w.room === 2) { part(3.4, 0, 3.6, 3.6); part(4.1, 4, 2.2, 2.2); } // neighbor
    if (w.room === 3) { part(3, 0, 3.6, 2); part(5.4, 1.4, 2, 1.8); part(5.4, 3.2, .6, .7); part(6.8, 3.2, .6, .7); part(2.2, .4, .7, 2.6); } // cat
    if (w.room === 4) { part(0, 2.4, 10, .6); part(1.4, 3, .9, 2.4); part(2.5, 3, .9, 1.9); part(3.6, 3, .9, 2.6); part(6.6, 3, 2, 1.4); } // shelf
  },
  drawTaxi(dt, base) {
    if (still.matches || taxi.done) return;
    if (taxi.wait > 0) { taxi.wait -= dt; return; }
    taxi.x += dt * 95;
    if (taxi.x > W + 20) { taxi.done = true; return; }
    const x = taxi.x, y = base - 1;
    ctx.fillStyle = YELLOW; ctx.fillRect(x, y, 34, 8); ctx.fillRect(x + 8, y - 6, 17, 7);
    ctx.fillStyle = INK; ctx.fillRect(x + 10, y - 4, 6, 4); ctx.fillRect(x + 18, y - 4, 5, 4); ctx.fillRect(x + 5, y + 6, 6, 5); ctx.fillRect(x + 23, y + 6, 6, 5);
    ctx.fillStyle = CREAM; ctx.fillRect(x + 14, y - 9, 5, 3); ctx.fillRect(x + 33, y + 2, 2, 3);
  },

  look(w) { // show one window's card, or none
    this.hot = w || null;
    if (!w) return hideCard();
    this.flagged = w; this.idle = 2; fillCard(w.model); placeCard(w);
  },
  pointAt(x, y) {
    const slack = this.size * .16;
    this.look(this.windows.find((w) => w.model.level >= floor && x > w.x - slack && x < w.x + w.w + slack && y > w.y - slack && y < w.y + w.h + slack));
  },
  refilter() { this.look(null); keyWindow = null; this.idle = 1.4; this.flagged = null; for (const w of this.windows) w.delay = Math.abs(w.x - W / 2) / W * .8; },
};

// ---- Loop: runs only while the hero is on screen, and never for reduced motion
const paint = (dt) => { ctx.setTransform(D, 0, 0, D, 0, 0); city.draw(dt); };
const frame = (now) => {
  frameId = 0;
  // Thirty frames a second is plenty for drifting clouds; the cursor gets more.
  if (now - lastFrame >= (pointer ? 14 : 30)) { const dt = Math.min(.05, (now - lastFrame) / 1000); lastFrame = now; clock += dt; opened = opened || clock > 1; paint(dt); }
  wake();
};
const wake = () => {
  if (still.matches) paint(0);
  else if (!frameId && inView && !document.hidden) frameId = requestAnimationFrame(frame);
};

// ---- Pointer, touch and keyboard
let touchTimer = 0, pressedWith = ""; // some browsers leave pointerType off click events
const local = (event) => { const t = top.getBoundingClientRect(); return { x: event.clientX - t.left, y: event.clientY - t.top }; };
const release = () => { pointer = null; keyWindow = null; city.look(null); city.idle = 1; wake(); };
const onControl = (event) => event.target.closest("a,button");
top.addEventListener("pointermove", (event) => {
  if (event.pointerType === "touch") return;
  pointer = local(event); keyWindow = null;
  if (onControl(event)) city.look(null); else city.pointAt(pointer.x, pointer.y);
  if (still.matches) paint(0);
});
top.addEventListener("pointerleave", (event) => { if (event.pointerType !== "touch") release(); });
top.addEventListener("click", (event) => {
  if (pressedWith !== "touch" || onControl(event)) return;
  pointer = local(event); city.pointAt(pointer.x, pointer.y); wake();
  clearTimeout(touchTimer); touchTimer = setTimeout(release, 5000);
});
document.addEventListener("pointerdown", (event) => { pressedWith = event.pointerType; if (!top.contains(event.target)) hideCard(); });

const speak = ({ model }) => {
  const labCredit = model.checkpoint_publisher || model.lab === OTHER_LABS ? "" : `, by ${model.lab}`;
  const routes = model.rows.map((row) => `${rowText(row)}${row.price ? ` ${row.price}` : ""}`).join(". ");
  spoken.textContent = `${model.name}${labCredit}. ${checkpointCredit(model)}${routes}.`;
};
const step = (to) => {
  const list = city.windows.filter((w) => w.model.level >= floor);
  if (!list.length) return;
  const at = list.indexOf(keyWindow);
  pointer = null;
  keyWindow = list[to === "first" ? 0 : to === "last" ? list.length - 1 : at < 0 ? 0 : (at + to + list.length) % list.length];
  city.look(keyWindow); speak(keyWindow); wake();
};
const STEP_KEYS = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1, Home: "first", End: "last" };
canvas.addEventListener("keydown", (event) => {
  if (event.altKey || event.ctrlKey || event.metaKey || !(event.key in STEP_KEYS)) return;
  event.preventDefault(); step(STEP_KEYS[event.key]);
});
canvas.addEventListener("blur", () => { if (keyWindow) release(); });
document.addEventListener("keydown", (event) => { if (event.key === "Escape" && shown) release(); });

// ---- Layout
const layout = () => {
  side = wide.matches ? "left" : "center";
  measure();
  // Hold room for the longest explanation, so nothing moves when the key changes.
  key.style.minHeight = "";
  let tallest = 0;
  for (const words of WORDS) { key.textContent = words; tallest = Math.max(tallest, key.offsetHeight); }
  key.style.minHeight = `${tallest}px`; key.textContent = WORDS[told ?? floor];
  hideCard(); city.layout(); paint(0); wake();
};
new IntersectionObserver(([entry]) => { inView = entry.isIntersecting; if (inView) wake(); }).observe(top);
document.addEventListener("visibilitychange", wake);
still.addEventListener("change", layout);
const relayout = () => {
  const t = top.getBoundingClientRect();
  if (Math.abs(t.width - W) > 1 || Math.abs(t.height - H) > 1 || D !== Math.min(2, devicePixelRatio || 1)) layout();
};
new ResizeObserver(relayout).observe(top);
addEventListener("resize", relayout, { passive: true }); // a move to a sharper screen changes no sizes
layout();
document.fonts.ready.then(layout);
window.__skyline = { city, paint, get running() { return !!frameId; } }; // for the browser tests
})();
