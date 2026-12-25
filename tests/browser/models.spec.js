const { expect, test } = require("@playwright/test");

// Each test has a page of its own and changes nothing on the server, so CI's
// shards may divide them.
test.describe.configure({ mode: "parallel" });

test("model providers default to privacy and keep details paired when sorted", async ({ page }) => {
  // Confidential.ai's 1017 route retires on 2026-12-25; Maple's managed
  // 1214 route is the confidential row that stays.
  await page.goto("/models/deepseek/deepseek-v4.1-flash-1214");
  const control = page.getByRole("radiogroup", { name: "Sort providers" });
  const privacy = control.getByRole("radio", { name: "Privacy" });
  const price = control.getByRole("radio", { name: "Input price" });
  await expect(control.getByRole("radio", { name: "Output price" })).toHaveCount(1);
  await expect(control.getByRole("radio", { name: "Speed" })).toHaveCount(0);
  const rows = page.locator("tr.md-provider");
  const read = () => rows.evaluateAll((items) => items.map((row) => ({
    id: row.id, privacy: Number(row.dataset.sortPrivacy), price: Number(row.dataset.sortPrice),
    input: Number(row.dataset.sortInput),
  })));
  await expect(privacy).toBeChecked();
  const initial = await read();
  expect(new Set(initial.map((r) => r.privacy)).size).toBeGreaterThan(1);
  expect(initial).toEqual([...initial].sort((a, b) => b.privacy - a.privacy || a.price - b.price));
  const selected = page.locator("#provider-maple");
  await expect(selected).toHaveAttribute("data-sort-privacy", "3");
  await selected.locator(".md-toggle").click();
  await price.click();
  await expect(price).toBeChecked();
  expect(await read()).toEqual([...initial].sort((a, b) => a.input - b.input || a.price - b.price));
  await expect(page.locator("#provider-maple + #provider-maple-details")).toBeVisible();
  await price.press("ArrowLeft");
  await expect(privacy).toBeChecked();
  expect(await read()).toEqual(initial);
  await expect(selected.locator(".md-toggle")).toHaveAttribute("aria-expanded", "true");
});

test("provider Speed blends timings and filters whole provider pairs", async ({ page }) => {
  // Populate the test server's unmeasured rows before deferred scripts run.
  await page.addInitScript(() => {
    document.addEventListener("readystatechange", () => {
      if (document.readyState !== "interactive") return;
      const rows = document.querySelectorAll("tr.md-provider");
      Object.assign(rows[0].dataset, { sortTtft: 200, sortTtlt: 30000, sortThroughput: 33.33 });
      Object.assign(rows[1].dataset, { sortTtft: 250, sortTtlt: 12500, sortThroughput: 80 });
      Object.assign(rows[2].dataset, { sortTtft: 2000, sortTtlt: 10000, sortThroughput: 100 });
      rows[3].dataset.sortTtft = 3000;
    });
  });
  await page.goto("/models/deepseek/deepseek-v4.1-flash-1017");
  const rows = page.locator("tr.md-provider");
  const ids = () => rows.evaluateAll((items) => items.map((row) => row.id));
  const initial = await ids();
  const [start, balanced, finish, firstOnly] = initial;
  const metric = page.getByRole("combobox", { name: "Speed metric" });
  const filter = page.getByRole("combobox", { name: "Speed filter" });
  await rows.nth(1).locator(".md-toggle").click();
  await page.getByRole("radio", { name: "Speed" }).click();
  await expect(metric).toHaveValue("combined");
  // 40% start + 60% finish gives 0.60, 0.80 and 0.64 respectively.
  expect((await ids()).slice(0, 3)).toEqual([balanced, finish, start]);
  await expect(rows.first().locator(".md-timing")).toHaveText("250 ms TTFT · ~12.5 s / 1K");
  await filter.selectOption("10000");
  expect(await ids()).toEqual([finish]);
  await expect(page.locator("tr.md-provider-detail")).toHaveCount(1);
  await metric.selectOption("ttft");
  await expect(filter).toHaveValue("");
  await filter.selectOption("measured");
  expect(await ids()).toEqual([start, balanced, finish, firstOnly]);
  await filter.selectOption("500");
  expect(await ids()).toEqual([start, balanced]);
  await metric.selectOption("ttlt");
  expect((await ids()).slice(0, 3)).toEqual([finish, balanced, start]);
  await metric.selectOption("throughput");
  await filter.selectOption("50");
  expect(await ids()).toEqual([finish, balanced]);
  await expect(rows.first().locator(".md-timing")).toHaveText("100.0 tokens/s");
  await page.getByRole("radio", { name: "Privacy" }).click();
  await expect(metric).toBeHidden();
  expect(await ids()).toEqual(initial);
  await expect(page.locator(`#${balanced} + #${balanced}-details`)).toBeVisible();
});

