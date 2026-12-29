const { test, expect } = require("@playwright/test");

// The wide layout places a document beside its table of contents. A page
// without one keeps its title on top.
for (const path of ["/docs/byok", "/docs/claude-code", "/docs/provider-routing"]) {
  test(`${path} shows its title above the content on a wide screen`, async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(path);
    const title = await page.locator("h1").boundingBox();
    const content = await page.locator(".content-document").boundingBox();
    expect(title.y + title.height).toBeLessThanOrEqual(content.y);
  });
}
