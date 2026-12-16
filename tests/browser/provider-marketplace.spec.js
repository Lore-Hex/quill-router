const { test, expect } = require("@playwright/test");

test("provider contact opens the support form on the provider category", async ({ page }) => {
  await page.goto("/providers/marketplace");
  const contacts = page.locator("a[data-provider-contact]");
  await expect(contacts).toHaveCount(5);
  // No mailbox, plain or encoded, is published on the page beyond the site's help
  // and security mailboxes and example placeholders. This reads the DOM after
  // every script has run, so an address a script decoded would show here.
  const html = await page.content();
  const allowed = new Set(["help@trustedrouter.com", "security@trustedrouter.com"]);
  for (const address of html.match(/[\w.+-]+@[\w-]+(?:\.[\w-]+)+/g) || []) {
    const lower = address.toLowerCase();
    expect(allowed.has(lower) || lower.endsWith(".example"), lower).toBe(true);
  }
  expect(html).not.toContain("atob(");
  for (const contact of await contacts.all()) {
    await expect(contact).toHaveAttribute("href", "/support?category=provider#support-inquiry");
  }
  await contacts.first().click();
  await expect(page).toHaveURL(/\/support\?category=provider#support-inquiry$/);
  await expect(page.locator('#support-inquiry select[name="category"]')).toHaveValue("provider");
});

test("approved providers can copy the private checklist and independent review prompt", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.goto("/providers/marketplace");
  await page.getByRole("link", { name: "Already approved?" }).click();
  await expect(page).toHaveURL(/#after-approval$/);
  for (const [panel, target, name] of [
    ["#after-approval details", "#provider-evidence-list", "Copy submission checklist"],
    ["#review-prompt", "#provider-review-prompt", "Copy review prompt"],
  ]) {
    await page.locator(panel + " summary").click();
    const expected = (await page.locator(target).textContent()).trim();
    await page.getByRole("button", { name }).click();
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(expected);
  }
});

test.describe("without JavaScript", () => {
  test.use({ javaScriptEnabled: false });
  test("provider contact leads to support", async ({ page }) => {
    await page.goto("/providers/marketplace");
    await page.getByRole("link", { name: "Contact provider operations" }).first().click();
    await expect(page).toHaveURL(/\/support\?category=provider#support-inquiry$/);
    await expect(page.locator("#support-inquiry")).toBeVisible();
  });
});

for (const width of [375, 768, 1440]) {
  test(`provider application and energy questions fit at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/providers/marketplace");

    const application = page.locator('[aria-label="Provider onboarding email template"] pre');
    await expect(application).toContainText("Inference powered by 100% renewable energy? Yes / Partly / No / Unknown:");
    await expect(application).toContainText("API key: DO NOT INCLUDE");
    expect(await application.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    for (const details of ["#after-approval details", "#review-prompt"]) {
      await page.locator(details + " summary").click();
      const text = page.locator(details + " pre");
      await expect(text).toBeVisible();
      expect(await text.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);

    const energy = page.getByRole("region", { name: "Is your inference powered by 100% renewable energy?" });
    await energy.scrollIntoViewIfNeeded();
    await expect(energy).toContainText("failover capacity");
    await expect(energy).toContainText("hourly versus annual matching");
    await expect(energy).toContainText("not independently verified certification");
    await page.screenshot({ path: testInfo.outputPath(`energy-${width}.png`) });
  });
}
