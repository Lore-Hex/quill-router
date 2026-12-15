// New York home ticker: swaps the build-time index figures for newer published ones.
// The index job republishes /assets/token-index/series.json daily without rebuilding the home
// page. Formatting follows index_ticker() in nyte_v2.py (verify-nyte-v2.cjs checks they agree).
// The built-in figures stay unless the file is newer and everything in it and on the page checks out.
(() => {
  const ticker = document.querySelector('.n-ticker');
  if (!ticker || !window.fetch) return;
  const CODES = ['ALL', 'AAA', 'A', 'B', 'C'];
  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

  const quote = (series) => {
    if (!Array.isArray(series) || series.length < 8) return null;
    const last = series[series.length - 1], before = series[series.length - 8];
    if (![last, before].every((n) => typeof n === 'number' && isFinite(n) && n > 0)) return null;
    return { value: Math.round(last), change: (last / before - 1) * 100 };
  };

  fetch('/assets/token-index/series.json', { credentials: 'omit' })
    .then((r) => (r.ok ? r.json() : null))
    .then((data) => {
      const time = ticker.querySelector('.n-ticker-live time');
      const iso = data && typeof data.as_of === 'string' ? data.as_of : '';
      const parts = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso);
      if (!time || !parts || !data.series) return;
      // Read from the text so the date never shifts with the visitor's time zone.
      const month = Number(parts[2]), day = Number(parts[3]);
      if (!MONTHS[month - 1] || day < 1 || day > 31) return;
      // Same day as the build (or an older cached file): the built figures are the exact ones.
      // ISO dates compare correctly as text.
      if (iso <= time.dateTime) return;

      // Work out every change first, so a problem leaves the ticker as it was built.
      const writes = [];
      for (const code of CODES) {
        const q = quote(data.series[code]);
        const prices = ticker.querySelectorAll(`[data-price="${code}"]`);
        const changes = ticker.querySelectorAll(`[data-change="${code}"]`);
        if (!q || !prices.length || prices.length !== changes.length) return;
        const direction = q.change > 0.05 ? 'up' : q.change < -0.05 ? 'down' : 'flat';
        const size = Math.abs(q.change).toFixed(1);
        const label = direction === 'flat' ? '0.0%' : `${q.change > 0 ? '+' : '-'}${size}%`;
        const spoken = direction === 'flat' ? 'unchanged' : `${direction} ${size}%`;
        // Every copy in the loop, or the strip would show two different figures.
        prices.forEach((el) => writes.push([el, '$' + q.value.toLocaleString('en-US')]));
        for (const el of changes) {
          const [shown, read] = el.children;
          if (!shown || !read) return;
          writes.push([el, null, `dn ${direction}`]);
          writes.push([shown, label + (code === 'ALL' ? ' 7D' : '')]);
          writes.push([read, `, ${spoken} over seven days`]);
        }
      }
      for (const [el, text, className] of writes) {
        if (className) el.className = className; else el.textContent = text;
      }
      time.dateTime = iso;
      time.textContent = `${MONTHS[month - 1]} ${day}`;
    })
    .catch(() => {});
})();
