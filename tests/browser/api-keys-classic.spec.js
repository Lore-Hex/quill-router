const { test, expect } = require('@playwright/test');
const { execFileSync } = require('node:child_process');
const path = require('node:path');
const root = path.resolve(__dirname, '../..');
const secret = 'sk-tr-demo-not-a-real-key';
function fixture(reveal = false, empty = false, management = false, member = false) {
  return execFileSync(process.env.TEST_PYTHON || path.join(root, '.venv/bin/python'), ['-c', `
from jinja2 import Environment, FileSystemLoader
env = Environment(loader=FileSystemLoader('src/trusted_router/templates'))
key=dict(name='Production',label='sk-tr-v1-...demo',hash='demo',disabled=False,limit_input='',limit_display='none',usage_display='$1.25',windows=[dict(name=w,input='',limit_display=None) for w in ['daily','weekly','monthly']])
key['management'] = ${management ? 'True' : 'False'}
print(env.get_template('console/api_keys.html').render(user={'id':'test-user'},user_email='preview@example.test',workspaces=[dict(id='preview',name='Personal Workspace')],current_workspace=dict(id='preview',name='Personal Workspace'),current_workspace_id='preview',page_title='API Keys',page_subtitle='Long-lived keys for your applications.',active='api-keys',keys=[] if ${empty ? 'True' : 'False'} else [key],created_key='${secret}' if ${reveal ? 'True' : 'False'} else None,can_manage=${member ? 'False' : 'True'},created_management_key=${management && reveal ? 'True' : 'False'},management_key_token='fixture-not-a-real-token',suggested=dict(daily=20,weekly=100,monthly=200)))
`], { cwd: root, encoding: 'utf8' });
}
async function load(page, reveal = false, empty = false, management = false, member = false) {
  const html = fixture(reveal, empty, management, member);
  await page.addInitScript(() => Object.defineProperty(navigator, 'clipboard', {value: {writeText: async value => {window.copied = value;}}}));
  await page.route('https://keys.test/**', route => {
    const url = new URL(route.request().url());
    if (url.pathname.startsWith('/static/')) return route.fulfill({path:path.join(root,'src/trusted_router',url.pathname)});
    if (url.pathname.includes('social-rewards')) return route.fulfill({json:{enabled:false,eligible:false}});
    return route.fulfill({contentType:'text/html',body:html,headers:{'Referrer-Policy':'same-origin','Cache-Control':'private, no-store'}});
  });
  await page.goto('https://keys.test/console/api-keys');
  await page.evaluate(() => document.fonts.ready);
}
for (const width of [320, 390, 1440]) {
  test(`key management and creation stay visible at ${width}px`, async ({page}, testInfo) => {
    await page.setViewportSize({width,height:1000});
    await load(page);
    await expect(page.getByText('Used $1.25')).toBeVisible();
    await expect(page.getByRole('button',{name:'Disable',exact:true})).toBeVisible();
    await expect(page.locator('#new-api-key input[name="name"]')).toBeVisible();
    await expect(page.locator('#new-api-key input[name="limit_daily"]')).toBeVisible();
    await page.getByRole('button',{name:'New key',exact:true}).click();
    await expect(page.locator('#new-api-key input[name="name"]')).toBeFocused();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.evaluate(() => { document.activeElement.blur(); window.scrollTo(0,0); });
    await page.waitForTimeout(400);
    await page.screenshot({path:testInfo.outputPath(`api-keys-${width}.png`),fullPage:true});
  });
  test(`created key and agent message copy immediately at ${width}px`, async ({page}, testInfo) => {
    await page.setViewportSize({width,height:1000});
    await load(page, true);
    await expect(page.locator('#created-agent-message')).toBeVisible();
    await expect(page.getByRole('link',{name:'disable the key'})).toHaveAttribute('href','/console/api-keys#existing-keys');
    await expect(page.locator('#existing-keys')).toContainText('Existing keys');
    await page.getByRole('button',{name:'Copy complete agent message'}).click();
    await expect.poll(() => page.evaluate(() => window.copied)).toContain(secret);
    await expect.poll(() => page.evaluate(() => window.copied)).toContain('ask DeepSeek Flash');
    expect(await page.evaluate(() => window.copied)).not.toContain('disable the key');
    await page.getByRole('button',{name:'Copy API key',exact:true}).click();
    await expect.poll(() => page.evaluate(() => window.copied)).toBe(secret);
    await expect(page.locator('[data-key-onboarding]')).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.evaluate(() => { document.activeElement.blur(); window.scrollTo(0,0); });
    await page.waitForTimeout(400);
    await page.screenshot({path:testInfo.outputPath(`created-key-${width}.png`),fullPage:true});
  });
}
test('creation and budget controls work without JavaScript', async ({browser}) => {
  const context = await browser.newContext({javaScriptEnabled:false});
  const page = await context.newPage();
  await load(page);
  await expect(page.locator('#new-api-key input[name="name"]')).toBeVisible();
  await expect(page.locator('.key-budget-form button')).toBeVisible();
  await context.close();
});
test('empty workspace exposes the creation form', async ({page}) => {
  await load(page,false,true);
  await expect(page.getByRole('button',{name:'Create key',exact:true})).toBeVisible();
  await expect(page.getByText('No keys yet. Create one above.')).toBeVisible();
});

