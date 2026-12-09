const { test, expect } = require('@playwright/test');

async function capture(page) {
  const sent = [];
  await page.route('**/analytics/events', async route => {
    const body = route.request().postDataJSON();
    if (body.event.startsWith('models.')) sent.push({body, headers: route.request().headers()});
    await route.fulfill({status: 204});
  });
  return sent;
}

// Sort and Privacy are dropdowns of radio options above the list.
async function choose(page, summary, option) {
  await page.locator(summary).click();
  await page.locator(option).check();
}

test('catalog events debounce search and preserve privacy without duplicate renders', async ({ page }) => {
  const sent = await capture(page);
  // These edits represent one burst. Slow browser workers must not accidentally
  // put them in two real debounce windows.
  await page.clock.install({time: new Date('2026-01-01T00:00:00Z')});
  await page.clock.pauseAt(new Date('2026-01-01T01:00:00Z'));
  await page.goto('/models?q=initial-query');
  await page.clock.runFor(600);
  expect(sent).toHaveLength(0); // restored URL state is not a new interaction
  const search = page.locator('[data-model-search]:visible');
  await search.fill('private-query-canary');
  await page.clock.runFor(250);
  await search.fill('private-query-canary-final');
  await page.clock.runFor(499);
  expect(sent).toHaveLength(0);
  await page.clock.runFor(1);
  await page.clock.resume();
  await expect.poll(() => sent.length).toBe(2);
  expect(sent.map(x => x.body)).toEqual([{event:'models.search_used'}, {event:'models.search_zero_results'}]);
  await search.blur();
  await choose(page, '[data-sort-summary]', '[data-sort-option][value="output"]');
  await expect.poll(() => sent.length).toBe(3);
  expect(sent[2].body).toEqual({event:'models.sort_changed',catalog:{sort:'output'}});
  await page.waitForTimeout(600);
  expect(sent).toHaveLength(3);
  for (const entry of sent) {
    expect(entry.headers.referer).toBeUndefined();
    expect(JSON.stringify(entry.body)).not.toContain('private-query');
  }
  await choose(page, '[data-privacy-summary]', '[data-privacy-option][value="zdr"]');
  await expect.poll(() => sent.length).toBe(4);
  expect(sent[3].body).toEqual({event:'models.filter_changed',catalog:{filter:'zdr'}});
});

test('comparison reopening and static/dynamic model/provider links each emit once', async ({ page }) => {
  const sent = await capture(page);
  await page.route('**/endpoints', route => route.fulfill({json:{data:[{
    provider:'openai',provider_name:'OpenAI',usage_type:'Credits',pricing:{prompt:'0.000001',completion:'0.000002'},
  }]}}));
  await page.goto('/models?q=glm-5.3-flash');
  const card = page.locator('[data-model-card][data-model-id="z-ai/glm-5.3-flash"]');
  const toggle = card.locator('[data-route-toggle]');
  await toggle.click();
  await expect(card.locator('.models-routes-table tbody tr')).toHaveCount(1);
  await toggle.click();
  await toggle.click();
  await expect.poll(() => sent.length).toBe(2);
  // Prevent navigation only after the real delegated listener runs.
  await page.evaluate(() => document.addEventListener('click', e => {
    if (e.target.closest('[data-model-card] a')) e.preventDefault();
  }));
  await card.locator('.models-routes-table tbody a[href^="/providers/"]').click();
  await card.locator('.models-name-title a').click();
  await card.locator('.models-routes-foot a').click();
  await expect.poll(() => sent.length).toBe(5);
  expect(sent.map(x => x.body.event)).toEqual([
    'models.comparison_expanded','models.comparison_expanded','models.provider_clicked',
    'models.model_clicked','models.model_clicked',
  ]);
  expect(sent[2].body.catalog).toEqual({model_id:'z-ai/glm-5.3-flash',provider_id:'openai'});
});

for (const signal of ['globalPrivacyControl', 'doNotTrack']) {
  test(`catalog respects ${signal}`, async ({ page }) => {
    await page.addInitScript(signal => Object.defineProperty(navigator, signal, {
      get: () => signal === 'globalPrivacyControl' ? true : '1',
    }), signal);
    const sent = await capture(page);
    await page.goto('/models');
    await page.locator('[data-model-search]:visible').fill('private-query-canary');
    await choose(page, '[data-sort-summary]', '[data-sort-option][value="name"]');
    await choose(page, '[data-privacy-summary]', '[data-privacy-option][value="zdr"]');
    await page.waitForTimeout(600);
    expect(sent).toHaveLength(0);
  });
}

test('failed telemetry leaves search and sorting usable', async ({ page }) => {
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/analytics/events', route => route.abort());
  await page.goto('/models');
  await page.locator('[data-model-search]:visible').fill('private-query-canary');
  await page.waitForTimeout(600);
  await expect(page.locator('[data-model-empty]')).toBeVisible();
  await page.locator('[data-model-search]:visible').fill('deepseek');
  await choose(page, '[data-sort-summary]', '[data-sort-option][value="name"]');
  await expect(page.locator('[data-model-empty]')).toBeHidden();
  expect(errors).toEqual([]);
});

test('clearing then quickly repeating a successful search counts a new search', async ({ page }) => {
  const sent = await capture(page);
  await page.goto('/models');
  const search = page.locator('[data-model-search]:visible');
  await search.fill('deepseek');
  await expect.poll(() => sent.length).toBe(1);
  // Clear and retype without giving the empty value its own debounce interval.
  await search.fill('');
  await search.fill('deepseek');
  await expect.poll(() => sent.length).toBe(2);
  expect(sent.map(x => x.body.event)).toEqual(['models.search_used', 'models.search_used']);
  await search.fill('  DEEPSEEK  ');
  await search.blur();
  await page.waitForTimeout(600);
  expect(sent).toHaveLength(2);
});

test('backgrounding flushes a pending search once even when pagehide follows', async ({ page }) => {
  const sent = await capture(page);
  await page.goto('/models');
  await page.evaluate(() => {
    const input = document.querySelector('[data-model-search]');
    input.value = 'private-query-canary';
    input.dispatchEvent(new Event('input'));
    Object.defineProperty(document, 'visibilityState', {configurable:true, get: () => 'hidden'});
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('pagehide'));
  });
  await expect.poll(() => sent.length).toBe(2);
  await page.waitForTimeout(600);
  expect(sent.map(x => x.body.event)).toEqual(['models.search_used', 'models.search_zero_results']);
});

test('middle clicks count once and context-menu clicks are ignored', async ({ page }) => {
  const sent = await capture(page);
  await page.goto('/models');
  const link = page.locator('[data-model-card] .models-name-title a').first();
  await link.dispatchEvent('auxclick', {button:2});
  await link.dispatchEvent('auxclick', {button:1});
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0].body.event).toBe('models.model_clicked');
});