test("models explorer prioritizes frontier models and searches immediately", async ({ page }) => {
  await page.goto("/models");

  const search = page.locator(".trnav").getByRole("searchbox", { name: "Search models" });
  await expect(search).toBeVisible();
  const visibleCards = page.locator("[data-model-card]:visible");
  await expect(visibleCards.first()).toHaveAttribute("data-model-id", "z-ai/glm-5.3-flash");
  expect(await visibleCards.count()).toBeLessThanOrEqual(24);
  await expect(page.getByRole("table", { name: "Model catalog" })).toHaveCount(1);
  expect(await page.evaluate(() => document.documentElement.scrollHeight)).toBeLessThan(12_000);

  await search.fill("kimi k3");
  await expect(page.locator('[data-model-card][data-model-id="moonshotai/kimi-k3"]')).toBeVisible();
  await expect(page.locator('[data-model-card][data-model-id="trustedrouter/auto"]')).toBeHidden();
  await expect(page.locator("[data-model-result-count]")).toContainText("model");

  await search.fill("");
  await page.locator('[data-sort-key="price"]:visible').click();
  await expect(visibleCards.first()).not.toHaveAttribute("data-input-price", "");
});

test("models explorer loads provider cache prices without horizontal overflow", async ({ page }) => {
  await page.goto("/models?q=glm-5.3-flash");
  const card = page.locator('[data-model-card][data-model-id="z-ai/glm-5.3-flash"]');
  await expect(card).toBeVisible();
  await card.locator("[data-route-toggle]").click();
  await expect(card.locator(".models-routes-table tbody tr").first()).toBeVisible();
  await expect(card.locator(".models-routes-table th", { hasText: "Cached input" })).toBeVisible();
  await expect(card.locator(".models-routes-table")).not.toContainText("BYOK");

  for (const viewport of [
    { width: 1280, height: 800 },
    { width: 390, height: 844 },
  ]) {
    await page.setViewportSize(viewport);
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - window.innerWidth,
    );
    expect(overflow).toBeLessThanOrEqual(2);
  }
});

test("expanded provider privacy shows both dimensions and never combines different routes", async ({ page }) => {
  const route = (provider, posture, usage_type = "Credits") => ({
    provider, provider_name: provider, usage_type, trustedrouter: posture,
    pricing: { prompt: "0.000001", completion: "0.000002" },
  });
  await page.route("**/v1/models/z-ai/glm-5.3-flash/endpoints", (request) => request.fulfill({
    json: { data: [
      route("tinfoil", { provider_confidential_compute: true, provider_e2ee: true, provider_zero_data_retention: true }),
      route("phala", { provider_confidential_compute: true, provider_e2ee: false }),
      route("phala", { provider_confidential_compute: false, provider_e2ee: true }),
      route("openai", { provider_zero_data_retention: true }),
      route("unknown-zdr", { provider_confidential_compute: true, provider_e2ee: true, provider_zero_data_retention: null }),
      route("retained", { provider_confidential_compute: true, provider_e2ee: true, provider_zero_data_retention: false }),
      route("novita", { stores_content: false, attested_gateway: true }),
      route("novita", { provider_confidential_compute: true, provider_e2ee: true, provider_zero_data_retention: true }, "BYOK"),
    ] },
  }));
  await page.goto("/models?q=glm-5.3-flash");
  const card = page.locator('[data-model-id="z-ai/glm-5.3-flash"]');
  await card.locator("[data-route-toggle]").click();
  // One row per provider; the BYOK route is left out. Each row shows its strongest proven level, or the provider's own policy.
  const rows = card.locator(".models-routes-table tbody tr");
  await expect(rows).toHaveCount(6);
  await expect(rows.filter({ hasText: "tinfoil" }).locator(".models-badge-confidential")).toHaveCount(1);
  await expect(rows.filter({ hasText: "openai" }).locator(".models-badge-zdr")).toHaveCount(1);
  for (const slug of ["phala", "novita", "unknown-zdr", "retained"]) {
    await expect(rows.filter({ hasText: slug }).locator(".models-badge")).toHaveCount(0);
    await expect(rows.filter({ hasText: slug })).toContainText("Provider policy");
  }
});

