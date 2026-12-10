const {chromium} = require('playwright');
const assert = require('node:assert/strict');
const base = process.argv[2] || 'http://127.0.0.1:8089';
assert.equal(new URL(base).hostname, '127.0.0.1', 'fixture test runs only on local preview');

(async () => {
  const browser = await chromium.launch();
  try {
    for (const width of [1440, 320]) {
      const page = await browser.newPage({viewport: {width, height: 900}});
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      await page.route('https://**/*', async route => {
        const url = new URL(route.request().url());
        if (url.pathname !== '/v1/pool/prices') return route.abort();
        const book = url.searchParams.get('book');
        if (book === 'efficient-open') return route.fulfill({status: 503});
        const end = Date.now() - Date.now() % 60000;
        const trade = (n, price, index) => ({at: new Date(end - 60000 * n).toISOString(), price, index});
        const trades = book === 'advanced' ? [
          trade(1, 25000000, 100000000), trade(4, 125000000, 100000000), trade(5, 1, null),
          ...Array.from({length: 8}, (_, i) => trade(6 + i, 100000000, 100000000))
        ] : [];
        return route.fulfill({json: {book, end_exclusive: new Date(end).toISOString(), window_minutes: 1440,
          price_unit: 'microdollars_per_billion_weighted_tokens', rounds_recorded: book === 'efficient' ? 0 : 22, trades}});
      });
      await page.goto(base + '/pool.html#clearing-prices');
      const status = page.locator('#price-status');
      await page.getByRole('status').filter({hasText: '75% below'}).waitFor();
      assert.match(await status.innerText(), /\$0\.25\/M input/);
      const data = page.locator('#price-rows tr');
      assert.equal(await data.count(), 8);
      assert.match(await data.nth(1).innerText(), /25% above/);
      assert.match(await data.nth(2).innerText(), /No index/);
      assert.match(await data.nth(3).innerText(), /At index/);
      assert.equal(await page.locator('#price-chart circle').count(), 10);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      if (process.env.NYTE_PREVIEW_DIR) await page.locator('#clearing-prices').screenshot({
        path: require('node:path').join(process.env.NYTE_PREVIEW_DIR, 'pool-prices-' + width + '.png')
      });
      await page.getByRole('button', {name:'Show older minutes'}).click();
      assert.equal(await data.count(), 11);
      for (const [book, message] of [['advanced-open', 'No matches in 22'], ['efficient', 'No scheduled rounds'], ['efficient-open', 'temporarily unavailable']]) {
        await page.getByLabel('Auction book').selectOption(book);
        await status.filter({hasText: message}).waitFor();
        assert.equal(new URL(page.url()).searchParams.get('book'), book);
        assert.equal(new URL(await page.locator('#price-source').getAttribute('href')).searchParams.get('book'), book);
        assert.ok(await page.locator('#price-results').isHidden());
      }
      assert.deepEqual(errors, []);
      await page.close();
    }
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
