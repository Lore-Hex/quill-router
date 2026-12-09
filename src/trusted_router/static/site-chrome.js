// Shared site chrome: header menu, model search dialog and footer disclosures
// for every page, the homepage included. Sign-in and the signed-in "Console"
// swap stay in dashboard.js.
(() => {
  "use strict";
  // Search equivalence only. Never use this to select or rewrite an API model ID.
  const compact = value => String(value).normalize("NFKC").toLowerCase().replace(/[^\p{L}\p{N}]/gu, "");
  window.TRModelSearch = {
    matchesModel(model, query) {
      return this.matches([model.name, model.id, model.search_aliases].join(" "), query);
    },
    matches(text, query) {
      const haystack = compact(text);
      return String(query).trim().split(/\s+/).map(compact).filter(Boolean)
        .every(term => haystack.includes(term));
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
    nav.addEventListener("click", (event) => { if (event.target.closest("a")) closeMenu(); });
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
  if (!/Mac|iPhone|iPad/.test(navigator.userAgentData?.platform || navigator.platform || "")) {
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
  // shown in groups ahead of the models. Public pages search models only.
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
  const MAX_MODELS = extra ? 8 : 50;
  const MAX_PER_GROUP = 8;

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
  function keyLink(key) {
    const detail = [key.label, key.management ? "Management" : "", key.disabled ? "Disabled" : ""].filter(Boolean).join(" · ");
    return resultLink("/console/api-keys#key-" + encodeURIComponent(key.hash), key.name || key.label || "Unnamed key", detail);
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

  function renderGrouped(results, needle) {
    const matchEntry = (entry) => window.TRModelSearch.matches(`${entry.title} ${entry.keywords || ""}`, needle);
    const entries = needle ? extra.entries.filter(matchEntry) : extra.entries.filter((e) => e.group !== "Docs");
    const byGroup = (name) => entries.filter((e) => e.group === name);
    let total = 0;
    const add = (title, links, matched = links.length) => { total += matched; appendGroup(results, title, links); };
    let truncated = false;
    // The empty-query page list is short and complete; matches cap at MAX_PER_GROUP per group.
    const capped = (list, cap = MAX_PER_GROUP) => { if (list.length > cap) truncated = true; return list.slice(0, cap); };
    const entryLinks = (list) => (needle ? capped(list) : list).map((e) => resultLink(e.href, e.title));
    add("Console", entryLinks(byGroup("Console")), byGroup("Console").length);
    add("Actions", entryLinks(byGroup("Actions")), byGroup("Actions").length);
    const notes = [];
    if (needle) {
      if (extra.keys_url) {
        if (searchKeys) {
          const keys = searchKeys.filter((k) => window.TRModelSearch.matches(`${k.name || ""} ${k.label || ""}`, needle));
          add("API keys", capped(keys).map(keyLink), keys.length);
        } else if (keysLoading) {
          notes.push("Loading your API keys…");
        }
      }
      if (searchModels) {
        const models = searchModels.filter((m) => window.TRModelSearch.matchesModel(m, needle));
        add("Models", capped(models, MAX_MODELS).map(modelLink), models.length);
      } else if (searchLoading) {
        notes.push("Loading the model catalog…");
      } else if (searchFailed) {
        notes.push("The model catalog could not be loaded.");
      }
      add("Docs", entryLinks(byGroup("Docs")), byGroup("Docs").length);
    }
    // Retry only where the failure is explained: the catalog is searched once there is a query.
    $("#search-retry").hidden = !(searchFailed && needle);
    const stillLoading = searchLoading || keysLoading;
    const summary = !needle
      ? `Jump to a page, or type to search ${extra.keys_url ? "API keys, " : ""}models and docs.`
      : total ? `${total} ${total === 1 ? "match" : "matches"}${truncated ? " · showing the top of each group" : ""}`
        : stillLoading ? "" : "No matches. Try another word.";
    $("#search-count").textContent = [summary, ...notes].filter(Boolean).join(" ");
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
    const links = $$("#search-results a");
    if (event.key === "Enter" && event.target === query && links.length) {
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
  // Close on a pick, so a same-page link (an API key row on the API Keys page) is not left under the dialog.
  $("#search-results").addEventListener("click", (event) => { if (event.target.closest("a")) { picked = true; search.close(); } });
  query.addEventListener("input", renderSearch);
})();