test("model privacy is visible in the row and old filter links still work", async ({ page }) => {
  await page.goto("/models?filter=e2e");
  await expect(page.locator("[data-privacy-summary]")).toHaveText("Verified");
  const cards = page.locator("[data-model-card]:visible");
  expect(await cards.count()).toBeGreaterThan(0);
  for (const card of await cards.all()) {
    await expect(card.locator('[data-col="privacy"] [data-privacy]')).toHaveAttribute("data-privacy", /^(trusted|confidential)$/);
  }
  await expect(page).toHaveURL(/privacy=confidential/);
  await expect(page).not.toHaveURL(/filter=/);
});

for (const width of [1280, 390]) {
  test(`privacy badges and info markers open a definition popover at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await page.goto("/models");
    const help = page.locator("#models-help");
    await expect(help).toBeHidden();

    const badge = page.locator("[data-model-card] button.models-badge:visible").first();
    const card = badge.locator("xpath=ancestor::*[@data-model-card][1]");
    const cardClassBefore = await card.getAttribute("class");
    await badge.click();
    await expect(help).toBeVisible();
    await expect(badge).toHaveAttribute("aria-expanded", "true");
    await expect(help).toBeFocused();
    await expect(help.locator(".models-help-link")).toHaveAttribute("href", "#privacy-levels");
    expect(await card.getAttribute("class")).toBe(cardClassBefore);
    const box = await help.boundingBox();
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(width);

    await page.keyboard.press("Escape");
    await expect(help).toBeHidden();
    await expect(badge).toBeFocused();
    await expect(page.locator("#privacy-levels")).toBeVisible();
  });
}

test("the Origin info marker opens with the keyboard and closes on an outside click", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.goto("/models");
  const info = page.locator('button.models-info[data-models-help="origin"]').first();
  await info.focus();
  await page.keyboard.press("Enter");
  const help = page.locator("#models-help");
  await expect(help).toBeVisible();
  await expect(help).toContainText("Origin");
  await expect(help.locator(".models-help-link")).toBeHidden();
  await page.mouse.click(5, 400);
  await expect(help).toBeHidden();
});

test("filtering the catalog closes an open definition popover", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.goto("/models");
  const help = page.locator("#models-help");
  await page.locator("[data-model-card] button.models-badge:visible").first().click();
  await expect(help).toBeVisible();
  // Dispatch the input event directly, so the popover closes because the rows
  // changed rather than because focus left it.
  await page.locator("[data-model-search]").first().evaluate((el) => {
    el.value = "glm";
    el.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await expect(help).toBeHidden();
});

test("tabbing out of a definition popover continues from the control that opened it", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.goto("/models");
  const help = page.locator("#models-help");
  const info = page.locator('button.models-info[data-models-help="privacy"]').first();
  await info.focus();
  await page.keyboard.press("Enter");
  await expect(help).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  await expect(help).toBeHidden();
  await expect(info).toBeFocused();
  await page.keyboard.press("Enter");
  await page.keyboard.press("Tab");
  await expect(help.locator(".models-help-link")).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(help).toBeHidden();
  const nextInTable = await page.evaluate(() => Boolean(document.activeElement.closest(".models-table")));
  expect(nextInTable).toBe(true);
});

for (const width of [1440, 390, 320]) {
  test(`catalog uses one sticky search with shortcuts and URL state at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 844 });
    await page.goto("/models?q=kimi&sort=name");
    // The sticky header always has the search box; desktop also shows one beside the filters with the same text.
    const search = page.locator(".trnav").getByRole("searchbox", { name: "Search models" });
    const filterSearch = page.locator(".models-search-box input");
    await expect(page.locator(".trnav").getByRole("searchbox")).toHaveCount(1);
    await expect(search).toHaveValue("kimi");
    if (width >= 1120) {
      await expect(filterSearch).toBeVisible();
      await expect(filterSearch).toHaveValue("kimi");
      await filterSearch.fill("kimi k3");
      await expect(search).toHaveValue("kimi k3");
      await search.fill("kimi");
      await expect(filterSearch).toHaveValue("kimi");
    } else {
      await expect(filterSearch).toBeHidden();
    }
    await expect(page.locator("[data-model-sort]")).toHaveValue("name");
    await expect(page.locator("#model-search")).toHaveCount(0);
    for (const shortcut of ["Control+k", "Meta+k"]) {
      await search.evaluate(el => el.blur());
      await page.keyboard.press(shortcut);
      await expect(search).toBeFocused();
    }
    await search.fill("no-such-model-xyz");
    await expect(page.locator("[data-model-result-count]")).toHaveText("Showing 0 of 0 models");
    await expect(page.locator("[data-model-empty]")).toBeVisible();
    await expect(page.locator("[data-model-result-count]")).toBeInViewport();
    await page.locator("[data-model-clear]:visible").first().click();
    await expect(search).toHaveValue("");
    await expect(search).toBeFocused();
    await expect(page).toHaveURL(/\/models$/);
    await search.fill("deepseek");
    await expect(search).toHaveValue("deepseek");
    await expect(page).toHaveURL(/q=deepseek/);
    await page.reload();
    await expect(search).toHaveValue("deepseek");
    await page.evaluate(() => window.scrollTo(0, 800));
    expect((await search.boundingBox()).y).toBeGreaterThanOrEqual(0);
    await search.fill("kimi k3");
    await expect(page.locator('[data-model-id="moonshotai/kimi-k3"]')).toBeVisible();
    await expect(page.locator("[data-model-result-count]")).toBeInViewport();
    await expect(search).toBeInViewport();
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1);
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({ path: testInfo.outputPath("catalog-sticky-search.png") });
    await page.locator('[data-model-id="moonshotai/kimi-k3"] .models-name-title a').first().click();
    await expect(page.locator(".trnav [data-open-search]")).toBeVisible();
    await page.locator(".trnav [data-open-search]").click();
    await expect(page.locator("#model-query")).toBeFocused();
  });
}

