const { test, expect } = require("@playwright/test");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

const root = path.resolve(__dirname, "../..");
const staticRoot = path.resolve(root, "src/trusted_router/static");
const ORIGIN = "http://pool.test";

const fixtureEnv = {
  ...process.env,
  PYTHONPATH: "src",
  TR_ENVIRONMENT: "test",
  TR_STORAGE_BACKEND: "memory",
  TR_SENTRY_DSN: "",
};

const [fixtureCommand, fixtureArgs] = process.env.TEST_PYTHON
  ? [process.env.TEST_PYTHON, ["tests/browser/pool_fixture.py"]]
  : ["uv", ["run", "--no-sync", "python", "tests/browser/pool_fixture.py"]];

// The four Pool pages come from the real routes over the in-memory store and
// the fake exchange (see pool_fixture.py). The browser only replays them.
const fixture = JSON.parse(
  execFileSync(fixtureCommand, fixtureArgs, {
    cwd: root,
    encoding: "utf8",
    maxBuffer: 32 * 1024 * 1024,
    env: fixtureEnv,
  }),
);

const pageBodiesByPath = Object.fromEntries(
  Object.entries(fixture.paths).map(([name, pagePath]) => [pagePath, fixture.pages[name]]),
);

function resolveStaticFile(pathname) {
  const relative = pathname.slice("/static/".length);
  const candidate = path.resolve(staticRoot, relative);
  if (!candidate.startsWith(staticRoot + path.sep)) return null;
  if (!fs.existsSync(candidate) || !fs.statSync(candidate).isFile()) return null;
  return candidate;
}

async function installRoutes(page) {
  await page.route(`${ORIGIN}/**`, (route) => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.pathname.startsWith("/static/")) {
      const filePath = resolveStaticFile(url.pathname);
      if (filePath) return route.fulfill({ path: filePath });
      return route.fulfill({ status: 404, body: "" });
    }
    if (url.pathname === "/console/social-rewards") {
      return route.fulfill({
        status: 200,
        json: { enabled: false, eligible: false, dismissed: true, actions: [] },
      });
    }
    if (req.method() === "POST") {
      return route.fulfill({
        status: 200,
        contentType: "text/html; charset=utf-8",
        body: fixture.pages.offers,
      });
    }
    if (req.method() === "GET" && Object.hasOwn(pageBodiesByPath, url.pathname)) {
      return route.fulfill({
        status: 200,
        contentType: "text/html; charset=utf-8",
        body: pageBodiesByPath[url.pathname],
      });
    }
    return route.fulfill({ status: 404, body: "" });
  });
}

async function openPoolPage(page, pagePath, viewport) {
  await page.setViewportSize(viewport);
  await page.goto(`${ORIGIN}${pagePath}`);
  await page.evaluate(() => document.fonts.ready);
}

async function expectNoHorizontalOverflow(page, label) {
  await page.evaluate(() => document.fonts.ready);
  const dims = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  expect(
    dims.scrollWidth,
    `${label}: scrollWidth=${dims.scrollWidth} > innerWidth=${dims.innerWidth}`,
  ).toBeLessThanOrEqual(dims.innerWidth);
}

async function expectFillsTableFits(page, lastHeaderText, label) {
  await page.evaluate(() => document.fonts.ready);
  const fillsSection = page.locator("main section.panel").filter({
    has: page.locator("h2").getByText("Fills", { exact: true }),
  });
  const wrap = fillsSection.locator(".leaderboard-table-wrap");
  await expect(wrap).toHaveCount(1);
  const dims = await wrap.evaluate((el) => ({
    scrollWidth: el.scrollWidth,
    clientWidth: el.clientWidth,
  }));
  expect(
    dims.scrollWidth,
    `${label}: scrollWidth=${dims.scrollWidth} > clientWidth=${dims.clientWidth}`,
  ).toBeLessThanOrEqual(dims.clientWidth);

  const lastHeader = fillsSection.locator("thead th").last();
  await expect(lastHeader).toHaveText(lastHeaderText);
  await expect(lastHeader).toBeVisible();
  const headerInWrap = await wrap.evaluate((el) => {
    const th = el.querySelector("thead th:last-child");
    if (!th) return null;
    const wrapRect = el.getBoundingClientRect();
    const thRect = th.getBoundingClientRect();
    return {
      thLeft: thRect.left,
      thRight: thRect.right,
      wrapLeft: wrapRect.left,
      wrapRight: wrapRect.right,
    };
  });
  expect(headerInWrap).not.toBeNull();
  expect(headerInWrap.thLeft).toBeGreaterThanOrEqual(headerInWrap.wrapLeft - 1);
  expect(headerInWrap.thRight).toBeLessThanOrEqual(headerInWrap.wrapRight + 1);
}

function offerCard(page, model) {
  return page.locator("main article.panel").filter({
    has: page.locator("h3 code.mono").getByText(model, { exact: true }),
  });
}

