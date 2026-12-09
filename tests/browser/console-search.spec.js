const { test, expect } = require('@playwright/test');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const root = path.resolve(__dirname, '../..');

// Render the real console shell with the search data a workspace manager gets.
function shell() {
  return execFileSync(process.env.TEST_PYTHON || 'uv', [...(process.env.TEST_PYTHON ? [] : ['run', 'python']), '-c', `
from jinja2 import Environment, FileSystemLoader, ChoiceLoader, DictLoader
from trusted_router.console_search import console_search_payload
env=Environment(loader=ChoiceLoader([DictLoader({'console/_social_rewards.html':'','_favicon.html':''}),FileSystemLoader('src/trusted_router/templates')]))
print(env.get_template('console/_layout.html').render(workspaces=[{'id':'0','name':'Clinic Notes'}], current_workspace_id='0', console_next_path='/console/api-keys', user_email='test@example.test', active='api-keys', page_title='API Keys', provider_mode=False, credits_available='$42.10', credits_empty=False, console_search=console_search_payload(can_manage=True, pool_enabled=False)))
`], { cwd: root, encoding: 'utf8' });
}

const catalog = [
  { id: 'trustedrouter/e2e', name: 'TrustedRouter E2E' },
  { id: 'openai/whisper-large-v3-turbo', name: 'Whisper Large v3 Turbo' },
  { id: 'qwen/qwen3.8-27b', name: 'Qwen3.8 27B' },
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

test('Cmd+K opens console search with pages first, then keys, models and docs', async ({ page }, testInfo) => {
  await open(page, 1280);
  const trigger = page.getByRole('button', { name: 'Search console, API keys, models and docs' });
  await expect(trigger).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath('console-header.png'), clip: { x: 0, y: 0, width: 1280, height: 120 } });
  await page.keyboard.press('ControlOrMeta+k');
  const dialog = page.locator('#model-search');
  await expect(dialog).toBeVisible();
  await expect(page.locator('#model-query')).toBeFocused();
  // Empty query: console pages and actions only.
  await expect(dialog.getByRole('group', { name: 'Console' }).getByRole('link', { name: 'Routing' })).toBeVisible();
  await expect(dialog.getByRole('group', { name: 'Actions' }).getByRole('link', { name: 'Create API key' })).toBeVisible();
  await expect(dialog.getByRole('group', { name: 'Docs' })).toHaveCount(0);
  // The empty-query page list is complete, not capped.
  await expect(dialog.getByRole('group', { name: 'Console' }).getByRole('link', { name: 'Verification' })).toBeVisible();

  await page.locator('#model-query').fill('e2e');
  const keyGroup = dialog.getByRole('group', { name: 'API keys' });
  await expect(keyGroup.getByRole('link')).toHaveCount(1);
  await expect(keyGroup.getByRole('link')).toHaveAttribute('href', '/console/api-keys#key-abc123');
  await expect(dialog.getByRole('group', { name: 'Models' }).getByRole('link')).toHaveCount(1);
  await page.screenshot({ path: testInfo.outputPath('console-search.png') });

  await page.locator('#model-query').fill('transcription');
  await page.keyboard.press('ArrowDown');
  await expect(keyGroup.getByRole('link').first()).toBeFocused();
  await page.keyboard.press('ArrowUp');
  await expect(page.locator('#model-query')).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page).toHaveURL(/#key-abc123$/);
  await expect(dialog).toBeHidden();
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
