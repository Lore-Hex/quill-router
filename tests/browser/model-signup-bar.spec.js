const { test, expect } = require("@playwright/test");

const PAGE = "/models/deepseek/deepseek-v4.1-flash";

for (const viewport of [{ width: 1280, height: 900 }, { width: 390, height: 844 }]) {
  test(`the signup bar shows only between the other Start building buttons at ${viewport.width}px`, async ({ page }) => {
    await page.setViewportSize(viewport);
    await page.goto(PAGE);
    const bar = page.locator("[data-md-bar]");
    const center = (selector, index = 0) => page.locator(selector).nth(index).evaluate(
      (element) => element.scrollIntoView({ block: "center", behavior: "instant" }),
    );
    await expect(bar).toBeHidden();
    // One jump past the hero, as an anchor link does.
    await center(".md-provider", 4);
    await expect(bar).toBeVisible();
    await center(".md-code .md-cta");
    await expect(bar).toBeHidden();
    await center(".md-closing");
    await expect(bar).toBeHidden();
    await center(".md-provider", 4);
    await bar.getByRole("button", { name: "Start building" }).click();
    await expect(page.locator("dialog[open]")).toBeVisible();
  });
}

test("the signup bar waits for keyboard focus to leave before it hides", async ({ page }) => {
  await page.goto(PAGE);
  const bar = page.locator("[data-md-bar]");
  const button = bar.getByRole("button", { name: "Start building" });
  await page.locator(".md-provider").nth(4).evaluate((element) => element.scrollIntoView({ block: "center", behavior: "instant" }));
  await expect(bar).toBeVisible();
  // A key press first, so the browser treats the focus as keyboard focus.
  await page.keyboard.press("Shift");
  await button.focus();
  await page.locator(".md-closing").evaluate((element) => element.scrollIntoView({ block: "center", behavior: "instant" }));
  await page.waitForTimeout(200);
  await expect(button).toBeFocused();
  await expect(bar).toBeVisible();
  await button.evaluate((element) => element.blur());
  await expect(bar).toBeHidden();
});

test("signed-in visitors never see the signup bar", async ({ page, context, baseURL }) => {
  await context.addCookies([{ name: "tr_signed_in", value: "1", url: baseURL }]);
  await page.goto(PAGE);
  await page.locator(".md-provider").nth(4).evaluate((element) => element.scrollIntoView({ behavior: "instant" }));
  await page.waitForTimeout(200);
  await expect(page.locator("[data-md-bar]")).toBeHidden();
});

for (const path of ["/uncensored-ai-models", "/abliterated-deepseek"]) {
  for (const viewport of [{ width: 1280, height: 900 }, { width: 390, height: 844 }]) {
    test(`${path} shows the bar only between its opening section and closing band at ${viewport.width}px`, async ({ page }) => {
      await page.setViewportSize(viewport);
      await page.goto(path);
      const bar = page.locator("[data-md-bar]");
      const scrollTo = (selector, block) => page.locator(selector).first().evaluate(
        (element, position) => element.scrollIntoView({ block: position, behavior: "instant" }), block,
      );
      await expect(page.locator(".page-header .btn")).toHaveCount(0);
      await expect(bar).toBeHidden();
      await scrollTo(".marketing-split", "end");
      await page.waitForTimeout(200);
      await expect(bar).toBeHidden();
      await scrollTo(".seo-evidence-table tbody tr:nth-of-type(3)", "center");
      await expect(bar).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBeLessThanOrEqual(0);
      await scrollTo(".compare-band .btn", "center");
      await expect(bar).toBeHidden();
      await scrollTo(".site-footer", "end");
      await page.waitForTimeout(200);
      await expect(bar).toBeHidden();
      await scrollTo(".seo-evidence-table tbody tr:nth-of-type(3)", "center");
      await bar.getByRole("button", { name: "Start building" }).click();
      await expect(page.locator("dialog[open]")).toBeVisible();
    });
  }
}

test("signed-in visitors see one console button on the guides until the closing band", async ({ page, context, baseURL }) => {
  await context.addCookies([{ name: "tr_signed_in", value: "1", url: baseURL }]);
  await page.goto("/uncensored-ai-models");
  await expect(page.locator(".trnav .signin")).toHaveText("Console");
  await expect(page.locator(".page-header .btn")).toHaveCount(0);
  await page.locator(".seo-evidence-table tbody tr").nth(2).evaluate((element) => element.scrollIntoView({ block: "center", behavior: "instant" }));
  await page.waitForTimeout(200);
  await expect(page.locator("[data-md-bar]")).toBeHidden();
});

test("signed-in visitors see one console button at the top of a model page", async ({ page, context, baseURL }) => {
  await page.goto(PAGE);
  await expect(page.locator(".md-hero").getByRole("button", { name: "Start building" })).toBeVisible();
  await context.addCookies([{ name: "tr_signed_in", value: "1", url: baseURL }]);
  await page.reload();
  await expect(page.locator(".trnav .signin")).toHaveText("Console");
  await expect(page.locator(".md-hero .md-actions")).toBeHidden();
});