test("provider offers page shows all states, exact buttons, and submits create and turn-on forms", async ({ page }) => {
  await installRoutes(page);
  await openPoolPage(page, fixture.paths.offers, { width: 1280, height: 900 });

  // Provider sidebar links.
  const sidebar = page.locator("aside.console-sidebar");
  await expect(sidebar.getByRole("link", { name: "Pool offers", exact: true })).toBeVisible();
  await expect(sidebar.getByRole("link", { name: "Pool offers", exact: true })).toHaveAttribute(
    "href",
    fixture.paths.offers,
  );
  await expect(sidebar.getByRole("link", { name: "Pool statement", exact: true })).toBeVisible();
  await expect(sidebar.getByRole("link", { name: "Pool statement", exact: true })).toHaveAttribute(
    "href",
    fixture.paths.statement,
  );

  // Each offer state shows its label and exact action buttons, plus Change price / Change capacity.
  const allActionButtons = ["Pause", "Turn on", "Turn back on", "Withdraw offer"];
  const cases = [
    {
      model: fixture.offers.on.model,
      state: "On",
      buttons: ["Pause", "Withdraw offer"],
    },
    {
      model: fixture.offers.off.model,
      state: "Off",
      buttons: ["Turn on", "Withdraw offer"],
    },
    {
      model: fixture.offers.off_errors.model,
      state: "Off: stopped after errors",
      buttons: ["Turn back on", "Withdraw offer"],
    },
    {
      model: fixture.offers.suspended.model,
      state: "Suspended",
      buttons: ["Withdraw offer"],
    },
  ];

  for (const item of cases) {
    const card = offerCard(page, item.model);
    await expect(card).toHaveCount(1);
    const pill = card.locator(".panel-head > .pill");
    await expect(pill).toBeVisible();
    await expect(pill).toHaveText(item.state);

    const actions = card.locator(".key-actions");
    await expect(actions.getByRole("button")).toHaveCount(item.buttons.length);
    for (const label of item.buttons) {
      await expect(actions.getByRole("button", { name: label, exact: true })).toBeVisible();
    }
    for (const forbidden of allActionButtons) {
      if (!item.buttons.includes(forbidden)) {
        await expect(card.getByRole("button", { name: forbidden, exact: true })).toHaveCount(0);
      }
    }

    for (const editorLabel of ["Change price", "Change capacity"]) {
      const details = card.locator("details", {
        has: page.locator("summary", { hasText: editorLabel }),
      });
      await expect(details.locator("summary")).toBeVisible();
      await details.locator("summary").click();
      await expect(
        details.locator("form").getByRole("button", { name: editorLabel, exact: true }),
      ).toBeVisible();
      await details.locator("summary").click();
    }
  }

  // Create form: "Show our name on results" is present and unchecked by default.
  const createForm = page.locator(`form[action="${fixture.paths.offers}"]`);
  const revealBox = createForm.getByRole("checkbox", {
    name: "Show our name on results",
    exact: true,
  });
  await expect(revealBox).toBeVisible();
  await expect(revealBox).not.toBeChecked();

  // Submitting create form unticked posts csrf_token, choice, limit_kind, limit, capacity, and no reveal_provider.
  await createForm.locator('select[name="choice"]').selectOption(fixture.create_choice);
  await createForm.locator('select[name="limit_kind"]').selectOption("percent");
  await createForm.locator('input[name="limit_percent"]').fill("85");
  await createForm.locator('input[name="max_concurrency"]').fill("24");
  const [untickedReq] = await Promise.all([
    page.waitForRequest(
      (req) => req.method() === "POST" && new URL(req.url()).pathname === fixture.paths.offers,
    ),
    page.waitForEvent("load"),
    createForm.getByRole("button", { name: "Create offer", exact: true }).click(),
  ]);
  await expect(page.locator("main h1")).toBeVisible();
  await expect(createForm).toBeVisible();
  const untickedBody = new URLSearchParams(untickedReq.postData() || "");
  expect(untickedBody.get("csrf_token")).toBe(fixture.csrf_token);
  expect(untickedBody.get("choice")).toBe(fixture.create_choice);
  expect(untickedBody.get("limit_kind")).toBe("percent");
  expect(untickedBody.get("limit_percent")).toBe("85");
  expect(untickedBody.get("max_concurrency")).toBe("24");
  expect(untickedBody.get("workspace_id")).toBe(fixture.workspace_id);
  expect(untickedBody.has("reveal_provider")).toBe(false);

  // Submitting create form with the box ticked includes reveal_provider.
  await expect(revealBox).not.toBeChecked();
  await createForm.locator('select[name="choice"]').selectOption(fixture.create_choice);
  await createForm.locator('select[name="limit_kind"]').selectOption("price");
  await createForm.locator('input[name="limit_price"]').fill("0.45");
  await createForm.locator('input[name="max_concurrency"]').fill("18");
  await revealBox.check();
  const [tickedReq] = await Promise.all([
    page.waitForRequest(
      (req) => req.method() === "POST" && new URL(req.url()).pathname === fixture.paths.offers,
    ),
    page.waitForEvent("load"),
    createForm.getByRole("button", { name: "Create offer", exact: true }).click(),
  ]);
  await expect(page.locator("main h1")).toBeVisible();
  await expect(createForm).toBeVisible();
  const tickedBody = new URLSearchParams(tickedReq.postData() || "");
  expect(tickedBody.get("csrf_token")).toBe(fixture.csrf_token);
  expect(tickedBody.get("choice")).toBe(fixture.create_choice);
  expect(tickedBody.get("limit_kind")).toBe("price");
  expect(tickedBody.get("limit_price")).toBe("0.45");
  expect(tickedBody.get("max_concurrency")).toBe("18");
  expect(tickedBody.get("workspace_id")).toBe(fixture.workspace_id);
  expect(tickedBody.get("reveal_provider")).toBe("yes");

  // Pressing "Turn on" posts to that offer's turn-on path with the CSRF token.
  const turnOnPath = `${fixture.paths.offers}/${fixture.offers.off.offer_id}/turn-on`;
  const offCard = offerCard(page, fixture.offers.off.model);
  await expect(offCard.getByRole("button", { name: "Turn on", exact: true })).toBeVisible();
  const [turnOnReq] = await Promise.all([
    page.waitForRequest(
      (req) => req.method() === "POST" && new URL(req.url()).pathname === turnOnPath,
    ),
    page.waitForEvent("load"),
    offCard.getByRole("button", { name: "Turn on", exact: true }).click(),
  ]);
  await expect(page.locator("main h1")).toBeVisible();
  const turnOnBody = new URLSearchParams(turnOnReq.postData() || "");
  expect(turnOnBody.get("csrf_token")).toBe(fixture.csrf_token);
});

