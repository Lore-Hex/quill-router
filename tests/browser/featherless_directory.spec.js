const { test, expect } = require("@playwright/test");

test("Featherless directory is offline until the visitor requests one price", async ({ page }, testInfo) => {
  let id;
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
  id = await page.locator("[data-price]").evaluateAll(buttons =>
    buttons.map(b => b.dataset.price).sort((a, b) => b.length - a.length)[0]);
  await page.getByRole("searchbox", { name: "Publisher or model name" }).fill(id.toLowerCase());
  await page.locator(".fl-directory form button").click();
  // The same row is already on the first page. Wait for the search navigation.
  await page.waitForURL(url => url.searchParams.get("q") === id.toLowerCase());
  expect(requests).toEqual([]);
  const item = page.locator(".fl-directory li").filter({ has: page.getByText("featherless/" + id, { exact: true }) });
  await item.getByRole("button", { name: "Check price" }).click();
  await expect(item.locator(".fl-quote")).toContainText("$0.422 in / $0.844 out");
  expect(requests).toEqual([id]);
  await expect(item.locator("a")).toHaveAttribute("href", "/chat?model=featherless/" + id);
  for (const width of [1280, 375]) {
    await page.setViewportSize({ width, height: 820 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await page.screenshot({ path: testInfo.outputPath(`directory-${width}.png`) });
  }
  await item.locator("a").click();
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
