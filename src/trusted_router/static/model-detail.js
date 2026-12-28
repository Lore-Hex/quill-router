"use strict";

// Public model page: the provider table. Each provider is a main row plus a
// detail row. Without script every detail row shows and the toggles stay
// hidden; the script adds .md-js, folds the details and lets the toggle (or a
// click anywhere on the main row) open one.
//
// The server groups providers by strongest privacy first, then price.
// Without script the table keeps that order and the control stays hidden.
// Speed uses the picker's start/finish blend, or one specific measurement.
// Each detail row moves with its main row. The quickstart box and chip row
// are driven by quickstart.js.
(() => {
  // The signup bar shows once the hero's button has scrolled away, and hides
  // whenever another "Start building" button or the footer is on screen.
  // Signed-in visitors never see it.
  const bar = document.querySelector("[data-md-bar]");
  const hero = document.querySelector(".md-hero .md-cta");
  const others = document.querySelectorAll(".md-code .md-cta, .md-closing, .site-footer");
  if (!bar || !hero || !("IntersectionObserver" in window)) return;
  if (document.documentElement.classList.contains("signed-in")) return;
  // Everything counts as on screen until its observer reports, so the bar never
  // flashes on a page that loads part-way down.
  const blocking = new Set([hero, ...others]);
  const render = () => {
    const show = blocking.size === 0;
    bar.hidden = !show;
    document.documentElement.classList.toggle("md-bar-open", show);
  };
  const update = (entries) => {
    for (const entry of entries) {
      if (entry.isIntersecting) blocking.add(entry.target);
      else blocking.delete(entry.target);
    }
    // Hiding the button under a keyboard user would drop their focus. The bar
    // hides when they leave it instead.
    if (blocking.size > 0 && bar.querySelector(":focus-visible")) return;
    render();
  };
  bar.addEventListener("focusout", () => render());
  // The area reaches far below the screen, so the hero's button stops counting
  // only once it is above the screen, including after a jump to an anchor.
  new IntersectionObserver(update, { rootMargin: "0px 0px 100000px 0px" }).observe(hero);
  const observer = new IntersectionObserver(update);
  others.forEach((element) => observer.observe(element));
})();