test("provider statement and buyer Pool pages show sidebar links, orders, and unnamed fill", async ({ page }) => {
  await installRoutes(page);
  const sidebar = page.locator("aside.console-sidebar");

  // Provider statement page.
  await openPoolPage(page, fixture.paths.statement, { width: 1280, height: 900 });
  await expect(sidebar.getByRole("link", { name: "Pool offers", exact: true })).toBeVisible();
  await expect(sidebar.getByRole("link", { name: "Pool statement", exact: true })).toBeVisible();
  await expect(page.locator("main")).toContainText("Fills are listed under the day they settled (UTC).");
  await expect(page.locator("main")).toContainText("1,250,000");
  await expectFillsTableFits(page, "State", "statement fills @ 1280px");

  // Buyer order list page.
  await openPoolPage(page, fixture.paths.orders, { width: 1280, height: 900 });
  await expect(sidebar.getByRole("link", { name: "Pool", exact: true })).toBeVisible();
  await expect(sidebar.getByRole("link", { name: "Pool", exact: true })).toHaveAttribute(
    "href",
    fixture.paths.orders,
  );
  await expect(page.locator("main article.panel")).toHaveCount(5);
  for (const label of [
    "Waiting for a round",
    "Partly filled",
    "Filled",
    "Deadline passed",
    "Refused: your credits did not cover the hold",
  ]) {
    await expect(page.locator("main")).toContainText(label);
  }
  await expect(page.locator("main")).toContainText(fixture.long_order.order_id);

  // Buyer order detail page: named fill and unnamed fill ("Not named") with models.
  await openPoolPage(page, fixture.paths.order, { width: 1280, height: 900 });
  await expect(sidebar.getByRole("link", { name: "Pool", exact: true })).toBeVisible();
  await expect(page.locator("main")).toContainText(fixture.order.batch_id);

  const unnamedRow = page.locator("main table tbody tr", {
    has: page.locator("code.mono").getByText(fixture.order.unnamed_model, { exact: true }),
  });
  await expect(unnamedRow).toHaveCount(1);
  await expect(unnamedRow).toBeVisible();
  await expect(unnamedRow.locator("td").nth(1)).toContainText(fixture.order.unnamed_model);
  await expect(unnamedRow.locator("td").nth(2)).toHaveText("Not named");

  const namedRow = page.locator("main table tbody tr", {
    has: page.locator("code.mono").getByText(fixture.order.named_model, { exact: true }),
  });
  await expect(namedRow).toHaveCount(1);
  await expect(namedRow).toBeVisible();
  await expect(namedRow.locator("td").nth(1)).toContainText(fixture.order.named_model);
  await expect(namedRow.locator("td").nth(2)).toHaveText(fixture.order.named_provider);
  await expectFillsTableFits(page, "Charged", "order fills @ 1280px");

  // Buyer rejected order detail page with a 128-character unbroken id.
  await openPoolPage(page, fixture.paths.long_order, { width: 1280, height: 900 });
  await expect(sidebar.getByRole("link", { name: "Pool", exact: true })).toBeVisible();
  await expect(page.locator("main")).toContainText(fixture.long_order.order_id);
  await expect(page.locator("main")).toContainText("Refused: your credits did not cover the hold");
});

for (const viewport of [
  { width: 390, height: 844 },
  { width: 1280, height: 900 },
]) {
  test(`no Pool page scrolls horizontally at ${viewport.width}px`, async ({ page }) => {
    await installRoutes(page);
    for (const [name, pagePath] of Object.entries(fixture.paths)) {
      await openPoolPage(page, pagePath, viewport);
      await expectNoHorizontalOverflow(page, `${name} @ ${viewport.width}px`);
    }
  });
}
