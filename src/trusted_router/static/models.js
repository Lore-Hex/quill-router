(() => {
  const explorer = document.querySelector("[data-model-explorer]");
  if (!explorer) return;

  // Same attributed endpoint as homepage telemetry; never send the search URL.
  function track(event, catalog) {
    if (navigator.globalPrivacyControl || navigator.doNotTrack === "1") return;
    Promise.resolve().then(() => fetch("/analytics/events", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ event, ...(catalog ? { catalog } : {}) }),
      credentials: "same-origin", keepalive: true, referrerPolicy: "no-referrer",
    })).catch(() => {});
  }

  const results = explorer.querySelector("[data-model-results]");
  // Two search boxes: the sticky header's, and on desktop one beside the filters. Both hold the same text;
  // `search` is the one read.
  const searchBoxes = [...document.querySelectorAll("[data-model-search]")];
  const search = searchBoxes[0];
  const setSearch = (value) => searchBoxes.forEach((box) => { box.value = value; });
  const visibleSearch = () => searchBoxes.find((box) => box.getClientRects().length) || search;
  const sort = explorer.querySelector("[data-model-sort]");
  const count = explorer.querySelector("[data-model-result-count]");
  const empty = explorer.querySelector("[data-model-empty]");
  const showMore = explorer.querySelector("[data-model-show-more]");
  const clearButtons = [...explorer.querySelectorAll("[data-model-clear]")];
  const requestLinks = [...document.querySelectorAll("[data-model-request]")];
  const cards = [...explorer.querySelectorAll("[data-model-card]")];
  // TrustedRouter routes pinned above the list (models.html): outside the counts, the sort and "Show more".
  const pinnedRows = [...explorer.querySelectorAll("[data-pinned-route]")];
  const pinnedHeads = [...explorer.querySelectorAll("[data-pinned-head]")];
  const kindTabs = [...explorer.querySelectorAll("[data-model-kind-tab]")];
  const kindRow = explorer.querySelector("[data-model-kind-row]");
  const kindCounts = [...explorer.querySelectorAll("[data-kind-count]")];
  const sortHeads = [...explorer.querySelectorAll("[data-sort-key]")];
  const privacyOptions = [...explorer.querySelectorAll("[data-privacy-option]")];
  const privacySummary = explorer.querySelector("[data-privacy-summary]");
  const originOptions = [...explorer.querySelectorAll("[data-origin-option]")];
  const originSummary = explorer.querySelector("[data-origin-summary]");
  const sortSummary = explorer.querySelector("[data-sort-summary]");
  const sortOptions = [...explorer.querySelectorAll("[data-sort-option]")];
  const openWeights = explorer.querySelector("[data-open-weights-filter]");
  const dropdowns = [...explorer.querySelectorAll("[data-models-dd]")];
  const sheet = explorer.querySelector("[data-filter-sheet]");
  const sheetOpen = explorer.querySelector("[data-filter-sheet-open]");
  const sheetDim = explorer.querySelector("[data-filter-sheet-dim]");
  const sheetTotal = explorer.querySelector("[data-filter-sheet-total]");
  const filterCount = explorer.querySelector("[data-filter-count]");
  // Phones and tablets (the card layout) use the Filters panel; wider screens use the filter row.
  const panelLayout = window.matchMedia("(max-width: 900px)");
  const panelIsOpen = () => Boolean(sheet && sheet.hasAttribute("data-open"));
  const pageSize = Number.parseInt(explorer.dataset.pageSize || "24", 10);
  const params = new URLSearchParams(window.location.search);
  const kinds = new Set(kindTabs.map((tab) => tab.dataset.modelKindTab));
  const kindNouns = { all: "", text: "text ", decision: "decision ", image: "image ", video: "video ", speech: "speech ", transcription: "transcription ", embeddings: "embedding ", other: "other " };
  const ascending = new Set(["price", "output", "name", "featured"]);
  const privacyRank = { open: 0, zdr: 1, confidential: 2, trusted: 3 };
  // The page renders these server-side; they keep working as filters but have no control.
  const serverFilter = ["us", "eu"].includes(explorer.dataset.initialFilter) ? explorer.dataset.initialFilter : "";
  let visibleLimit = pageSize;
  let kind = kinds.has(params.get("makes")) ? params.get("makes") : "all";

  const normalize = (value) => value.trim().toLocaleLowerCase().replace(/\s+/g, " ");

  // Typed searches are counted after 500 ms idle, blur or page exit. The query stays in page memory.
  let searchTimer;
  let pendingSearch;
  let lastSearch = "";
  function flushSearch() {
    clearTimeout(searchTimer);
    if (!pendingSearch) return;
    const { query, zero } = pendingSearch;
    pendingSearch = null;
    if (query === lastSearch) return;
    lastSearch = query;
    if (!query) return;
    track("models.search_used");
    if (zero) track("models.search_zero_results");
  }
  function scheduleSearch(resultCount) {
    clearTimeout(searchTimer);
    const query = normalize(search.value);
    if (!query) lastSearch = "";
    pendingSearch = { query, zero: resultCount === 0 };
    searchTimer = setTimeout(flushSearch, 500);
  }
  // The endpoint accepts fixed names: this page's "price" sort is "input", "confidential" is "verified".
  const trackSort = (value) => track("models.sort_changed", { sort: value === "price" ? "input" : value });
  const trackFilter = (filter) => {
    if (["all", "trusted", "verified", "zdr", "open", "us", "eu"].includes(filter)) track("models.filter_changed", { filter });
  };
  const numberValue = (card, key, fallback = Number.POSITIVE_INFINITY) => {
    const raw = card.dataset[key];
    if (raw === undefined || raw === "") return fallback;
    const value = Number(raw);
    return Number.isFinite(value) ? value : fallback;
  };
  const isMedia = (card) => card.dataset.kind === "image" || card.dataset.kind === "video";

  // Read the link: new parameters first, then the old ?filter= values.
  setSearch(params.get("q") || "");
  const requestedSort = params.get("sort") === "input" ? "price" : params.get("sort");
  if ([...sort.options].some((option) => option.value === requestedSort)) sort.value = requestedSort;
  const legacyFilter = explorer.dataset.initialFilter;
  const requestedPrivacy = params.get("privacy") || (legacyFilter in privacyRank ? legacyFilter : "open");
  privacyOptions.forEach((option) => { option.checked = option.value === (requestedPrivacy in privacyRank ? requestedPrivacy : "open"); });
  const requestedOrigins = new Set((params.get("origin") || "").split(",").filter(Boolean));
  originOptions.forEach((option) => { option.checked = requestedOrigins.has(option.value); });
  openWeights.checked = params.get("open_weights") === "1" || legacyFilter === "open";

  const privacy = () => (privacyOptions.find((option) => option.checked) || {}).value || "open";
  const origins = () => originOptions.filter((option) => option.checked).map((option) => option.value);

  function priceValue(card) {
    if (kind === "image" || kind === "video") return numberValue(card, "mediaPrice");
    return isMedia(card) ? Number.POSITIVE_INFINITY : numberValue(card, "inputPrice");
  }

  function sortCards(matches) {
    const mode = sort.value;
    return matches.sort((left, right) => {
      if (mode === "price") return priceValue(left) - priceValue(right);
      if (mode === "output") return numberValue(left, "outputPrice") - numberValue(right, "outputPrice");
      if (mode === "context") return numberValue(right, "context", 0) - numberValue(left, "context", 0);
      if (mode === "providers") return numberValue(right, "providerCount", 0) - numberValue(left, "providerCount", 0);
      if (mode === "name") return left.dataset.modelId.localeCompare(right.dataset.modelId);
      return numberValue(left, "initialIndex", 0) - numberValue(right, "initialIndex", 0);
    });
  }

  // Every filter except the type tab, so the tabs can show their own counts.
  function passesFilters(card, query, minimum, originSet) {
    if ((privacyRank[card.dataset.privacy] || 0) < minimum) return false;
    if (originSet.size && !originSet.has(card.dataset.origin)) return false;
    if (openWeights.checked && card.dataset.openWeights !== "true") return false;
    return window.TRModelSearch.matches(card.dataset.searchText || "", query);
  }

  function filtersActive() {
    return Boolean(search.value.trim()) || privacy() !== "open" || origins().length > 0
      || openWeights.checked || sort.value !== "featured";
  }

  function writeUrl() {
    const next = new URLSearchParams();
    const query = search.value.trim();
    if (kind !== "all") next.set("makes", kind);
    if (query) next.set("q", query);
    if (privacy() !== "open") next.set("privacy", privacy());
    if (origins().length) next.set("origin", origins().join(","));
    if (openWeights.checked) next.set("open_weights", "1");
    if (sort.value !== "featured") next.set("sort", sort.value);
    if (serverFilter) next.set("filter", serverFilter);
    const queryString = next.toString();
    history.replaceState(null, "", `${window.location.pathname}${queryString ? `?${queryString}` : ""}`);
  }

  // Phones swipe the tab row sideways: keep the chosen tab on screen and fade the edge that has more tabs.
  function markRowEnds() {
    if (!kindRow) return;
    const overflow = kindRow.scrollWidth - kindRow.clientWidth;
    kindRow.classList.toggle("has-more-right", overflow > 2 && kindRow.scrollLeft < overflow - 2);
    kindRow.classList.toggle("has-more-left", overflow > 2 && kindRow.scrollLeft > 2);
  }

  function keepActiveTabInView() {
    const tab = kindRow && kindRow.querySelector('[aria-current="page"]');
    if (!tab || kindRow.scrollWidth <= kindRow.clientWidth) { markRowEnds(); return; }
    const left = tab.offsetLeft - kindRow.offsetLeft;
    const right = left + tab.offsetWidth;
    if (left < kindRow.scrollLeft) kindRow.scrollLeft = Math.max(0, left - 24);
    else if (right > kindRow.scrollLeft + kindRow.clientWidth) kindRow.scrollLeft = right - kindRow.clientWidth + 24;
    // Close to either end: go all the way, so no faded edge sits over a tab that is fully in view.
    const max = kindRow.scrollWidth - kindRow.clientWidth;
    if (kindRow.scrollLeft > max - 32) kindRow.scrollLeft = max;
    else if (kindRow.scrollLeft < 32) kindRow.scrollLeft = 0;
    markRowEnds();
  }

  function renderChrome() {
    explorer.dataset.activeKind = kind;
    kindTabs.forEach((tab) => {
      if (tab.dataset.modelKindTab === kind) tab.setAttribute("aria-current", "page");
      else tab.removeAttribute("aria-current");
    });
    keepActiveTabInView();
    sortHeads.forEach((button) => {
      const th = button.closest("th");
      const active = button.dataset.sortKey === sort.value;
      th.classList.toggle("is-sorted", active);
      if (active) th.setAttribute("aria-sort", ascending.has(sort.value) ? "ascending" : "descending");
      else th.removeAttribute("aria-sort");
    });
    const chosenPrivacy = privacyOptions.find((option) => option.checked);
    sortOptions.forEach((option) => { option.checked = option.value === sort.value; });
    if (sortSummary) sortSummary.textContent = sort.options[sort.selectedIndex].textContent;
    privacySummary.textContent = chosenPrivacy ? chosenPrivacy.closest("label").querySelector("[data-option-label]").textContent : "Open";
    const chosenOrigins = originOptions.filter((option) => option.checked);
    originSummary.textContent = chosenOrigins.length === 0 ? "Any"
      : chosenOrigins.length === 1 ? chosenOrigins[0].closest("label").querySelector("[data-option-label]").textContent
        : `${chosenOrigins.length} selected`;
  }

  function render() {
    const query = normalize(search.value);
    const minimum = privacyRank[privacy()] || 0;
    const originSet = new Set(origins());
    const filtered = cards.filter((card) => passesFilters(card, query, minimum, originSet));
    const tally = { all: filtered.length };
    filtered.forEach((card) => { tally[card.dataset.kind] = (tally[card.dataset.kind] || 0) + 1; });
    kindCounts.forEach((node) => { node.textContent = String(tally[node.dataset.kindCount] || 0); });

    const matches = sortCards(filtered.filter((card) => kind === "all" || card.dataset.kind === kind));
    matches.forEach((card) => results.append(card));
    const visible = matches.slice(0, visibleLimit);
    const visibleSet = new Set(visible);
    cards.forEach((card) => { card.hidden = !visibleSet.has(card); });

    // Model origin and Open weights describe one model; a route can answer with models of any origin.
    const pinnedFits = (kind === "all" || kind === "text") && originSet.size === 0 && !openWeights.checked;
    let pinnedShown = 0;
    pinnedRows.forEach((row) => {
      row.hidden = !(pinnedFits && (privacyRank[row.dataset.privacy] || 0) >= minimum
        && window.TRModelSearch.matches(row.dataset.searchText || "", query));
      if (!row.hidden) pinnedShown += 1;
    });
    pinnedHeads.forEach((head, index) => { head.hidden = pinnedShown === 0 || (index > 0 && matches.length === 0); });

    const noun = kindNouns[kind] || "";
    count.textContent = `Showing ${visible.length} of ${matches.length} ${noun}${matches.length === 1 ? "model" : "models"}`;
    empty.hidden = matches.length !== 0 || pinnedShown > 0;
    showMore.hidden = matches.length <= visible.length;
    if (!showMore.hidden) {
      const remaining = matches.length - visible.length;
      showMore.textContent = `Show ${Math.min(pageSize, remaining)} more models`;
    }
    clearButtons.forEach((button) => { button.hidden = !filtersActive(); });
    if (sheetTotal) sheetTotal.textContent = `Show ${matches.length} ${matches.length === 1 ? "model" : "models"}`;
    if (filterCount) {
      const chosen = (privacy() !== "open" ? 1 : 0) + origins().length + (openWeights.checked ? 1 : 0);
      filterCount.textContent = String(chosen);
      filterCount.hidden = chosen === 0;
      sheetOpen.setAttribute("aria-label", chosen ? `Filters, ${chosen} on` : "Filters");
    }
    const requestParams = new URLSearchParams({ category: "model" });
    if (search.value.trim()) requestParams.set("model", search.value.trim().slice(0, 200));
    requestLinks.forEach((link) => {
      link.href = `/support?${requestParams.toString()}#support-inquiry`;
    });
    renderChrome();
    writeUrl();
    return matches.length;
  }

  function refresh() {
    visibleLimit = pageSize;
    render();
  }

  function setKind(next) {
    kind = kinds.has(next) ? next : "all";
    refresh();
  }

  kindTabs.forEach((tab) => tab.addEventListener("click", (event) => {
    event.preventDefault();
    setKind(tab.dataset.modelKindTab);
  }));
  if (kindRow) kindRow.addEventListener("scroll", markRowEnds, { passive: true });
  window.addEventListener("resize", markRowEnds);
  sortHeads.forEach((button) => button.addEventListener("click", () => {
    flushSearch();
    sort.value = sort.value === button.dataset.sortKey ? "featured" : button.dataset.sortKey;
    trackSort(sort.value);
    refresh();
  }));
  searchBoxes.forEach((box) => box.addEventListener("input", () => {
    searchBoxes.forEach((other) => { if (other !== box) other.value = box.value; });
    visibleLimit = pageSize;
    scheduleSearch(render());
    if (!box.closest(".trnav")) return;
    // The header box stays on screen while the page scrolls: bring the top of the list (tabs and result count)
    // just under the header, from above or below, so typing always shows its results.
    const headerBottom = document.querySelector(".trnav")?.getBoundingClientRect().bottom || 0;
    const top = explorer.getBoundingClientRect().top;
    if (Math.abs(top - headerBottom) > 1) window.scrollTo({ top: window.scrollY + top - headerBottom, behavior: "instant" });
  }));
  searchBoxes.forEach((box) => box.addEventListener("blur", flushSearch));
  window.addEventListener("pagehide", flushSearch);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") flushSearch();
  });
  sort.addEventListener("change", refresh);
  // Arrow keys move through a list's options without closing it; a click or Enter closes it.
  let arrowKeyChoice = false;
  const closeDropdown = (option) => {
    const dropdown = option.closest("details");
    dropdown.open = false;
    dropdown.querySelector("summary").focus({ preventScroll: true });
  };
  [...sortOptions, ...privacyOptions].forEach((option) => option.addEventListener("keydown", (event) => {
    if (event.key.startsWith("Arrow")) {
      arrowKeyChoice = true;
      setTimeout(() => { arrowKeyChoice = false; });
    }
    if (event.key === "Enter" && !panelIsOpen()) {
      event.preventDefault();
      closeDropdown(option);
    }
  }));
  const closeAfterChoice = (option) => {
    const byArrow = arrowKeyChoice;
    arrowKeyChoice = false;
    if (!byArrow && !panelIsOpen()) closeDropdown(option);
  };
  sortOptions.forEach((option) => option.addEventListener("change", () => {
    flushSearch();
    sort.value = option.value;
    trackSort(sort.value);
    refresh();
  }));
  openWeights.addEventListener("change", () => {
    if (openWeights.checked) trackFilter("open");
    refresh();
  });
  // Origin is not sent: the endpoint's "us" and "eu" values mean the older route filters, not model origin.
  originOptions.forEach((option) => option.addEventListener("change", refresh));
  privacyOptions.forEach((option) => option.addEventListener("change", () => {
    trackFilter({ open: "all", confidential: "verified" }[option.value] || option.value);
    refresh();
  }));
  // Closing on click, not change, also closes the list when the chosen option is clicked again.
  [...sortOptions, ...privacyOptions].forEach((option) => option.addEventListener("click", () => closeAfterChoice(option)));
  showMore.addEventListener("click", () => {
    visibleLimit += pageSize;
    render();
  });
  clearButtons.forEach((button) => button.addEventListener("click", () => {
    flushSearch();
    lastSearch = "";
    if (sort.value !== "featured") trackSort("featured");
    setSearch("");
    sort.value = "featured";
    privacyOptions.forEach((option) => { option.checked = option.value === "open"; });
    originOptions.forEach((option) => { option.checked = false; });
    openWeights.checked = false;
    visibleSearch().focus();
    refresh();
  }));

  // One dropdown open at a time; outside clicks and Escape close it.
  // Inside the Filters panel both lists stay open, so these rules apply to the filter row only.
  dropdowns.forEach((dropdown) => dropdown.addEventListener("toggle", () => {
    if (panelIsOpen()) {
      // In the Filters panel, bring the opened Sort list fully into view above the buttons.
      if (dropdown.open && dropdown.hasAttribute("data-sort-dd")) dropdown.scrollIntoView({ block: "end", behavior: "smooth" });
      return;
    }
    if (dropdown.open) dropdowns.forEach((other) => { if (other !== dropdown) other.open = false; });
  }));
  document.addEventListener("click", (event) => {
    if (panelIsOpen()) return;
    dropdowns.forEach((dropdown) => { if (dropdown.open && !dropdown.contains(event.target)) dropdown.open = false; });
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (panelIsOpen()) { setPanel(false); return; }
    dropdowns.forEach((dropdown) => {
      if (!dropdown.open) return;
      dropdown.open = false;
      dropdown.querySelector("summary").focus();
    });
  });

  // Delegate provider clicks so asynchronously loaded comparisons are covered too.
  function trackLink(event) {
    if (event.type === "auxclick" && event.button !== 1) return;
    const link = event.target.closest("a[href]");
    if (!link) return;
    // A model row, a pinned route, or one of the models listed under a pinned route.
    const card = link.closest("[data-route-member], [data-model-id]");
    if (!card) return;
    const href = link.getAttribute("href");
    const model_id = card.dataset.routeMember || card.dataset.modelId;
    if (href.startsWith("/providers/")) {
      track("models.provider_clicked", { model_id, provider_id: decodeURIComponent(href.slice(11)) });
    } else if (link.closest(".models-name-title, .models-routes-link, .models-routes-foot, .models-pinned-row .models-route-provider")) {
      track("models.model_clicked", { model_id });
    }
  }
  explorer.addEventListener("click", trackLink);
  explorer.addEventListener("auxclick", trackLink);

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function dollarsPerMillion(raw) {
    const value = Number(raw);
    if (!Number.isFinite(value)) return null;
    return value * 1_000_000;
  }

  // Prices sit under "per 1M" headings, so cells show the dollar figure alone.
  function formatDollarValue(value) {
    if (value >= 100) return `$${value.toLocaleString(undefined, { maximumFractionDigits: 0 })}`;
    if (value >= 1) return `$${value.toFixed(2).replace(/\.00$/, "")}`;
    if (value >= 0.01) return `$${value.toFixed(3).replace(/0+$/, "").replace(/\.$/, "")}`;
    return `$${value.toFixed(5).replace(/0+$/, "").replace(/\.$/, "")}`;
  }

  function priceValues(routes, key) {
    return routes
      .map((route) => dollarsPerMillion(route.pricing && route.pricing[key]))
      .filter((value) => value !== null && value > 0)
      .sort((left, right) => left - right);
  }

  function priceRange(routes, key) {
    const values = priceValues(routes, key);
    if (!values.length) return "—";
    if (values[0] === values[values.length - 1]) return formatDollarValue(values[0]);
    return `${formatDollarValue(values[0])} – ${formatDollarValue(values[values.length - 1])}`;
  }

  function formatContext(tokens) {
    if (!tokens) return "—";
    if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(2).replace(/\.?0+$/, "")}M`;
    if (tokens >= 1_000) return `${Math.round(tokens / 1_000)}K`;
    return String(tokens);
  }

  // The strongest level any of a provider's routes meets, using the levels of the Privacy filter.
  const routeLevels = {
    trusted: { rank: 3, label: "Trusted", title: "Confidential route from an operator selected for physical security and reliability history." },
    confidential: { rank: 2, label: "Confidential", title: "Attested hardware, end-to-end encryption and zero retention." },
    zdr: { rank: 1, label: "ZDR", title: "Documented zero data retention." },
  };

  function routeLevel(routes) {
    let best = null;
    routes.forEach((route) => {
      const posture = route.trustedrouter || {};
      let level = null;
      if (Number(posture.privacy_tier) >= 4) level = "trusted";
      else if (posture.provider_confidential_compute === true && posture.provider_e2ee === true && posture.provider_zero_data_retention === true) level = "confidential";
      else if (posture.provider_zero_data_retention === true) level = "zdr";
      if (level && (!best || routeLevels[level].rank > routeLevels[best].rank)) best = level;
    });
    return best;
  }

  function routeCell(tag, label, content, className = "") {
    const cell = document.createElement(tag);
    if (className) cell.className = className;
    if (label) cell.dataset.label = label;
    if (content instanceof Node) cell.append(content);
    else if (content !== undefined) cell.textContent = content;
    return cell;
  }

  function privacyContent(level, providerName) {
    if (level) {
      const badge = element("span", `models-badge models-badge-${level}`, routeLevels[level].label);
      badge.title = routeLevels[level].title;
      return badge;
    }
    const policy = element("span", "models-route-policy", "Provider policy");
    policy.tabIndex = 0;
    policy.title = `Retention follows ${providerName}'s own policy.`;
    return policy;
  }

  function renderRoutes(container, routes, mediaPrices) {
    container.replaceChildren();
    const creditRoutes = routes.filter((route) => route.usage_type === "Credits");
    if (!creditRoutes.length) {
      container.append(element("p", "model-route-error", "No active Credits provider routes are published for this model."));
      return;
    }

    const grouped = new Map();
    creditRoutes.forEach((route) => {
      const key = route.provider || route.provider_name || "provider";
      if (!grouped.has(key)) grouped.set(key, []);
      grouped.get(key).push(route);
    });

    const providers = [...grouped.entries()].map(([slug, providerRoutes]) => {
      const level = routeLevel(providerRoutes);
      return {
        slug,
        routes: providerRoutes,
        name: providerRoutes[0].provider_name || providerRoutes[0].name || slug,
        level,
        rank: level ? routeLevels[level].rank : 0,
        input: priceValues(providerRoutes, "prompt")[0] ?? Infinity,
      };
    });
    // Strongest privacy first, then lowest input price, then name.
    providers.sort((left, right) => right.rank - left.rank || left.input - right.input || left.name.localeCompare(right.name));

    // The first few providers show at once; the rest wait behind "Show all".
    const firstShown = 5;
    const total = providers.length;
    const countText = (shown) => (shown < total ? `Showing ${shown} of ${total} providers` : `${total} provider${total === 1 ? "" : "s"}`);
    const head = element("div", "models-routes-head");
    const count = element("span", "models-routes-count", countText(Math.min(firstShown, total)));
    head.append(element("span", "models-routes-title", "Provider routes"), count);

    const table = document.createElement("table");
    table.className = "models-routes-table";
    const headRow = document.createElement("tr");
    const columns = mediaPrices ? ["Provider", "Privacy", "Price"] : ["Provider", "Privacy", "Input · per 1M", "Cached input · per 1M", "Output · per 1M", "Context"];
    columns.forEach((label, index) => {
      const th = element("th", index > 1 ? "models-route-num" : "", label);
      th.scope = "col";
      headRow.append(th);
    });
    table.createTHead().append(headRow);
    const body = table.createTBody();

    providers.forEach((provider) => {
      const row = document.createElement("tr");
      const link = element("a", "", provider.name);
      const page = provider.slug === "wandb" ? "coreweave" : provider.slug;
      link.href = `/providers/${encodeURIComponent(page)}`;
      const nameCell = routeCell("th", "", link, "models-route-provider");
      nameCell.scope = "row";
      row.append(nameCell);
      row.append(routeCell("td", "Privacy", privacyContent(provider.level, provider.name), "models-route-privacy"));
      if (mediaPrices) {
        row.append(routeCell("td", "Price", mediaPrices[provider.slug] || "Not published", "models-route-num"));
      } else {
        const contexts = provider.routes.map((route) => Number(route.context_length) || 0);
        row.append(routeCell("td", "Input", priceRange(provider.routes, "prompt"), "models-route-num"));
        row.append(routeCell("td", "Cached input", priceRange(provider.routes, "input_cache_read"), "models-route-num"));
        row.append(routeCell("td", "Output", priceRange(provider.routes, "completion"), "models-route-num"));
        row.append(routeCell("td", "Context", formatContext(Math.max(0, ...contexts)), "models-route-num"));
      }
      if (body.children.length >= firstShown) row.hidden = true;
      body.append(row);
    });
    container.append(head, table);
    if (total > firstShown) {
      const more = element("button", "models-routes-more", `Show all ${total} providers`);
      more.type = "button";
      more.addEventListener("click", () => {
        body.querySelectorAll("tr[hidden]").forEach((row) => { row.hidden = false; });
        count.textContent = countText(total);
        more.remove();
        body.rows[firstShown]?.querySelector("a")?.focus();
      });
      container.append(more);
    }
  }

  // The clipboard icon beside each model ID uses the site's shared copy button
  // (window.TRCode in content-layout.js): the icon turns into a check for two seconds.
  const copyStatus = explorer.querySelector("[data-copy-status]");
  if (window.TRCode) {
    explorer.querySelectorAll("[data-copy-model-id]").forEach((button) => {
      button.hidden = false;
      window.TRCode.wireCopy(button, {
        text: () => button.dataset.copyModelId,
        source: () => button.previousElementSibling,
        status: copyStatus,
        done: "Model ID copied.",
        fallback: "Model ID selected. Use your device's copy command.",
      });
    });
  }

  explorer.querySelectorAll("[data-route-toggle]").forEach((toggle) => {
    toggle.addEventListener("click", async () => {
      const panel = document.getElementById(toggle.getAttribute("aria-controls"));
      if (!panel) return;
      const open = toggle.getAttribute("aria-expanded") !== "true";
      if (open) track("models.comparison_expanded", { model_id: toggle.closest("[data-model-id]").dataset.modelId });
      toggle.setAttribute("aria-expanded", String(open));
      panel.hidden = !open;
      // Pinned routes list their models in the page; only model rows load provider routes.
      if (!toggle.dataset.endpointsUrl) return;
      if (!open || toggle.dataset.loaded === "true" || toggle.dataset.loading === "true") return;
      const container = panel.querySelector("[data-route-results]");
      toggle.dataset.loading = "true";
      container.replaceChildren(element("p", "model-route-loading", "Loading current provider routes…"));
      try {
        const response = await fetch(toggle.dataset.endpointsUrl, { headers: { Accept: "application/json" } });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const payload = await response.json();
        renderRoutes(container, Array.isArray(payload.data) ? payload.data : [],
          toggle.dataset.mediaPrices ? JSON.parse(toggle.dataset.mediaPrices) : null);
        toggle.dataset.loaded = "true";
      } catch (_error) {
        container.replaceChildren(element("p", "model-route-error", "Provider routes could not be loaded. Try again."));
      } finally {
        delete toggle.dataset.loading;
      }
    });
  });

  // The Filters panel (phones and tablets). Results update behind it as filters change;
  // "Show N models", the close button, Escape or a tap on the dimmed page closes it.
  function setPanel(open) {
    if (!sheet) return;
    const wasOpen = panelIsOpen();
    if (open && !panelLayout.matches) return;
    sheet.toggleAttribute("data-open", open);
    sheetDim.hidden = !open;
    sheetOpen.setAttribute("aria-expanded", String(open));
    document.documentElement.classList.toggle("models-sheet-open", open);
    if (open) {
      sheet.setAttribute("role", "dialog");
      sheet.setAttribute("aria-modal", "true");
      dropdowns.forEach((dropdown) => { dropdown.open = !dropdown.hasAttribute("data-sort-dd"); });
      sheet.scrollTop = 0;
      sheet.querySelector("#models-filter-sheet-title").focus({ preventScroll: true });
    } else {
      sheet.removeAttribute("role");
      sheet.removeAttribute("aria-modal");
      dropdowns.forEach((dropdown) => { dropdown.open = false; });
      if (wasOpen && panelLayout.matches) sheetOpen.focus({ preventScroll: true });
    }
  }
  if (sheet) {
    sheetOpen.addEventListener("click", () => setPanel(true));
    sheetDim.addEventListener("click", () => setPanel(false));
    sheet.querySelectorAll("[data-filter-sheet-close]").forEach((button) => button.addEventListener("click", () => setPanel(false)));
    sheet.querySelector("[data-filter-sheet-reset]").addEventListener("click", () => {
      if (sort.value !== "featured") trackSort("featured");
      sort.value = "featured";
      privacyOptions.forEach((option) => { option.checked = option.value === "open"; });
      originOptions.forEach((option) => { option.checked = false; });
      openWeights.checked = false;
      refresh();
    });
    panelLayout.addEventListener("change", () => setPanel(false));
  }
  // Cards (phones and tablets): a tap anywhere on the card opens its providers, not just the small arrow.
  // The name link, the copy button and the model ID keep their own behaviour.
  explorer.addEventListener("click", (event) => {
    if (!panelLayout.matches) return;
    const row = event.target.closest(".models-table-row > tr:first-child");
    if (!row || event.target.closest("a, button, code, input, select, label")) return;
    if (String(window.getSelection && window.getSelection()).trim()) return;
    const toggle = row.querySelector("[data-route-toggle]");
    if (toggle) toggle.click();
  });

  // Privacy badges and the (i) markers open one shared definition popover.
  // Click, tap, Enter or Space opens it; Esc, a second click or a click
  // elsewhere closes it, and focus returns to the control that opened it.
  const help = explorer.querySelector("[data-models-help-popover]");
  const helpData = (() => {
    try { return JSON.parse(document.getElementById("models-help-data").textContent); } catch { return {}; }
  })();
  let helpOwner = null;
  function closeHelp(returnFocus) {
    if (!help || !helpOwner) return;
    help.hidden = true;
    helpOwner.setAttribute("aria-expanded", "false");
    if (returnFocus) helpOwner.focus();
    helpOwner = null;
  }
  function openHelp(owner) {
    const entry = helpData[owner.dataset.modelsHelp];
    if (!help || !entry) return;
    if (helpOwner) closeHelp(false);
    help.querySelector(".models-help-title").textContent = entry.title;
    help.querySelector(".models-help-text").textContent = entry.text;
    // Origin is not a privacy level, so its popover has no link to the privacy legend.
    help.querySelector(".models-help-link").hidden = owner.dataset.modelsHelp === "origin";
    help.hidden = false;
    const box = owner.getBoundingClientRect();
    const host = help.offsetParent ? help.offsetParent.getBoundingClientRect() : { left: -window.scrollX, top: -window.scrollY };
    const width = help.offsetWidth;
    const left = Math.max(16, Math.min(box.left, document.documentElement.clientWidth - width - 16));
    help.style.left = `${left - host.left}px`;
    help.style.top = `${box.bottom - host.top + 8}px`;
    owner.setAttribute("aria-expanded", "true");
    helpOwner = owner;
    // Move focus into the dialog so screen readers announce the definition
    // and keyboard users reach its link with one Tab.
    help.focus({ preventScroll: true });
  }
  if (help) {
    explorer.addEventListener("click", (event) => {
      const owner = event.target.closest("[data-models-help]");
      if (!owner) return;
      event.preventDefault();
      event.stopPropagation();
      if (helpOwner === owner) closeHelp(false);
      else openHelp(owner);
    });
    document.addEventListener("click", (event) => {
      if (helpOwner && !help.contains(event.target) && !event.target.closest("[data-models-help]")) closeHelp(false);
    });
    help.querySelector(".models-help-link").addEventListener("click", () => closeHelp(false));
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && helpOwner) closeHelp(true);
      // Keep tab order anchored to the control that opened the popover:
      // Shift+Tab goes back to it, and Tab past the last item continues from it.
      if (event.key === "Tab" && helpOwner && help.contains(document.activeElement)) {
        const link = help.querySelector(".models-help-link");
        const last = link.hidden ? help : link;
        if (event.shiftKey) {
          event.preventDefault();
          closeHelp(true);
        } else if (document.activeElement === last) {
          closeHelp(true);
        }
      }
    });
    window.addEventListener("resize", () => closeHelp(false));
    // Typing in search or changing a filter re-renders the rows, which would
    // leave the popover pointing at a row that moved or disappeared.
    document.addEventListener("input", () => closeHelp(false));
    document.addEventListener("change", () => closeHelp(false));
    // Tabbing out of the dialog closes it.
    help.addEventListener("focusout", (event) => {
      if (helpOwner && event.relatedTarget && !help.contains(event.relatedTarget) && event.relatedTarget !== helpOwner) closeHelp(false);
    });
  }

  render();
})();
