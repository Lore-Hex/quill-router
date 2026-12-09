const { expect, test } = require("@playwright/test");

for (const width of [1440, 1280, 881, 880, 601, 600, 390, 320]) {
  test(`header controls remain reachable after scrolling at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 844 });
    await page.route("**/v1/models/picker", route => route.fulfill({ json: { data: [] } }));
    for (const path of ["/", "/models", "/providers", "/pricing"]) {
      await page.goto(path);
      await page.evaluate(() => window.scrollTo(0, 900));
      await expect.poll(() => page.locator(".trnav").evaluate(el => el.getBoundingClientRect().top)).toBe(0);
      await page.evaluate(() => document.fonts.ready);
      const brandLink = page.locator(".trnav .brand");
      await expect(brandLink).toHaveCSS("font-weight", "600");
      await expect(brandLink).toHaveCSS("gap", "12px");
      await expect(page.locator(".trft .brand-link")).toHaveCSS("gap", "12px");
      const header = await page.locator(".trnav .tbar").boundingBox();
      const brand = await brandLink.boundingBox();
      const mark = page.locator(".trnav .brand-mark");
      await expect(mark).toHaveCSS("width", "27px");
      await expect(mark).toHaveCSS("height", "27px");
      expect(brand.y).toBeGreaterThanOrEqual(header.y);
      expect(brand.y + brand.height).toBeLessThanOrEqual(header.y + header.height);
      // On desktop /models searches beside its filters instead, so its header has no search box.
      const pageSearch = path === "/models" && width >= 1120;
      if (pageSearch) {
        await expect(page.locator(".trnav .search")).toBeHidden();
      } else {
        // Every other page, and /models on smaller screens, keeps the search box in the header row beside the brand.
        const search = await page.locator(".trnav .search").boundingBox();
        expect(search.x).toBeGreaterThan(brand.x + brand.width);
        expect(Math.abs(brand.y + brand.height / 2 - search.y - search.height / 2)).toBeLessThan(1);
      }
      await page.screenshot({ path: testInfo.outputPath(`${path.slice(1) || "homepage"}.png`) });
      // A real click also checks that other positioned controls do not intercept the CTA.
      await page.locator(".trnav .signin").click();
      await expect(page.locator("#signinModal")).toBeVisible();
      await page.keyboard.press("Escape");
      if (path === "/models") {
        const input = page.getByRole("searchbox", { name: "Search models" });
        await expect(input).toHaveAttribute("placeholder", pageSearch ? "Name, family or provider" : width <= 360 ? "Models" : "Search models");
        await input.fill("kimi");
        await expect(input).toBeFocused();
        await expect(page.locator("#model-search")).toHaveCount(0);
        await expect(page.locator("[data-model-result-count]")).not.toHaveText("0 results");
      } else {
        await page.locator(".trnav [data-open-search]").click();
        await page.locator("#model-query").fill("test model");
        await expect(page.locator("#model-query")).toBeFocused();
        await page.keyboard.press("Escape");
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1);
    }
  });

  test(`docs anchors and contents clear the header at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await page.goto("/docs");
    const target = page.locator("main h2[id]").last();
    await target.evaluate(el => el.scrollIntoView({ block: "start", behavior: "instant" }));
    const headerBottom = await page.locator(".trnav").evaluate(el => el.getBoundingClientRect().bottom);
    expect(await target.evaluate(el => el.getBoundingClientRect().top)).toBeGreaterThanOrEqual(headerBottom);
    // Check the pinned state before the rail reaches the end of its container.
    await page.evaluate(() => window.scrollTo(0, 900));
    const toc = page.getByRole("navigation", { name: "Table of contents" });
    if (width >= 1400) {
      await expect(toc).toBeVisible();
      expect(await toc.evaluate(el => el.getBoundingClientRect().top)).toBeGreaterThanOrEqual(headerBottom);
      await toc.locator('a[href^="#"]').first().click();
      await expect.poll(() => page.evaluate(() => {
        const target = document.getElementById(decodeURIComponent(location.hash.slice(1)));
        return target && target.getBoundingClientRect().top >= document.querySelector(".trnav").getBoundingClientRect().bottom;
      })).toBe(true);
    } else {
      await expect(toc.locator("summary")).toBeVisible();
      await toc.locator("summary").click();
    }
    const permalink = "#deidentification";
    const privacy = toc.getByRole("list", { name: "Privacy", exact: true });
    await privacy.getByRole("link", { name: "Deidentify", exact: true }).click();
    await expect(page).toHaveURL(/\/docs#deidentification$/);
    await page.reload();
    const heading = page.locator("#deidentification h2");
    await expect(heading.locator("a")).toHaveAttribute("href", permalink);
    await expect.poll(() => heading.evaluate(el => {
      const y = el.getBoundingClientRect().top;
      return y >= document.querySelector(".trnav").getBoundingClientRect().bottom && y < innerHeight;
    })).toBe(true);
  });
}

test.describe("docs without JavaScript", () => {
  test.use({ javaScriptEnabled: false, viewport: { width: 390, height: 844 } });
  test("the grouped contents opens the Deidentify section", async ({ page }) => {
    await page.goto("/docs");
    const nav = page.getByRole("navigation", { name: "Table of contents" });
    await nav.getByRole("link", { name: "Deidentify", exact: true }).click();
    await expect(page).toHaveURL(/\/docs#deidentification$/);
    await expect(page.locator("#deidentification h2")).toBeInViewport();
  });
});

for (const path of ["/", "/models"]) {
  test(`landscape menu stays within the viewport on ${path}`, async ({ page }) => {
    await page.setViewportSize({ width: 844, height: 320 });
    await page.goto(path);
    await page.evaluate(() => window.scrollTo(0, 900));
    await page.locator(".trnav .menu").click();
    const menu = page.locator(".trnav nav");
    expect(await menu.evaluate(el => el.getBoundingClientRect().bottom)).toBeLessThanOrEqual(320);
    const status = menu.getByRole("link", { name: "Status", exact: true });
    await status.scrollIntoViewIfNeeded();
    const box = await status.boundingBox();
    expect(box.y).toBeGreaterThanOrEqual(await page.locator(".trnav").evaluate(el => el.getBoundingClientRect().bottom));
    expect(box.y + box.height).toBeLessThanOrEqual(320);
    await status.click();
    await expect(page).toHaveURL(/\/status$/);
  });
}
