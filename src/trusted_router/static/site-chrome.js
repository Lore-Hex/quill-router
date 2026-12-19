// Shared site chrome: header menu, model search dialog and footer disclosures
// for every page, the homepage included. Sign-in and the signed-in "Console"
// swap stay in dashboard.js.
(() => {
  "use strict";
  // Search equivalence only. Never use this to select or rewrite an API model ID.
  const compact = value => String(value).normalize("NFKC").toLowerCase().replace(/[^\p{L}\p{N}]/gu, "");
  // Words are runs of letters or of digits, so "kimi-k2.6" is kimi, k, 2, 6.
  const words = value => String(value).normalize("NFKC").toLowerCase().match(/\p{L}+|\p{N}+/gu) || [];
  window.TRModelSearch = {
    matchesModel(model, query) {
      return this.matches([model.name, model.id, model.search_aliases].join(" "), query);
    },
    // Each search term must start at the beginning of a word: "df" no longer finds "Cloudflare".
    // A term may run across words, so "glm53" still finds "GLM 5.3" and "zai" finds "z.ai".
    matches(text, query) {
      const parts = words(text);
      const joined = parts.join("");
      const starts = new Set();
      let at = 0;
      for (const part of parts) { starts.add(at); at += part.length; }
      return String(query).trim().split(/\s+/).map(compact).filter(Boolean).every((term) => {
        for (let i = joined.indexOf(term); i !== -1; i = joined.indexOf(term, i + 1)) if (starts.has(i)) return true;
        return false;
      });
    },
  };
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

  // Footer link groups collapse on phones and stay open on wider screens.
  const compactContent = matchMedia("(max-width:600px)");
  const mobileDisclosures = $$("[data-mobile-disclosure]");
  const mobileOpen = new Map();
  function syncDisclosures() {
    mobileDisclosures.forEach((detail) => {
      const summary = $("summary", detail);
      const focused = document.activeElement;
      detail.open = compactContent.matches ? (mobileOpen.get(detail.id) ?? false) : true;
      summary.tabIndex = compactContent.matches ? 0 : -1;
      if (compactContent.matches && !detail.open && detail.contains(focused)) summary.focus({ preventScroll: true });
      // On wide screens the summary is not a control, so keyboard focus moves into the content.
      if (!compactContent.matches && focused === summary && !detail.classList.contains("footer-disclosure")) {
        const content = $(".disclosure-body", detail);
        if (content) { content.tabIndex = -1; content.focus({ preventScroll: true }); }
      }
    });
    document.documentElement.classList.add("disclosures-ready");
  }
  mobileDisclosures.forEach((detail) => detail.addEventListener("toggle", () => {
    if (compactContent.matches) mobileOpen.set(detail.id, detail.open);
  }));
  compactContent.addEventListener("change", syncDisclosures);
  syncDisclosures();

  // Header menu drawer.
  const menu = $(".trnav .menu");
  const nav = $("#homepage-nav");
  function closeMenu() {
    if (!menu || !nav) return;
    nav.classList.remove("open");
    menu.setAttribute("aria-expanded", "false");
  }
  if (menu && nav) {
    menu.addEventListener("click", () => {
      const open = menu.getAttribute("aria-expanded") !== "true";
      nav.classList.toggle("open", open);
      menu.setAttribute("aria-expanded", String(open));
    });
    nav.addEventListener("click", (event) => { if (event.target.closest("a, button")) closeMenu(); });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && menu.getAttribute("aria-expanded") === "true") { closeMenu(); menu.focus(); }
    });
  }

  const catalogSearch = $("[data-model-search]");
  // Narrow phones have room for one word in the header box: "Models", as on every other page's search button.
  // The accessible label stays "Search models".
  if (catalogSearch) {
    const fullHint = catalogSearch.placeholder;
    const narrow = window.matchMedia("(max-width: 360px)");
    const setHint = () => { catalogSearch.placeholder = narrow.matches ? "Models" : fullHint; };
    setHint();
    narrow.addEventListener("change", setHint);
  }
  // The shortcut hint reads ⌘K in the markup; elsewhere than Apple platforms the key is Ctrl.
  // Chrome reports "macOS", Safari and Firefox "MacIntel": match either case.
  if (!/mac|iphone|ipad/i.test(navigator.userAgentData?.platform || navigator.platform || "")) {
    $$("kbd").forEach((kbd) => { if (kbd.textContent.trim() === "⌘K") kbd.textContent = "Ctrl K"; });
  }
  document.addEventListener("keydown", (event) => {
    if (!(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== "k") return;
    // Leave the shortcut to text fields: Ctrl+K deletes to the end of the line on macOS.
    const active = document.activeElement;
    if (active && (active.matches("input, textarea, select") || active.isContentEditable)) return;
    event.preventDefault();
    if (catalogSearch) {
      closeMenu();
      catalogSearch.focus({ preventScroll: true });
    } else {
      openSearch(active);
    }
  });

  // Search dialog, fed by the public picker endpoint. On console pages the
  // page data adds console pages, actions, docs and (for managers) API keys,
  // shown in groups after the models. Public pages search models only.
  const search = $("#model-search");
  const query = $("#model-query");
  if (!search || !query) return;
  let chromeData = {};
  try { chromeData = JSON.parse($("#site-chrome-data")?.textContent || "{}") || {}; } catch { chromeData = {}; }
  const icons = chromeData.publisher_icons || {};
  const extra = chromeData.search && Array.isArray(chromeData.search.entries) ? chromeData.search : null;
  let searchTrigger;
  let searchModels = null;
  let searchLoading = false;
  let searchFailed = false;
  let searchKeys = null;
  let keysLoading = false;
  const MAX_MODELS = 50;

  function resultLink(href, title, detail, iconSrc) {
    const a = document.createElement("a");
    a.href = href;
    if (iconSrc) {
      const icon = document.createElement("img");
      icon.className = "model-lab-icon";
      icon.src = iconSrc;
      icon.alt = "";
      icon.width = 30;
      icon.height = 30;
      a.append(icon);
    }
    const label = document.createElement("span");
    label.className = "model-label";
    label.textContent = title;
    if (detail) {
      const small = document.createElement("small");
      small.textContent = detail;
      label.append(small);
    }
    a.append(label);
    return a;
  }
  function modelLink(model) {
    return resultLink(
      "/models/" + model.id.split("/").map(encodeURIComponent).join("/"),
      model.name,
      model.id,
      icons[model.id.split("/")[0]] || "/static/homepage/mark.svg",
    );
  }
  function appendGroup(results, title, links) {
    if (!links.length) return;
    const group = document.createElement("div");
    group.className = "search-group";
    group.setAttribute("role", "group");
    const heading = document.createElement("h3");
    heading.className = "search-group-title";
    heading.textContent = title;
    group.setAttribute("aria-label", title);
    group.append(heading, ...links);
    results.append(group);
  }

  function renderModelsOnly(results, needle) {
    if (searchLoading) { $("#search-count").textContent = "Loading the model catalog…"; return; }
    if (searchFailed) { $("#search-count").textContent = "The catalog could not be loaded. Try again or browse all models."; return; }
    const models = (searchModels || []).filter((m) => window.TRModelSearch.matchesModel(m, needle));
    $("#search-count").textContent = models.length
      ? `${models.length} ${models.length === 1 ? "match" : "matches"}${models.length > MAX_MODELS ? ` · showing the first ${MAX_MODELS}` : ""}`
      : "No matching models. Try another name or browse all models.";
    for (const model of models.slice(0, MAX_MODELS)) results.append(modelLink(model));
  }

  // Console search: models first, then API keys, pages (with actions) and docs.
  // The chips narrow it to one kind; capped groups end in a "Show all" row
  // that switches to that kind, so arrow keys and Enter stay linear.
  let scope = "all";
  const RECENT_KEY = "tr-console-recent-models";
  const ALL_CAP = { models: 5, keys: 3, pages: 3, docs: 3 };
  const SCOPE_NAMES = { models: "models", keys: "API keys", pages: "pages", docs: "guides" };
  function recentModelIds() {
    try { return JSON.parse(localStorage.getItem(RECENT_KEY) || "[]").filter((id) => typeof id === "string"); } catch { return []; }
  }
  function rememberModel(id) {
    try { localStorage.setItem(RECENT_KEY, JSON.stringify([id, ...recentModelIds().filter((x) => x !== id)].slice(0, 6))); } catch { /* storage off */ }
  }
  function compactRow(href, title, tagText, mono = false) {
    const a = resultLink(href, title);
    a.classList.add("search-row-compact");
    if (tagText) {
      const tag = document.createElement("span");
      tag.className = mono ? "search-tag search-tag-mono" : "search-tag";
      tag.textContent = tagText;
      a.append(tag);
    }
    return a;
  }
  const pageLink = (entry) => compactRow(entry.href, entry.title, entry.group === "Actions" ? "Action" : "");
  const docLink = (entry) => compactRow(entry.href, entry.title);
  const keyRow = (key) => compactRow(
    "/console/api-keys#key-" + encodeURIComponent(key.hash),
    key.name || key.label || "Unnamed key",
    [key.label, key.management ? "Management" : "", key.disabled ? "Disabled" : ""].filter(Boolean).join(" · "),
    true,
  );
  function showAllRow(kind, count) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "search-more";
    button.dataset.searchScope = kind;
    button.textContent = `Show all ${count} ${SCOPE_NAMES[kind]}`;
    return button;
  }
  function setScope(next) {
    scope = next;
    $$(".search-scopes [data-search-scope]", search).forEach((chip) => {
      chip.setAttribute("aria-pressed", String(chip.dataset.searchScope === scope));
    });
    renderSearch();
  }

  function renderGrouped(results, needle) {
    const matchEntry = (entry) => !needle || window.TRModelSearch.matches(`${entry.title} ${entry.keywords || ""}`, needle);
    const pages = extra.entries.filter((e) => e.group !== "Docs" && matchEntry(e));
    // Docs and keys join an empty query only under their own chip.
    const docs = needle || scope === "docs" ? extra.entries.filter((e) => e.group === "Docs" && matchEntry(e)) : [];
    let models = [];
    if (searchModels) {
      if (needle) {
        models = searchModels.filter((m) => window.TRModelSearch.matchesModel(m, needle));
      } else {
        // Empty query: models opened from this search before, then the catalog's own order.
        const byId = new Map(searchModels.map((m) => [m.id, m]));
        const recent = recentModelIds().map((id) => byId.get(id)).filter(Boolean);
        models = [...recent, ...searchModels.filter((m) => !recent.includes(m))];
      }
    }
    const keys = (needle || scope === "keys") && searchKeys
      ? searchKeys.filter((k) => window.TRModelSearch.matches(`${k.name || ""} ${k.label || ""}`, needle))
      : [];
    const groups = {
      models: { title: "Models", items: models, row: modelLink, cap: needle ? ALL_CAP.models : 6 },
      keys: { title: "API keys", items: extra.keys_url ? keys : [], row: keyRow, cap: ALL_CAP.keys },
      pages: { title: "Pages", items: pages, row: pageLink, cap: needle ? ALL_CAP.pages : Infinity, grid: !needle },
      docs: { title: "Docs", items: docs, row: docLink, cap: ALL_CAP.docs },
    };
    // A page or action whose title starts with the query goes first, so "credits" + Enter opens Credits.
    const squash = (text) => text.toLowerCase().replace(/[^\p{L}\p{N}]/gu, "");
    const best = scope === "all" && needle ? pages.find((e) => squash(e.title).startsWith(squash(needle))) : null;
    if (best) appendGroup(results, "Best match", [pageLink(best)]);
    let total = best ? 1 : 0;
    for (const [kind, group] of Object.entries(groups)) {
      if (scope !== "all" && scope !== kind) continue;
      const items = group.items.filter((item) => item !== best);
      total += items.length;
      const cap = scope === "all" ? group.cap : (kind === "models" ? MAX_MODELS : Infinity);
      const rows = items.slice(0, cap).map(group.row);
      if (scope === "all" && items.length > cap) rows.push(showAllRow(kind, items.length));
      appendGroup(results, group.title, rows);
      if (group.grid && rows.length) results.lastElementChild.classList.add("search-group-grid");
    }
    const notes = [];
    if ((scope === "all" || scope === "models") && !searchModels) {
      if (searchLoading) notes.push("Loading the model catalog…");
      else if (searchFailed) notes.push("The model catalog could not be loaded.");
    }
    if ((needle || scope === "keys") && (scope === "all" || scope === "keys") && extra.keys_url && keysLoading) notes.push("Loading your API keys…");
    $("#search-retry").hidden = !(searchFailed && (scope === "all" || scope === "models"));
    const stillLoading = searchLoading || keysLoading;
    const summary = total ? `${total} ${total === 1 ? "result" : "results"}` : stillLoading ? "" : "No matches. Try another word.";
    $("#search-count").textContent = [summary, ...notes].filter(Boolean).join(" ");
    // Loading and errors stay visible even though the count line is for screen readers.
    if (notes.length) {
      const note = document.createElement("p");
      note.className = "search-empty";
      note.textContent = notes.join(" ");
      results.append(note);
    } else if (!total && !stillLoading) {
      const note = document.createElement("p");
      note.className = "search-empty";
      note.textContent = "No matches. Try another word.";
      results.append(note);
    }
  }

  function renderSearch() {
    const results = $("#search-results");
    results.replaceChildren();
    const needle = query.value.trim().toLowerCase();
    if (extra) renderGrouped(results, needle);
    else { $("#search-retry").hidden = !searchFailed; renderModelsOnly(results, needle); }
  }
  async function loadSearch() {
    if (searchLoading || searchModels) return;
    searchLoading = true;
    searchFailed = false;
    renderSearch();
    try {
      const response = await fetch("/v1/models/picker", { headers: { Accept: "application/json" }, signal: AbortSignal.timeout(10000) });
      if (!response.ok) throw new Error("Catalog unavailable");
      const payload = await response.json();
      if (!Array.isArray(payload.data)) throw new Error("Invalid catalog");
      searchModels = payload.data.filter((m) => typeof m.id === "string" && typeof m.name === "string" && !m.trustedrouter?.internal_only);
    } catch {
      searchFailed = true;
    } finally {
      searchLoading = false;
      renderSearch();
    }
  }
  // Keys come from the session-authenticated keys API, once per page view.
  // A failure leaves search without key results rather than showing an error.
  async function loadKeys() {
    if (!extra?.keys_url || keysLoading || searchKeys) return;
    keysLoading = true;
    try {
      const response = await fetch(extra.keys_url, { headers: { Accept: "application/json" }, credentials: "same-origin", signal: AbortSignal.timeout(10000) });
      if (!response.ok) throw new Error("Keys unavailable");
      const payload = await response.json();
      searchKeys = Array.isArray(payload.data) ? payload.data.filter((k) => typeof k.hash === "string") : [];
    } catch {
      searchKeys = [];
    } finally {
      keysLoading = false;
      renderSearch();
    }
  }
  function openSearch(trigger, preset = "") {
    if (search.open) return;
    searchTrigger = trigger;
    if (extra && scope !== "all") setScope("all");
    closeMenu();
    search.showModal();
    query.value = preset;
    renderSearch();
    query.focus();
    void loadSearch();
    void loadKeys();
  }
  $("#search-retry").addEventListener("click", () => void loadSearch());
  $$("[data-open-search]").forEach((button) => button.addEventListener("click", () => openSearch(button)));
  // Buttons that name a model (the homepage logo strip) open the search prefilled with it.
  $$("[data-search-model]").forEach((button) => button.addEventListener("click", () => openSearch(button, button.dataset.searchModel)));
  $("[data-close-search]").addEventListener("click", () => search.close());
  let picked = false;
  search.addEventListener("close", () => {
    if (picked) { picked = false; return; }
    const target = searchTrigger?.getClientRects().length ? searchTrigger : menu;
    target?.focus();
  });
  search.addEventListener("keydown", (event) => {
    if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); search.close(); return; }
    // Arrow keys move between the query and the results; Enter in the query opens the first result.
    const links = $$("#search-results a, #search-results .search-more");
    if (event.key === "Enter" && !event.isComposing && event.target === query && links.length) {
      event.preventDefault();
      links[0].click();
      return;
    }
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    if (!links.length) return;
    const index = links.indexOf(document.activeElement);
    event.preventDefault();
    if (event.key === "ArrowDown") (links[index + 1] || links[index === -1 ? 0 : index]).focus();
    else if (index <= 0) query.focus();
    else links[index - 1].focus();
  });
  search.addEventListener("click", (event) => {
    if (event.target !== search) return;
    const box = search.getBoundingClientRect();
    if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) search.close();
  });
  // Chips and "Show all" rows switch the scope; focus returns to the query so typing continues.
  search.addEventListener("click", (event) => {
    const chip = event.target.closest("[data-search-scope]");
    if (!chip || !extra) return;
    setScope(chip.dataset.searchScope);
    query.focus();
  });
  // Close on a pick, so a same-page link (an API key row on the API Keys page) is not left under the dialog.
  $("#search-results").addEventListener("click", (event) => {
    const link = event.target.closest("a");
    if (!link) return;
    if (extra && link.pathname.startsWith("/models/")) rememberModel(decodeURIComponent(link.pathname.slice("/models/".length)));
    picked = true;
    search.close();
  });
  query.addEventListener("input", renderSearch);
})();
