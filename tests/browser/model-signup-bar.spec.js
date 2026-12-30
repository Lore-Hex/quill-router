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

for (const { path, body, last } of [
  { path: PAGE, body: ".md-provider:nth-of-type(9)", last: ".md-closing" },
  { path: "/uncensored-ai-models", body: ".seo-evidence-table tbody tr:nth-of-type(3)", last: ".compare-band" },
]) {
  for (const viewport of [{ width: 1280, height: 900 }, { width: 390, height: 844 }]) {
    test(`signed-in visitors get the bar on ${path} at ${viewport.width}px, and only Console at the top`, async ({ page, context, baseURL }) => {
      await context.addCookies([{ name: "tr_signed_in", value: "1", url: baseURL }]);
      await page.setViewportSize(viewport);
      await page.goto(path);
      const bar = page.locator("[data-md-bar]");
      await expect(page.locator(".trnav .signin")).toBeVisible();
      await expect(page.locator(".trnav .signin")).toHaveText("Console");
      await page.waitForTimeout(200);
      await expect(bar).toBeHidden();
      for (const button of await page.locator("main > section").first().locator("a[href='/console/api-keys']").all()) {
        await expect(button).toBeHidden();
      }
      await page.locator(body).first().evaluate((element) => element.scrollIntoView({ block: "center", behavior: "instant" }));
      await expect(bar).toBeVisible();
      await expect(bar.getByRole("link", { name: "Start building" })).toHaveAttribute("href", "/console/api-keys");
      const closing = page.locator(last).getByRole("link", { name: "Start building" });
      await closing.evaluate((element) => element.scrollIntoView({ block: "center", behavior: "instant" }));
      await expect(closing).toBeVisible();
      await expect(bar).toBeHidden();
    });
  }
}

test("the bar gives way to the code example's button for signed-in visitors too", async ({ page, context, baseURL }) => {
  await context.addCookies([{ name: "tr_signed_in", value: "1", url: baseURL }]);
  await page.goto(PAGE);
  const center = (selector) => page.locator(selector).first().evaluate(
    (element) => element.scrollIntoView({ block: "center", behavior: "instant" }),
  );
  await center(".md-provider:nth-of-type(9)");
  await expect(page.locator("[data-md-bar]")).toBeVisible();
  await center(".md-code a.md-cta");
  await expect(page.locator("[data-md-bar]")).toBeHidden();
});

test("signed-out visitors keep the button at the top of a model page", async ({ page }) => {
  await page.goto(PAGE);
  await expect(page.locator(".md-hero").getByRole("button", { name: "Start building" })).toBeVisible();
  await expect(page.locator("[data-md-bar]")).toBeHidden();
});

// Signed out, a bar click carries the name model_bar. Signed in, it is a plain
// link to the console, so the two never mix in the signup numbers.
for (const { path, body } of [
  { path: PAGE, body: ".md-provider:nth-of-type(9)" },
  { path: "/uncensored-ai-models", body: ".seo-evidence-table tbody tr:nth-of-type(3)" },
]) {
  for (const signedIn of [false, true]) {
    test(`a ${signedIn ? "signed-in" : "signed-out"} bar click on ${path} is recorded`, async ({ page, context, baseURL }) => {
      if (signedIn) await context.addCookies([{ name: "tr_signed_in", value: "1", url: baseURL }]);
      const clicks = [];
      await page.route("**/analytics/events", (route) => {
        const sent = route.request().postDataJSON();
        if (sent.event === "page.clicked") clicks.push(sent.click);
        return route.fulfill({ status: 204 });
      });
      await page.route("**/console/api-keys", (route) => route.fulfill({ status: 200, contentType: "text/html", body: "" }));
      await page.goto(path);
      await page.locator(body).first().evaluate((element) => element.scrollIntoView({ block: "center", behavior: "instant" }));
      await page.locator("[data-md-bar]").getByText("Start building").click();
      await expect.poll(() => clicks).toEqual([signedIn
        ? { section: "body", kind: "link", destination_path: "/console/api-keys" }
        : { section: "body", kind: "sign_in", element: "model_bar" }]);
    });
  }
}
