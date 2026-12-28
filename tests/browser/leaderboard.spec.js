const { test, expect } = require("@playwright/test");
const { execFileSync } = require("node:child_process");
const path = require("node:path");

const render = (...args) => execFileSync("uv", ["run", "--no-sync", "python", "tests/browser/leaderboard_fixture.py", ...args], {
  cwd: path.resolve(__dirname, "../.."), encoding: "utf8", maxBuffer: 4 * 1024 * 1024,
  env: { ...process.env, PYTHONPATH: "src", TR_ENVIRONMENT: "test", TR_STORAGE_BACKEND: "memory", TR_SENTRY_DSN: "" },
});
const html = render();
const comparison = JSON.parse(render("--comparisons"));

test.beforeEach(async ({ page }) => {
  await page.route(/\/leaderboard(?:\?.*)?$/, route => route.fulfill({ status: 200, contentType: "text/html", body: html }));
  for (const [name, body] of Object.entries(comparison)) {
    await page.route(new RegExp(`/fixture/${name}(?:\\?.*)?$`), route => route.fulfill({ status: 200, contentType: "text/html", body }));
  }
});

test("headers toggle across pages, persist on reload and keep missing values last", async ({ page }) => {
  await page.goto("/leaderboard?view=models&sort=completion");
  await expect(page.locator("[data-lb-sort]")).toHaveValue("uptime");
  const panel = page.locator("#lb-models");
  const visible = panel.locator("[data-lb-row]:visible");
  const header = panel.locator('th[data-lb-key="ttft"]');
  await page.getByRole("button", { name: "Next page" }).click();
  await header.getByRole("button").click();
  await expect(visible.first()).toContainText("model-00");
  await expect(header).toHaveAttribute("aria-sort", "ascending");
  await page.keyboard.press("Enter");
  await expect(visible.first()).toContainText("model-60");
  await expect(header).toHaveAttribute("aria-sort", "descending");
  await expect(page.locator("[data-lb-sort]")).toHaveValue("ttft");
  await expect(page.locator('[data-lb-window]').last()).toHaveAttribute("href", /dir=desc/);
  await page.reload();
  await expect(visible.first()).toContainText("model-60");
  await page.getByRole("button", { name: "Next page" }).click();
  await page.getByRole("button", { name: "Next page" }).click();
  await expect(visible.last()).toContainText("needs-configuration");
  await panel.getByRole("button", { name: "Model / provider" }).click();
  await expect(visible.first()).toContainText("model-00");
  await panel.getByRole("button", { name: "Speed percentile" }).click();
  await page.getByRole("tab", { name: "Providers", exact: true }).click();
  await expect(page.locator("[data-lb-sort]")).toHaveValue("rank");
});

