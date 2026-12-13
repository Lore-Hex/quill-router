const { test, expect } = require("@playwright/test");

test("Featherless directory is offline until the visitor requests one price", async ({ page }, testInfo) => {
  const id = "HuggingFaceH4/zephyr-7b-beta";
  const requests = [];
  await page.route("**/v1/models?featherless=*", route => {
    requests.push(new URL(route.request().url()).searchParams.get("featherless"));
    return route.fulfill({ json: { data: [{
      id: "featherless/" + id, name: "Zephyr test chat",
      trustedrouter: { on_demand: true, endpoints: [{ provider: "featherless" }] },
      pricing: { prompt: "0.000000422", completion: "0.000000844" },
    }] } });
  });
  await page.goto("/providers/featherless/models");
  await expect(page.locator("[data-price]")).toHaveCount(100);
  await page.getByRole("searchbox", { name: "Publisher or model name" }).fill(id.toLowerCase());
  await page.locator(".fl-directory form button").click();
  await expect(page.locator("[data-price]")).toHaveCount(1);
  expect(requests).toEqual([]);
  await page.locator("[data-price]").click();
  await expect(page.locator(".fl-quote")).toContainText("$0.422 in / $0.844 out");
  expect(requests).toEqual([id]);
  await expect(page.locator(".fl-directory li a")).toHaveAttribute("href", "/chat?model=featherless/" + id);
  for (const width of [1280, 375]) {
    await page.setViewportSize({ width, height: 820 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await page.screenshot({ path: testInfo.outputPath(`directory-${width}.png`) });
  }
  await page.locator(".fl-directory li a").click();
  const pill = page.locator(".chat-model-pill").first();
  await expect(pill).toHaveAttribute("title", "featherless/" + id);
  await expect(pill).toContainText("Zephyr test chat");
  await pill.click();
  await expect(page.getByLabel("Provider", { exact: true })).toBeEnabled();
  expect(requests).toEqual([id, id]);
  await page.reload();
  await expect(pill).toContainText("Zephyr test chat");
  expect(requests).toEqual([id, id, id]);
});
