const { expect, test } = require("@playwright/test");

// Each test has a page of its own and changes nothing on the server, so CI's
// shards may divide them.
test.describe.configure({ mode: "parallel" });

for (const width of [1440, 1280, 1201, 1200, 1199, 1024, 1000, 999, 881, 880, 768, 767, 601, 600, 390, 320]) {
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
      const search = await page.locator(".trnav .search").boundingBox();
      // The lockup is one line: the mark and name, with "from NY Token Exchange" beside the
      // name from 768px up (the nav links fold into the menu below 1200px to make room).
      // Below 768px the byline is in the menu instead; the footer carries it at every width.
      const lockup = await page.locator(".trnav .brand-lockup").boundingBox();
      const byline = page.locator(".trnav .brand-parent");
      if (width >= 768) {
        await expect(byline).toBeVisible();
        await expect(byline).toHaveAccessibleName("from NY Token Exchange (opens nytokenexchange.com in a new tab)");
        const bylineBox = await byline.boundingBox();
        expect(bylineBox.x).toBeGreaterThan(brand.x + brand.width);
        expect(bylineBox.y).toBeGreaterThan(brand.y);
        expect(bylineBox.y + bylineBox.height).toBeLessThan(brand.y + brand.height);
        // The search box keeps a usable width beside the byline.
        expect(search.width).toBeGreaterThanOrEqual(160);
      } else {
        await expect(byline).toBeHidden();
      }
      // The mark sits on the row's centre line, like the search box and buttons.
      const markBox = await mark.boundingBox();
      expect(Math.abs(markBox.y + markBox.height / 2 - header.y - header.height / 2)).toBeLessThan(1.5);
      expect(lockup.y).toBeGreaterThanOrEqual(header.y);
      expect(lockup.y + lockup.height).toBeLessThanOrEqual(header.y + header.height);
      // Every page, /models included, keeps the search box in the header row beside the brand.
      expect(search.x).toBeGreaterThan(lockup.x + lockup.width);
      expect(Math.abs(lockup.y + lockup.height / 2 - search.y - search.height / 2)).toBeLessThan(1);
      await page.screenshot({ path: testInfo.outputPath(`${path.slice(1) || "homepage"}.png`) });
      // A real click also checks that other positioned controls do not intercept the CTA.
      await page.locator(".trnav .signin").click();
      await expect(page.locator("#signinModal")).toBeVisible();
      await page.keyboard.press("Escape");
      if (path === "/models") {
        const input = page.locator(".trnav").getByRole("searchbox", { name: "Search models" });
        await expect(input).toHaveAttribute("placeholder", width <= 360 ? "Models" : "Search models");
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

for (const width of [600, 390, 320]) {
  test(`menu links to NY Token Exchange where the header byline is hidden at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await page.goto("/");
    const menuByline = page.locator("#homepage-nav .nav-parent");
    await expect(menuByline).toBeHidden();
    await page.locator(".trnav .menu").click();
    await expect(menuByline).toBeVisible();
    await expect(menuByline).toHaveAccessibleName("from NY Token Exchange (opens nytokenexchange.com in a new tab)");
    await expect(menuByline).toHaveAttribute("href", /utm_content=menu-byline/);
    await expect(menuByline).toHaveAttribute("target", "_blank");
  });
}

for (const width of [1440, 1280, 1200, 1024, 1000]) {
  test(`header pairs an outlined Sign in with Sign up at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    for (const path of ["/", "/models", "/pricing"]) {
      await page.goto(path);
      const signIn = page.locator(".trnav .signin-alt");
      const signUp = page.locator(".trnav .signin");
      await expect(signIn).toHaveText("Sign in");
      await expect(signUp).toHaveText("Sign up");
      const [inBox, upBox] = [await signIn.boundingBox(), await signUp.boundingBox()];
      expect(Math.abs(inBox.width - upBox.width)).toBeLessThan(1);
      expect(Math.abs(inBox.height - upBox.height)).toBeLessThan(1);
      expect(Math.abs(upBox.x - inBox.x - inBox.width - 10)).toBeLessThan(1);
      expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBe(0);
    }
    await page.locator(".trnav .signin-alt").click();
    await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
  });
}

for (const width of [999, 880, 390]) {
  test(`menu opens with Sign in first at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await page.goto("/");
    await expect(page.locator(".trnav .signin-alt")).toBeHidden();
    await page.locator(".trnav .menu").click();
    const first = page.locator("#homepage-nav > *").first();
    await expect(first).toHaveText("Sign in");
    await first.click();
    await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
    await expect(page.locator("#homepage-nav")).toBeHidden();
    // Closing the dialog returns focus to the menu button, since the item is hidden again.
    await page.keyboard.press("Escape");
    await expect(page.locator(".trnav .menu")).toBeFocused();
  });
}

test("signed-in visitors get one Console link and no Sign in controls", async ({ context, page, baseURL }) => {
  await context.addCookies([{ name: "tr_signed_in", value: "1", url: baseURL }]);
  // Hidden by the stylesheet before any script runs, so the buttons never flash.
  await page.route("**/static/dashboard.js*", route => route.abort());
  await page.goto("/pricing");
  await expect(page.locator("html")).toHaveClass(/signed-in/);
  await expect(page.locator(".trnav .signin-alt")).toBeHidden();
  await page.unroute("**/static/dashboard.js*");
  await page.goto("/");
  await expect(page.locator(".trnav [data-header-signin]")).toHaveCount(0);
  await expect(page.locator(".trnav .signin")).toHaveText("Console");
});

for (const width of [767, 601]) {
  test(`menu carries the NY Token Exchange byline at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await page.goto("/");
    await page.locator(".trnav .menu").click();
    await expect(page.locator("#homepage-nav")).toBeVisible();
    await expect(page.locator("#homepage-nav .nav-parent")).toBeVisible();
    await expect(page.locator(".trnav .brand-parent")).toBeHidden();
  });
}

for (const width of [1199, 1000, 999, 768]) {
  test(`menu does not repeat the header byline at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await page.goto("/");
    await page.locator(".trnav .menu").click();
    await expect(page.locator("#homepage-nav")).toBeVisible();
    await expect(page.locator("#homepage-nav .nav-parent")).toBeHidden();
    await expect(page.locator(".trnav .brand-parent")).toBeVisible();
    // From 1000px Sign in is in the bar, so the menu does not repeat it.
    await expect(page.locator("#homepage-nav .nav-signin")).toBeVisible({ visible: width < 1000 });
  });
}

test("footer byline names the new tab without an arrow", async ({ page }) => {
  await page.goto("/pricing");
  const footerByline = page.locator(".trft .brand-parent");
  await expect(footerByline).toHaveAccessibleName("from NY Token Exchange (opens nytokenexchange.com in a new tab)");
  await expect(page.locator(".brand-parent-out")).toHaveCount(0);
});