for (const width of [390, 1440]) {
  test(`comparison headers sort raw measurements at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 920 });
    await page.goto("/fixture/model");
    const table = page.locator("[data-lb-comparison] table");
    const rows = table.locator("tbody tr");
    await expect(rows.first()).toContainText("wafer");
    await table.getByRole("button", { name: "Effective throughput" }).click();
    await expect(rows.first()).toContainText("lyceum");
    await expect(rows.last()).toContainText("pearl");
    await page.reload();
    await expect(rows.first()).toContainText("lyceum");
    await table.getByRole("button", { name: "p95 TTFT" }).click();
    await expect(rows.first()).toContainText("wafer");
    await table.getByRole("button", { name: /Time to complete response/ }).click();
    await expect(rows.first()).toContainText("lyceum");
    expect(await table.evaluate(t => t.parentElement.scrollWidth <= t.parentElement.clientWidth)).toBe(true);
    await page.locator("[data-lb-comparison]").screenshot({ path: `/tmp/tr-speed-model-${width}.png` });
    for (const kind of ["provider", "detail"]) {
      await page.goto("/fixture/" + kind);
      await table.getByRole("button", { name: "Speed percentile" }).click();
      await expect(rows.first()).toContainText("P100");
      await expect(rows.last()).toContainText("glm-5.3");
      await table.getByRole("button", { name: "Speed percentile" }).click();
      await expect(rows.first()).toContainText("P0");
      await expect(rows.last()).toContainText("glm-5.3");
      expect(await table.evaluate(t => t.parentElement.scrollWidth <= t.parentElement.clientWidth)).toBe(true);
      await page.locator("[data-lb-comparison]").screenshot({ path: `/tmp/tr-speed-${kind}-${width}.png` });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    }
  });
}

for (const width of [390, 1440]) {
  test("rank follows the metric and survives filtering and reversing at " + width, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/leaderboard?view=models&sort=throughput");
    const rows = page.locator("#lb-models [data-lb-row]:visible");
    await expect(rows.first()).toContainText("model-59");
    await expect(rows.first().locator(".lb-rank")).toBeVisible();
    await expect(rows.first().locator(".lb-rank")).toHaveText("1");
    await page.getByRole("button", { name: "Next page" }).click();
    await expect(rows.first().locator(".lb-rank")).toHaveText("26");
    await page.locator("[data-lb-search]").fill("model-00");
    await expect(rows.first().locator(".lb-rank")).toHaveText("60");
    await page.getByRole("button", { name: "Sort ascending" }).click();
    await expect(rows.first().locator(".lb-rank")).toHaveText("60");
    await expect(page.locator("[data-lb-window]").first()).toHaveAttribute("aria-current", "page");
    await expect(page.getByRole("link", { name: "24 hours", exact: true })).toHaveAttribute("href", /window=24h/);
    await page.locator("[data-lb-sort]").selectOption("ttft");
    await expect(rows.first().locator(".lb-rank")).toHaveText("1");
    await page.locator("[data-lb-search]").fill("model-60");
    await page.locator("[data-lb-sort]").selectOption("throughput");
    await expect(rows.first().locator(".lb-rank")).toHaveText("—");
    await expect(rows.first().locator("[data-lb-limited]")).toBeVisible();
  });
}

test("phone users can reverse the selected sort without a table header", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 850 });
  await page.goto("/leaderboard?view=models&sort=ttft");
  await page.getByRole("button", { name: "Sort descending" }).click();
  await expect(page.locator("#lb-models [data-lb-row]:visible").first()).toContainText("model-60");
});

test("provider/model tabs, search, evidence, paging and URL persistence", async ({ page }) => {
  await page.goto("/leaderboard");
  await expect(page.getByRole("tab", { name: "Providers", exact: true })).toHaveAttribute("aria-selected", "true");
  await page.getByRole("tab", { name: "Models", exact: true }).click();
  await expect(page.locator("[data-lb-count]")).toHaveText("1-25 of 62 models");
  await expect(page.locator("#lb-models [data-lb-row]:visible")).toHaveCount(25);
  await page.getByRole("button", { name: "Next page" }).click();
  await expect(page.locator("[data-lb-count]")).toHaveText("26-50 of 62 models");
  await page.locator("[data-lb-provider]").selectOption("mistral");
  await page.getByRole("searchbox", { name: "Filter leaderboard" }).fill("model-0");
  await expect(page.locator("#lb-models [data-lb-row]:visible")).toHaveCount(3);
  await page.reload();
  await expect(page.getByRole("searchbox", { name: "Filter leaderboard" })).toHaveValue("model-0");
  await expect(page.locator("#lb-models [data-lb-row]:visible")).toHaveCount(3);
  await page.getByRole("searchbox", { name: "Filter leaderboard" }).fill("");
  await page.locator("[data-lb-evidence]").selectOption("config");
  await expect(page.locator("#lb-models [data-lb-row]:visible")).toHaveCount(1);
  await expect(page.locator("#lb-models [data-lb-row]:visible")).toContainText("needs-configuration");
  await page.locator("#lb-models [data-lb-row]:visible summary").click();
  await expect(page.locator("#lb-models [data-lb-row]:visible dl")).toContainText("probe_config_error: 1");
  await expect(page.getByRole("link", { name: "7-day evidence", exact: true })).toHaveAttribute("href", /window=7d/);
  await expect(page.getByRole("link", { name: "7-day evidence", exact: true })).toHaveAttribute("href", /evidence=config/);
});

test("numeric sorting keeps absent measurements last and filters unranked routes", async ({ page }) => {
  await page.goto("/leaderboard?view=models&sort=ttft");
  await expect(page.locator("#lb-models [data-lb-row]:visible").first()).toContainText("model-00");
  await page.locator("[data-lb-evidence]").selectOption("qualified");
  await expect(page.locator("[data-lb-count]")).toHaveText("1-25 of 60 models");
  await page.locator("[data-lb-evidence]").selectOption("warming");
  await expect(page.locator("[data-lb-evidence] option:checked")).toHaveText("Limited evidence");
  await expect(page.locator("#lb-models [data-lb-row]:visible .lb-badge").first()).toHaveAttribute("title", /does not disable routing/);
  await expect(page.locator("#lb-models [data-lb-row]:visible").first()).toContainText("model-60");
  await expect(page.locator("#lb-models [data-lb-row]:visible").last()).toContainText("needs-configuration");
  await page.getByRole("searchbox", { name: "Filter leaderboard" }).fill("no-such-model");
  await expect(page.locator("#lb-models [data-lb-empty]")).toBeVisible();
  await expect(page.getByRole("button", { name: "Next page" })).toBeDisabled();
  await page.getByRole("tab", { name: "Models", exact: true }).focus();
  await page.keyboard.press("ArrowLeft");
  await expect(page.getByRole("tab", { name: "Providers", exact: true })).toBeFocused();
});

for (const width of [390, 1280]) {
  test(`fits ${width}px with details and no document overflow`, async ({ page }) => {
    await page.setViewportSize({ width, height: 950 });
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.goto("/leaderboard?view=models");
    await page.locator("#lb-models [data-lb-row]:visible summary").first().click();
    await expect(page.locator("#lb-models details[open] dl")).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await expect.poll(() => page.locator("#lb-models img").first().evaluate(
      img => img.complete && img.naturalWidth > 0,
    )).toBe(true);
    expect(errors).toEqual([]);
    await page.screenshot({ path: `/tmp/tr-leaderboard-improved-${width}.png`, fullPage: false });
  });
}

test("all evidence remains readable without JavaScript", async ({ browser }) => {
  const context = await browser.newContext({ javaScriptEnabled: false });
  const page = await context.newPage();
  await page.route(/\/leaderboard$/, route => route.fulfill({ status: 200, contentType: "text/html", body: html }));
  await page.goto("http://127.0.0.1:18081/leaderboard");
  await expect(page.locator("#lb-models [data-lb-row]")).toHaveCount(62);
  await expect(page.locator("#lb-providers")).toBeVisible();
  await expect(page.locator("#lb-models")).toBeVisible();
  await context.close();
});
