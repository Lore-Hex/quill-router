const { test, expect } = require("@playwright/test");
const { devices } = require("@playwright/test");
const { lifecycleNow } = require("./lifecycle_clock");

// The default project is Desktop Chrome. The same scenarios run again as an
// iPhone 13 (Chromium with the phone's viewport, touch and user agent).
const phone = { ...devices["iPhone 13"] };
delete phone.defaultBrowserType;

const scenarios = () => {

  test("homepage banner fits and links to the active promotion", async ({ page }, testInfo) => {
    await page.goto("/?utm_source=homepage-browser-test");
    // The route suspension takes effect before the advertised promotion ends.
    const suspended = lifecycleNow() >= Date.parse("2026-11-27T00:00:00Z");
    if (suspended) {
      // Between offers there is no strip: the header and footer carry the NY Token Exchange link.
      await expect(page.locator('.exchange-banner')).toHaveCount(0);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      return;
    }
    const banner = page.locator('[data-glm-offer-banner]');
    await expect(banner).toBeVisible();
    expect(await banner.boundingBox()).toMatchObject({x:0});
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.screenshot({path:testInfo.outputPath('offer-banner.png')});
    await expect(banner).toContainText("Ends Nov 27, 2026");
    await banner.click();
    await expect(page).toHaveURL(/\/models\/fortanix\/glm-5\.3-flash$/);
  });

  test("new homepage searches models and opens the existing sign-in dialog", async ({ page }, testInfo) => {
    await page.goto("/");
    await expect(page.getByRole("heading", { level: 1 })).toHaveText("Encrypt all your AI chats");
    const browse = page.getByRole("link", { name: "Browse all models", exact: true });
    await expect(browse).toHaveAttribute("href", "/models");
    await browse.scrollIntoViewIfNeeded();
    await page.screenshot({ path: testInfo.outputPath("browse-all-models.png") });
    await browse.click();
    await expect(page).toHaveURL(/\/models$/);
    await page.goBack();
    const search = page.locator(".trnav [data-open-search]");
    await search.click();
    const dialog = page.getByRole("dialog", { name: "Find a model" });
    await expect(dialog).toBeVisible();
    await expect(page.locator("#search-results a").first()).toBeVisible();
    await page.getByRole("searchbox").fill("qwen");
    await expect(page.locator("#search-results a").first()).toContainText(/qwen/i);
    await page.getByRole("searchbox").press("Escape");
    await expect(dialog).not.toBeVisible();
    await expect(search).toBeFocused();
    await page.locator("#top .hero .button-primary").click();
    const signin = page.locator("#signinModal");
    await expect(signin).toBeVisible();
    await expect(signin.getByRole("link", { name: "Continue with Google" })).toBeVisible();
    await expect(signin.getByRole("link", { name: "Continue with Google" })).toHaveAttribute("href", "/auth/google/login");
    await expect(signin.getByRole("link", { name: "Continue with GitHub" })).toBeVisible();
    await expect(signin.getByRole("link", { name: "Continue with GitHub" })).toHaveAttribute("href", "/auth/github/login");
    await expect(signin.getByRole("button", { name: "Continue with MetaMask" })).toBeVisible();
  });

  test("newest models scroll sideways inside their own row", async ({ page, isMobile }) => {
    const events = [];
    await page.route("**/analytics/events", (route) => {
      events.push(route.request().postDataJSON().event);
      return route.fulfill({ status: 204 });
    });
    // Arrow clicks then jump at once, so nothing here waits on an animation.
    await page.emulateMedia({ reducedMotion: "reduce" });
    // Half of visitors do not get the section; this link always shows it.
    await page.goto("/?show=newest-models");
    const section = page.locator("#newest-models");
    // Picks leave 60 days after listing. With none left there is no section, and
    // with three or four the row fits a desktop screen and has nothing to scroll.
    test.skip(await section.count() === 0, "no current picks");
    const row = section.locator(".trn-row");
    test.skip(await row.evaluate((el) => el.scrollWidth <= el.clientWidth), "every card fits");
    await row.scrollIntoViewIfNeeded();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    const copyTops = await section.locator("li p").evaluateAll((all) => all.map((el) => Math.round(el.getBoundingClientRect().top)));
    expect(new Set(copyTops).size, "copy starts at one height on every card").toBe(1);
    const next = section.getByRole("button", { name: "More models" });
    const previous = section.getByRole("button", { name: "Previous models" });
    if (isMobile) {
      await expect(next).toBeHidden();
      await row.evaluate((el) => el.scrollTo({ left: el.scrollWidth }));
    } else {
      await expect(previous).toHaveAttribute("aria-disabled", "true");
      await next.click();
      await expect.poll(() => row.evaluate((el) => el.scrollLeft)).toBeGreaterThan(0);
      // By keyboard to the end, with presses to spare: a dimmed arrow does nothing.
      for (let i = 0; i < 6; i += 1) await next.press("Enter");
      await expect(next).toHaveAttribute("aria-disabled", "true");
      await expect(next).toBeFocused();
      await expect(previous).toHaveAttribute("aria-disabled", "false");
    }
    await expect(section.locator("li").last()).toBeInViewport({ ratio: 0.9 });
    await expect.poll(() => events.filter((name) => name === "home.newest_models_scrolled").length).toBe(1);
    await section.locator("[data-newest-model]").last().click();
    await expect(page).toHaveURL(/\/models\//);
    expect(events).toContain("home.newest_model_opened");
  });

  test("skyline hero filters, describes and pauses its models", async ({ page, isMobile }, testInfo) => {
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.goto("/?show=skyline");
    await expect(page.getByRole("heading", { level: 1 })).toHaveText("Every AI model. Secure by design.");
    await expect(page.locator("#top .hero .button-primary")).toHaveText("Start building");
    // Phones get a shorter line under the headline.
    await expect(page.locator("#top .sky-phone")).toBeVisible({ visible: isMobile });
    await expect(page.locator("#top .sky-wide")).toBeVisible({ visible: !isMobile });
    await expect.poll(() => page.evaluate(() => window.__skyline?.running)).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.screenshot({ path: testInfo.outputPath("skyline.png") });

    // The card names the window under the pointer, at the level its blinds show.
    const card = page.locator(".sky-card");
    const target = await page.evaluate(() => {
      const w = window.__skyline.city.windows.find((each) => each.model.level === 3), box = document.getElementById("top").getBoundingClientRect();
      return { x: box.left + w.x + w.w / 2, y: box.top + w.y + w.h / 2, name: w.model.name, provider: w.model.rows[0].provider };
    });
    await page.evaluate((y) => scrollTo({ top: Math.max(0, y - innerHeight / 2), behavior: "instant" }), target.y);
    const y = target.y - await page.evaluate(() => scrollY);
    if (isMobile) await page.touchscreen.tap(target.x, y);
    else await page.mouse.move(target.x, y);
    await expect(card).toBeVisible();
    await expect(card.locator("b")).toHaveText(target.name);
    await expect(card.locator("div").first()).toContainText(`Trusted, ${target.provider}`);
    await page.keyboard.press("Escape");
    await expect(card).toBeHidden();

    // Filter to Trusted by keyboard, then go through what is left with the arrow keys.
    const trusted = page.locator(".sky-filter button").last();
    await trusted.focus();
    await page.keyboard.press("Enter");
    await expect(trusted).toHaveAttribute("aria-pressed", "true");
    await expect(page.locator("#sky-key")).toHaveText(/^Trusted: Confidential, from operators we reviewed/);
    await page.keyboard.press("Tab");
    await expect(page.locator("#skyline")).toBeFocused();
    for (const key of ["ArrowRight", "ArrowRight", "End"]) {
      await page.keyboard.press(key);
      await expect(page.locator(".sky-spoken")).toHaveText(/^.+\. Trusted, .+\$/);
    }

    await page.locator(".site-footer").scrollIntoViewIfNeeded();
    await expect.poll(() => page.evaluate(() => window.__skyline.running)).toBe(false);
    expect(errors).toEqual([]);
  });

  test("skyline hero stands still when the visitor asks for less motion", async ({ page }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/?show=skyline");
    await expect.poll(() => page.evaluate(() => window.__skyline?.city.windows.length)).toBeGreaterThan(20);
    expect(await page.evaluate(() => window.__skyline.running)).toBe(false);
  });

  test("responsive navigation and customer disclosure remain usable", async ({ page, isMobile }) => {
    await page.goto("/");
    const customer = page.locator(".customer-details");
    if (isMobile) {
      // Phones show the case study button only; the quote stays on wider screens.
      await expect(customer).toBeHidden();
      await expect(page.locator("#customers").getByRole("link", { name: "Read the case study" })).toBeVisible();
      await page.getByRole("button", { name: "Menu", exact: true }).click();
      await expect(page.locator("#homepage-nav")).toBeVisible();
      await page.getByRole("button", { name: "Menu", exact: true }).click();
      await expect(page.locator("#homepage-nav")).not.toBeVisible();
      await expect(page.locator(".trnav .signin")).toBeVisible();
      await expect(page.locator(".trnav .search span[aria-hidden='true']")).toHaveText("Search models", { useInnerText: true });
      await expect(page.locator(".trnav .search")).toHaveAccessibleName(/^Search the model catalog/);
      await page.locator(".trnav .search").click();
      await expect(page.getByRole("dialog", { name: "Find a model" })).toBeVisible();
      await page.getByRole("searchbox").press("Escape");
    } else {
      await expect(customer).toBeVisible();
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.getByRole("link", { name: "Back to top of page" }).click();
    await expect.poll(() => page.evaluate(() => scrollY)).toBe(0);
  });

  test("returning-user hint restores console labels without replacing authentication", async ({ page, context, baseURL }) => {
    await context.addCookies([{ name: "tr_signed_in", value: "1", url: baseURL }]);
    await page.goto("/");
    await expect(page.locator(".trnav .signin")).toHaveText("Console");
    await expect(page.locator("#top .hero .button-primary")).toHaveText("Get my API key");
    await expect(page.locator("#top .cta-note")).toBeHidden();
    await expect(page.locator("#top .hero .button-primary")).toHaveAttribute("href", "/console/api-keys");
    await expect(page.locator("#signinModal")).not.toBeVisible();
  });
};

scenarios();

test.describe("iPhone 13", () => {
  test.use(phone);
  scenarios();
});

test.describe("smallest phones", () => {
  test.use({ viewport: { width: 320, height: 700 } });
  test("header keeps Sign up and a short search label at 320px", async ({ page }) => {
    await page.goto("/");
    await expect(page.locator(".trnav .signin")).toBeVisible();
    await expect(page.locator(".trnav .search span[aria-hidden='true']")).toHaveText("Models", { useInnerText: true }); // capitalised by CSS, as on /models
    await expect(page.locator(".trnav .search")).toHaveAccessibleName(/^Search the model catalog/);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  });
});