for (const width of [1440, 390]) {
  // Every reload renders the entire catalog. Bound the number per test.
  for (const kinds of [['image', 'video', 'speech'], ['embeddings', 'decision', 'text']]) {
    test(`type filters for ${kinds.join(', ')} at ${width}px`, async ({ page }) => {
      test.slow();
      await page.setViewportSize({width, height: 900});
      await page.goto('/models');
      const cards = page.locator('[data-model-card]:visible');
      for (const kind of kinds) {
        // Phones scroll the tab row sideways; every type stays a tab.
        await page.locator(`[data-model-kind-tab="${kind}"]`).click();
        await expect(page).toHaveURL(new RegExp(`makes=${kind}`));
        const visibleKinds = await cards.evaluateAll(rows => rows.map(row => row.dataset.kind));
        expect([...new Set(visibleKinds)]).toEqual([kind]);
        await page.reload();
        await expect(page.locator('[data-model-explorer]')).toHaveAttribute('data-active-kind', kind);
      }
    });
  }

  test(`media prices at ${width}px`, async ({ page }) => {
    test.slow();
    await page.setViewportSize({width, height: 900});
    const cards = page.locator('[data-model-card]:visible');
    for (const [kind, unit] of [['image', '/image'], ['video', '/sec']]) {
      await page.goto(`/models?makes=${kind}&sort=price`);
      const priced = cards.filter({has: page.locator(`[data-col="price"]`)}).first();
      await expect(priced.locator('[data-col="price"]')).toContainText(unit);
      await expect(priced.locator('h2 a')).toHaveAttribute('href', /\/models\//);
      await priced.locator('[data-route-toggle]').click();
      await expect(priced.locator('.models-routes-table tbody tr').first()).toBeVisible();
      await expect(priced.locator('.models-routes-table')).toContainText(unit);
      await expect(priced.locator('.models-routes-table tbody a').first()).toHaveAttribute('href', /\/providers\//);
      const prices = await cards.evaluateAll(rows => rows.map(r => Number(r.dataset.mediaPrice || Infinity)));
      expect(prices).toEqual([...prices].sort((a,b) => a-b));
      expect(await page.evaluate(() => document.documentElement.scrollWidth-innerWidth)).toBeLessThanOrEqual(1);
    }
  });
}

for (const width of [1440, 390]) {
  test(`privacy, origin and open-weights filters combine and live in the URL at ${width}px`, async ({ page }) => {
    // Two full loads of the 900-model page plus every filter change.
    test.slow();
    await page.setViewportSize({width, height: 844});
    await page.goto('/models?makes=text&q=glm&sort=name');
    const phone = width <= 900;
    if (phone) {
      // Phones and tablets: the filters live in a panel opened from the Filters button beside the result count.
      await page.locator('[data-filter-sheet-open]').click();
      await expect(page.locator('[data-filter-sheet]')).toHaveAttribute('data-open', /.*/);
    } else {
      await page.locator('[data-privacy-summary]').click();
      await expect(page.getByText('For internal business content that isn\'t regulated.')).toBeVisible();
    }
    await page.locator('[data-privacy-option][value="zdr"]').check();
    await expect(page.locator('[data-privacy-summary]')).toHaveText('Zero data retention');
    if (!phone) {
      await page.locator('[data-origin-summary]').click();
      await expect(page.getByText('Not where your requests run.')).toBeVisible();
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1);
    await page.locator('[data-origin-option][value="cn"]').check({ force: phone });
    if (!phone) await page.keyboard.press('Escape');
    await page.locator('[data-open-weights-filter]').check();
    if (phone) await page.locator('.models-sheet-done').click();
    const expected = {makes:'text', q:'glm', sort:'name', privacy:'zdr', origin:'cn', open_weights:'1'};
    expect(Object.fromEntries(new URL(page.url()).searchParams)).toMatchObject(expected);
    const cards = page.locator('[data-model-card]:visible');
    expect(await cards.count()).toBeGreaterThan(0);
    for (const card of await cards.all()) {
      await expect(card).toHaveAttribute('data-kind', 'text');
      await expect(card).toHaveAttribute('data-origin', 'cn');
      await expect(card).toHaveAttribute('data-open-weights', 'true');
      await expect(card).toHaveAttribute('data-privacy', /^(trusted|confidential|zdr)$/);
    }
    if (phone) await expect(page.locator('[data-filter-sheet-open]')).toHaveAttribute('aria-label', 'Filters, 3 on');
    await page.reload();
    await expect(page.locator('[data-privacy-summary]')).toHaveText('Zero data retention');
    await expect(page.locator('[data-origin-summary]')).toHaveText('China');
    await expect(page.locator('[data-open-weights-filter]')).toBeChecked();
    if (phone) {
      // Clear inside the panel resets the filters and sort; the search stays.
      await page.locator('[data-filter-sheet-open]').click();
      await page.locator('[data-filter-sheet-reset]').click();
      await page.locator('.models-sheet-done').click();
      await expect(page).toHaveURL(/makes=text&q=glm$/);
    } else {
      await page.locator('[data-model-clear]:visible').first().click();
      await expect(page).toHaveURL(/makes=text$/);
    }
  });
}

test("models page pins the Advanced and Professional routes and follows the filters", async ({ page }) => {
  await page.goto("/models");
  const pinned = page.locator("[data-pinned-route]:visible");
  await expect(pinned).toHaveCount(2);
  await expect(pinned.first()).toHaveAttribute("data-model-id", "trustedrouter/advanced");
  await expect(page.locator("[data-pinned-head]:visible").first()).toHaveText("TrustedRouter routes");

  const advanced = page.locator('[data-pinned-route][data-model-id="trustedrouter/advanced"]');
  await advanced.locator("[data-route-toggle]").click();
  // The members follow the index every day (data/grade_members.json): four most
  // traded, plus at most one that gives a confidential route.
  const rows = advanced.locator(".models-routes-table tbody tr");
  const count = await rows.count();
  expect(count).toBeGreaterThanOrEqual(4);
  expect(count).toBeLessThanOrEqual(5);
  const member = await rows.first().getAttribute("data-route-member");
  expect(member).toBeTruthy();

  // A member model's id finds the route that uses it.
  await page.goto(`/models?q=${encodeURIComponent(member)}`);
  await expect(page.locator('[data-pinned-route][data-model-id="trustedrouter/advanced"]:visible')).toHaveCount(1);

  // A route answers with models of any origin, so Model origin and Open weights hide the routes.
  await page.goto("/models?origin=us");
  await expect(page.locator("[data-pinned-route]:visible")).toHaveCount(0);
  await expect(page.locator("[data-pinned-head]:visible")).toHaveCount(0);
  await page.goto("/models?makes=image");
  await expect(page.locator("[data-pinned-route]:visible")).toHaveCount(0);
});