(() => {
  const table = document.querySelector("[data-md-providers]");
  if (!table) return;
  const body = table.tBodies[0];
  const rows = Array.from(body.querySelectorAll(":scope > tr.md-provider"));

  const detailOf = (row) => {
    const next = row.nextElementSibling;
    return next && next.classList.contains("md-provider-detail") ? next : null;
  };
  const setOpen = (row, open) => {
    const button = row.querySelector(".md-toggle");
    row.classList.toggle("is-open", open);
    if (button) button.setAttribute("aria-expanded", open ? "true" : "false");
  };

  rows.forEach((row) => {
    setOpen(row, false);
    row.addEventListener("click", (event) => {
      if (event.target.closest("a")) return;
      const selection = window.getSelection && window.getSelection();
      if (selection && !selection.isCollapsed && row.contains(selection.anchorNode)) return;
      setOpen(row, !row.classList.contains("is-open"));
    });
  });
  table.classList.add("md-js");

  // A link to #provider-<slug> opens that row.
  const target = location.hash && document.getElementById(decodeURIComponent(location.hash.slice(1)));
  if (target && rows.includes(target)) setOpen(target, true);

  const control = document.querySelector("[data-md-sort]");
  const speed = document.getElementById("md-speed");
  if (!control || !speed) return;
  const metric = speed.querySelector("[data-md-metric]");
  const filter = speed.querySelector("[data-md-filter]");
  const indexed = rows.map((row, index) => ({
    row, detail: detailOf(row), index,
    privacy: Number(row.dataset.sortPrivacy),
    price: Number(row.dataset.sortPrice),
    input: Number(row.dataset.sortInput),
    output: Number(row.dataset.sortOutput),
    ttft: Number(row.dataset.sortTtft) || null,
    ttlt: Number(row.dataset.sortTtlt) || null,
    throughput: Number(row.dataset.sortThroughput) || null,
  }));

  // Match choose-app's speedScores, anchored to this model's timed providers.
  // Compute before filtering so a limit cannot reorder the remaining results.
  const timed = indexed.filter((r) => r.ttlt);
  const scale = (key) => {
    const times = timed.map((r) => r[key]).filter(Boolean).sort((a, b) => a - b);
    const reference = times[Math.floor(times.length / 10)];
    return (ms) => Math.min(1, reference / ms);
  };
  const first = scale("ttft");
  const finish = scale("ttlt");
  for (const r of timed) {
    r.combined = r.ttft ? 0.4 * first(r.ttft) + 0.6 * finish(r.ttlt) : finish(r.ttlt);
  }
  for (const option of Array.from(metric.options)) {
    const available = option.value === "combined" ? timed.some((r) => r.ttft)
      : indexed.some((r) => r[option.value]);
    if (!available) option.remove();
  }
  control.querySelector('[data-md-sort-key="speed"]').hidden = !metric.options.length;
  const buttons = Array.from(control.querySelectorAll("[data-md-sort-key]:not([hidden])"));

  const updateFilters = () => {
    const limits = {
      ttft: [[500, "First ≤ 500 ms"], [2000, "First ≤ 2 s"], [5000, "First ≤ 5 s"]],
      ttlt: [[10000, "Finish ≤ 10 s"], [30000, "Finish ≤ 30 s"], [60000, "Finish ≤ 60 s"]],
      throughput: [20, 50, 100].map((rate) => [rate, `≥ ${rate} tokens/s`]),
    };
    const options = limits[metric.value] || limits.ttlt;
    filter.replaceChildren(new Option("All providers", ""), new Option("Measured only", "measured"),
      ...options.map(([value, label]) => new Option(label, value)));
    speed.querySelector("[data-md-weights]").hidden = metric.value !== "combined";
  };
  const matches = (r, key) => {
    if (!filter.value) return true;
    const value = r[key === "combined" ? "ttlt" : key];
    if (!value) return false;
    if (filter.value === "measured") return true;
    return key === "throughput" ? value >= Number(filter.value) : value <= Number(filter.value);
  };
  const timing = (r, key) => {
    if (!r[key]) return "Insufficient data";
    if (key === "throughput") return `${r.throughput.toFixed(1)} tokens/s`;
    const start = r.ttft ? `${r.ttft} ms TTFT` : "";
    if (key === "ttft") return start;
    const full = `~${(r.ttlt / 1000).toFixed(1)} s / 1K`;
    return key === "combined" && start ? `${start} · ${full}` : full;
  };

  const sortBy = (mode) => {
    const useSpeed = mode === "speed";
    speed.hidden = !useSpeed;
    const key = useSpeed ? metric.value : mode;
    const ordered = indexed.filter((r) => !useSpeed || matches(r, key));
    const descending = ["combined", "throughput", "privacy"].includes(key);
    ordered.sort((a, b) => {
      const left = a[key] ?? null;
      const right = b[key] ?? null;
      if (left !== right) {
        if (left === null) return 1;
        if (right === null) return -1;
        return descending ? right - left : left - right;
      }
      if (key === "combined" && left !== null && a.ttlt !== b.ttlt) return a.ttlt - b.ttlt;
      return a.price - b.price || a.index - b.index;
    });
    speed.querySelector("[data-md-empty]").textContent = ordered.length ? "" : "No providers match this filter.";
    body.replaceChildren(...ordered.flatMap((r) => {
      r.row.querySelector(".md-timing").textContent = useSpeed ? timing(r, key) : "";
      return r.detail ? [r.row, r.detail] : [r.row];
    }));
  };
  updateFilters();
  metric.addEventListener("change", () => {
    updateFilters();
    sortBy("speed");
  });
  filter.addEventListener("change", () => sortBy("speed"));

  const select = (button, focus) => {
    buttons.forEach((other) => {
      const on = other === button;
      other.setAttribute("aria-checked", on ? "true" : "false");
      other.tabIndex = on ? 0 : -1;
    });
    if (focus) button.focus();
    sortBy(button.dataset.mdSortKey);
  };

  buttons.forEach((button, index) => {
    button.addEventListener("click", () => select(button, false));
    button.addEventListener("keydown", (event) => {
      const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
      if (!step) return;
      event.preventDefault();
      select(buttons[(index + step + buttons.length) % buttons.length], true);
    });
  });
  control.hidden = false;
})();
