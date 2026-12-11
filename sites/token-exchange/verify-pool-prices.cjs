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
        const end = Math.floor(Date.now() / 60000) * 60000;
        const trade = (n, price, index) => ({at: new Date(end - 60000 * n).toISOString(), price, index});
        const trades = book === 'advanced' ? [
          trade(1, 25000000, 100000000), trade(4, 125000000, 100000000), trade(5, 1, null),
          trade(6, 100000000, 100000000),
          ...Array.from({length: 1428}, (_, i) => i + 7).filter(n => n % 171 > 18).map(n =>
            trade(n, Math.round(44000000 + 10000000 * Math.sin(n / 23) + 3000000 * Math.cos(n / 7)), n < 460 ? 90000000 : 85000000))
        ] : book === 'professional-open' ? [trade(121, 19324324, 143000000)] : [];
        const rounds = ['advanced','professional-open'].includes(book) ? 1440 : book === 'efficient' ? 0 : 22;
        const indexes = Array.from({length:1440}, (_,i) => i < 1440 - rounds ? null : book === 'professional-open' ? 143000000 : 100000000);
        for (const t of trades) indexes[(Date.parse(t.at) - end) / 60000 + 1440] = t.index;
        const prior_trade = ['advanced', 'professional', 'efficient'].includes(book) ?
          {at: '2020-01-02T03:04:05.123456Z', price: 44400000} : null;
        return route.fulfill({json: {book, end_exclusive: new Date(end).toISOString(), window_minutes: 1440, prior_trade,
          price_unit: 'microdollars_per_billion_weighted_tokens', rounds_recorded: rounds, index_by_minute: indexes, trades}});
      });
      await page.goto(base + '/pool.html#clearing-prices');
      const status = page.locator('#price-status');
      await status.filter({hasText: '75% below'}).waitFor();
      assert.match(await status.textContent(), /\$0\.25\/M input/);
      assert.match(await status.textContent(), /75% below Advanced index · \$0\.75 less per 1M input/);
      assert.equal(await page.locator('#price-index-label').innerText(), 'Advanced index');
      const graph = page.getByRole('slider', {name:'Inspect an auction minute'});
      assert.ok(await graph.isVisible());
      const box = await graph.boundingBox();
      assert.ok(box.height >= 170 && box.width > 250);
      const path = s => graph.locator('path.' + s).getAttribute('d');
      await graph.press('Home');
      assert.match(await page.locator('#price-readout').innerText(), /No recorded trade · Last clear \$0\.44 at 2020-01-02 03:04 UTC/);
      await graph.press('End');
      assert.match(await path('price-series.series-price'), /^M[^M]*H[^M]*V/);
      assert.ok((await path('price-series.series-index')).split('M').length >= 3, 'missing index breaks its line');
      assert.ok((await graph.locator('text').allTextContents()).some(t => t.startsWith('$')));
      assert.ok((await graph.locator('text').allTextContents()).some(t => t.endsWith('UTC')));
      await graph.focus();
      await graph.press('ArrowLeft');
      assert.match(await page.locator('#price-readout').innerText(), /No recorded trade · Last clear \$1\.25/);
      await graph.press('ArrowLeft');
      await graph.press('ArrowLeft');
      assert.match(await page.locator('#price-readout').innerText(), /25% above Advanced index · \$0\.25 more per 1M input/);
      await graph.press('ArrowLeft');
      assert.match(await page.locator('#price-readout').innerText(), /No index recorded/);
      await graph.press('End');
      const range = page.getByRole('button', {name:'1h', exact:true});
      await range.click();
      assert.equal(await range.getAttribute('aria-pressed'), 'true');
      await page.getByRole('button', {name:'24h',exact:true}).click();
      if (process.env.NYTE_PREVIEW_DIR) await page.locator('#clearing-prices').screenshot({
        path: require('node:path').join(process.env.NYTE_PREVIEW_DIR, 'pool-prices-' + width + '.png')
      });
      await page.getByText('Minute-by-minute history', {exact:true}).click();
      const data = page.locator('#price-rows tr');
      assert.equal(await data.count(), 8);
      assert.match(await data.nth(1).innerText(), /25% above/);
      assert.match(await data.nth(2).innerText(), /No index/);
      assert.match(await data.nth(2).innerText(), /<\$0\.01/);
      assert.match(await data.nth(3).innerText(), /At Advanced index · \$0\.00 difference/);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      await page.getByRole('button', {name:'Show older minutes'}).click();
      assert.equal(await data.count(), 32);
      await page.getByLabel('Auction book').selectOption('professional-open');
      await status.filter({hasText:'86.5% below Professional index · $1.24 less per 1M input'}).waitFor();
      assert.match(await status.textContent(), /\$0\.19\/M input/);
      const labels = await page.locator('#clearing-prices').evaluate(el => {
        const text = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
        const labels = [];
        while (text.nextNode()) labels.push(text.currentNode.textContent);
        return labels.join('\n');
      });
      assert.doesNotMatch(labels, /\$[\d,]+\.\d{3}/);
      assert.equal(await page.locator('#price-index-label').innerText(), 'Professional index');
      assert.match(await page.locator('#price-readout').innerText(), /Professional index \$1\.43/);
      assert.equal((await path('price-marks.series-price')).split('M').length - 1, 1);
      const single = await path('price-series.series-price');
      assert.match(single, /^M[\d.]+ [\d.]+H[\d.]+$/);
      assert.equal(single.split('H')[0], (await path('price-marks.series-price')).split('h')[0], 'line starts at the actual clear');
      await graph.press('Home');
      assert.doesNotMatch(await page.locator('#price-readout').innerText(), /Last clear|Pool cleared/);
      await range.click();
      assert.equal(await path('price-marks.series-price'), '', 'no invented dots in the last hour');
      assert.match(await path('price-series.series-price'), /^M[\d.]+ [\d.]+H[\d.]+$/);
      assert.match(await page.locator('#price-readout').innerText(), /No recorded trade · Last clear \$0\.19 at/);
      assert.doesNotMatch(await page.locator('#price-readout').innerText(), /below|above/);
      for (const book of ['professional', 'efficient']) {
        await page.getByLabel('Auction book').selectOption(book);
        await status.filter({hasText: 'Last clear 2020-01-02 03:04 UTC · No matches in window'}).waitFor();
        assert.match(await status.textContent(), /\$0\.44\/M input/);
        assert.doesNotMatch(await status.textContent(), /below|above|difference/);
        assert.ok(await page.locator('.price-history').isHidden());
        assert.equal(await data.count(), 0);
        for (const hours of ['24h', '6h', '1h']) {
          await page.getByRole('button', {name:hours, exact:true}).click();
          assert.ok(await graph.isVisible());
          assert.match(await path('price-series.series-price'), /^M[\d.]+ [\d.]+H[\d.]+$/);
          assert.equal(await path('price-marks.series-price'), '');
          if (book === 'efficient') assert.equal(await path('price-series.series-index'), '');
          await graph.press('Home');
          assert.match(await page.locator('#price-readout').innerText(), /No recorded trade · Last clear \$0\.44 at 2020-01-02 03:04 UTC/);
        }
      }
      for (const [book, message] of [['advanced-open', 'No matches in 22'], ['efficient-open', 'temporarily unavailable']]) {
        await page.getByLabel('Auction book').selectOption(book);
        await status.filter({hasText: message}).waitFor();
        assert.equal(new URL(page.url()).searchParams.get('book'), book);
        assert.equal(new URL(await page.locator('#price-source').getAttribute('href')).searchParams.get('book'), book);
        if (book === 'advanced-open') {
          assert.ok(await graph.isVisible());
          assert.match(await path('price-series.series-index'), /^M.*H/);
          assert.equal(await path('price-series.series-price'), '');
          assert.equal(await path('price-marks.series-price'), '');
          assert.ok(await page.locator('.price-history').isHidden());
        } else assert.ok(await page.locator('#price-results').isHidden());
      }
      assert.deepEqual(errors, []);
      await page.close();
    }
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
