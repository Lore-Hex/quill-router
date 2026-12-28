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