for (const width of [320, 390, 1440]) {
  test(`management warnings and confirmation at ${width}px`, async ({page}, testInfo) => {
    await page.setViewportSize({width,height:1000});
    await load(page,false,false,true);
    expect(await page.locator('.panel-head-actions').evaluate(el => {
      const parent = el.closest('.panel-head').getBoundingClientRect();
      return Array.from(el.children).every(child => {
        const box = child.getBoundingClientRect();
        return box.left >= parent.left && box.right <= parent.right;
      });
    })).toBe(true);
    await page.getByRole('link',{name:'Management keys',exact:true}).click();
    await page.getByText('Create a management key',{exact:true}).click();
    const form = page.locator('form[action="/console/api-keys/management"]');
    await expect(form).toBeVisible();
    await expect(page.getByText('Broad access to Personal Workspace')).toBeVisible();
    await form.getByRole('textbox',{name:'Name',exact:true}).fill('Billing administration');
    expect(await form.evaluate(el => el.checkValidity())).toBe(false);
    await form.getByRole('checkbox').check();
    expect(await form.evaluate(el => el.checkValidity())).toBe(true);
    await expect(form.locator('[name="csrf_token"]')).toHaveValue('fixture-not-a-real-token');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    expect(await form.evaluate(el => Array.from(el.querySelectorAll('input,button,label')).every(node => {
      const box = node.getBoundingClientRect();
      return box.left >= 0 && box.right <= innerWidth;
    }))).toBe(true);
    await page.screenshot({path:testInfo.outputPath(`management-create-${width}.png`),fullPage:true});
    await page.locator('#management-keys').evaluate(el => el.scrollIntoView());
    await page.screenshot({path:testInfo.outputPath(`management-viewport-${width}.png`)});
  });
  test(`management reveal never suggests sharing with agents at ${width}px`, async ({page}, testInfo) => {
    await page.setViewportSize({width,height:1000});
    await load(page,true,false,true);
    await expect(page.getByText('Management key created for Personal Workspace.')).toBeVisible();
    await expect(page.locator('#created-agent-message')).toHaveCount(0);
    await expect(page.getByRole('button',{name:'Copy complete agent message'})).toHaveCount(0);
    await page.getByRole('button',{name:'Copy API key',exact:true}).click();
    await expect.poll(() => page.evaluate(() => window.copied)).toBe(secret);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.screenshot({path:testInfo.outputPath(`management-reveal-${width}.png`),fullPage:true});
  });
}

test('management creation is usable without JavaScript', async ({browser}) => {
  const context = await browser.newContext({javaScriptEnabled:false});
  const page = await context.newPage();
  await load(page,false,false,true);
  await page.getByText('Create a management key',{exact:true}).click();
  await expect(page.getByRole('button',{name:'Create management key',exact:true})).toBeVisible();
  await context.close();
});

test('workspace members do not see the management creation form', async ({page}) => {
  await load(page,false,false,false,true);
  await expect(page.locator('form[action="/console/api-keys/management"]')).toHaveCount(0);
  await expect(page.getByText('Only workspace owners and admins can create management keys', {exact:false})).toBeVisible();
});

test('workspace members see budgets but no key or budget controls', async ({page}) => {
  await load(page,false,false,false,true);
  await expect(page.getByText('Used $1.25')).toBeVisible();
  await expect(page.locator('.key-budget-form')).toHaveCount(0);
  await expect(page.locator('form[action="/console/api-keys"]')).toHaveCount(0);
  await expect(page.getByRole('button',{name:'Disable',exact:true})).toHaveCount(0);
  await expect(page.getByRole('button',{name:'New key',exact:true})).toHaveCount(0);
  await expect(page.locator('#new-api-key')).toHaveCount(0);
  await expect(page.getByText('Create a new API key')).toHaveCount(0);
  await expect(page.getByText('Only workspace owners and admins can create keys or change budgets', {exact:false})).toBeVisible();
});

test('management form sends the origin and explicit confirmation', async ({page}) => {
  await load(page,false,false,true);
  await page.getByText('Create a management key',{exact:true}).click();
  const form = page.locator('form[action="/console/api-keys/management"]');
  await form.getByRole('textbox',{name:'Name',exact:true}).fill('Billing administration');
  await form.getByRole('checkbox').check();
  const sent = page.waitForRequest(request => request.method() === 'POST' && request.url().endsWith('/console/api-keys/management'));
  await form.getByRole('button',{name:'Create management key',exact:true}).click();
  const request = await sent;
  expect(request.headers().origin).toBe('https://keys.test');
  const fields = new URLSearchParams(request.postData());
  expect(fields.get('name')).toBe('Billing administration');
  expect(fields.get('acknowledge')).toBe('yes');
  expect(fields.get('csrf_token')).toBe('fixture-not-a-real-token');
});
