const { test, expect } = require('@playwright/test');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const root = path.resolve(__dirname, '../..');

// Render the real console shell, in the production NYTE theme, with the search
// data a workspace manager gets.
function shell() {
  return execFileSync(process.env.TEST_PYTHON || 'uv', [...(process.env.TEST_PYTHON ? [] : ['run', 'python']), '-c', `
from jinja2 import Environment, FileSystemLoader, ChoiceLoader, DictLoader
from trusted_router.console_search import console_search_payload
env=Environment(loader=ChoiceLoader([DictLoader({'console/_social_rewards.html':'','_favicon.html':''}),FileSystemLoader('src/trusted_router/templates')]))
env.globals['brand_theme']=lambda: 'nyte'
print(env.get_template('console/_layout.html').render(workspaces=[{'id':'0','name':'Clinic Notes'}], current_workspace_id='0', console_next_path='/console/api-keys', user_email='test@example.test', active='api-keys', page_title='API Keys', provider_mode=False, credits_available='$42.10', credits_empty=False, console_search=console_search_payload(can_manage=True, pool_enabled=False)))
`], { cwd: root, encoding: 'utf8' });
}

const catalog = [
  { id: 'trustedrouter/e2e', name: 'TrustedRouter E2E' },
  { id: 'openai/whisper-large-v3-turbo', name: 'Whisper Large v3 Turbo' },
  { id: 'qwen/qwen3.8-27b', name: 'Qwen3.8 27B' },
  { id: 'anthropic/claude-sonnet-5.5', name: 'Claude Sonnet 5.5' },
  { id: 'google/gemma-4-27b', name: 'Gemma 4 27B' },
  { id: 'nvidia/nemotron-5-super', name: 'Nemotron 5 Super' },
  { id: 'deepseek/deepseek-v4', name: 'DeepSeek V4' },
];
const keys = [
  { hash: 'abc123', name: 'prod e2ee transcription', label: 'sk-tr-v1-...7f3a', disabled: false, management: false },
  { hash: 'def456', name: 'staging chat', label: 'sk-tr-v1-...91c2', disabled: true, management: false },
];

async function open(page, width) {
  const html = shell();
  await page.route('http://console.test/**', route => {
    const url = new URL(route.request().url());
    if (url.pathname.startsWith('/static/')) {
      // Licensed fonts are absent from some checkouts; the search does not need them.
      const file = path.join(root, 'src/trusted_router', url.pathname);
      return fs.existsSync(file) ? route.fulfill({ path: file }) : route.fulfill({ status: 404, body: '' });
    }
    if (url.pathname === '/v1/models/picker') return route.fulfill({ json: { data: catalog } });
    if (url.pathname === '/v1/keys') return route.fulfill({ json: { data: keys } });
    return route.fulfill({ contentType: 'text/html', body: html });
  });
  await page.setViewportSize({ width, height: 844 });
  await page.goto('http://console.test/console/api-keys');
}

const group = (page, name) => page.locator('#model-search').getByRole('group', { name, exact: true });

test('empty search leads with models, then compact pages and actions', async ({ page }, testInfo) => {
  await open(page, 1280);
  const trigger = page.getByRole('button', { name: 'Search console, API keys, models and docs' });
  await expect(trigger).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath('console-header.png'), clip: { x: 0, y: 0, width: 1280, height: 120 } });
  await page.keyboard.press('ControlOrMeta+k');
  await expect(page.locator('#model-search')).toBeVisible();
  await expect(page.locator('#model-query')).toBeFocused();
  const groups = page.locator('#search-results > .search-group');
  await expect(groups.first()).toHaveAttribute('aria-label', 'Models');
  await expect(group(page, 'Models').getByRole('link')).toHaveCount(6);
  await expect(group(page, 'Models').getByRole('button', { name: 'Show all 7 models' })).toBeVisible();
  await expect(group(page, 'Pages').getByRole('link', { name: 'Verification' })).toBeVisible();
  await expect(group(page, 'Pages').getByRole('link', { name: /Create API key/ })).toContainText('Action');
  await expect(group(page, 'Docs')).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath('console-search-empty.png') });

  // "Show all" switches to the Models filter.
  await group(page, 'Models').getByRole('button', { name: 'Show all 7 models' }).click();
  await expect(page.getByRole('button', { name: 'Models', pressed: true })).toBeVisible();
  await expect(group(page, 'Models').getByRole('link')).toHaveCount(7);
  await expect(group(page, 'Pages')).toHaveCount(0);

  // The API keys and Docs chips list everything before any typing.
  await page.locator('.search-scopes').getByRole('button', { name: 'API keys', exact: true }).click();
  await expect(group(page, 'API keys').getByRole('link')).toHaveCount(2);
  await page.locator('.search-scopes').getByRole('button', { name: 'Docs', exact: true }).click();
  expect(await group(page, 'Docs').getByRole('link').count()).toBeGreaterThan(20);
});

test('typing ranks models first, a page title match first of all', async ({ page }, testInfo) => {
  await open(page, 1280);
  await page.keyboard.press('ControlOrMeta+k');
  await page.locator('#model-query').fill('e2e');
  await expect(page.locator('#search-results > .search-group').first()).toHaveAttribute('aria-label', 'Models');
  await expect(group(page, 'Models').getByRole('link')).toHaveCount(1);
  await expect(group(page, 'API keys').getByRole('link')).toHaveAttribute('href', '/console/api-keys#key-abc123');
  await page.screenshot({ path: testInfo.outputPath('console-search-e2e.png') });

  await page.locator('#model-query').fill('transcription');
  await page.keyboard.press('ArrowDown');
  await expect(group(page, 'API keys').getByRole('link').first()).toBeFocused();
  await page.keyboard.press('ArrowUp');
  await expect(page.locator('#model-query')).toBeFocused();

  await page.locator('#model-query').fill('credits');
  await expect(group(page, 'Best match').getByRole('link', { name: 'Credits' })).toBeVisible();
  await page.keyboard.press('Enter');
  await expect(page).toHaveURL(/\/console\/credits$/);
});

test('typing in a text field keeps Ctrl+K for the field', async ({ page }) => {
  await open(page, 1280);
  await page.evaluate(() => { const input = document.createElement('input'); input.id = 'field'; document.body.append(input); });
  await page.locator('#field').focus();
  await page.keyboard.press('ControlOrMeta+k');
  await expect(page.locator('#model-search')).toBeHidden();
});

test('phones open search from the Menu sidebar', async ({ page }, testInfo) => {
  await open(page, 390);
  await expect(page.locator('.console-topbar > .console-search')).toBeHidden();
  await page.screenshot({ path: testInfo.outputPath('console-header-phone.png'), clip: { x: 0, y: 0, width: 390, height: 120 } });
  await page.getByRole('button', { name: 'Menu', exact: true }).click();
  await page.getByRole('button', { name: 'Search', exact: true }).click();
  await page.locator('#model-query').fill('routing');
  await expect(page.locator('#model-search').getByRole('link', { name: 'Routing', exact: true })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath('console-search-phone.png') });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(2);
});
