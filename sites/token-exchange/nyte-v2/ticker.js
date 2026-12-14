// New York home ticker: swaps the build-time index figures for the latest published ones.
// The index job republishes /assets/token-index/series.json daily without rebuilding the home
// page. Same rules as index_ticker() in nyte_v2.py. Any failure keeps the built-in figures.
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
      const iso = data && typeof data.as_of === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(data.as_of) ? data.as_of : null;
      if (!iso || !data.series) return;
      const quotes = {};
      for (const code of CODES) {
        const q = quote(data.series[code]);
        if (!q) return;
        quotes[code] = q;
      }
      // Read from the text so the date never shifts with the visitor's time zone.
      const [, month, day] = iso.split('-').map(Number);
      const time = ticker.querySelector('.n-ticker-live time');
      if (time && MONTHS[month - 1]) {
        time.dateTime = iso;
        time.textContent = `${MONTHS[month - 1]} ${day}`;
      }
      for (const code of CODES) {
        const { value, change } = quotes[code];
        const direction = change > 0.05 ? 'up' : change < -0.05 ? 'down' : 'flat';
        const label = Math.abs(change) > 0.05 ? `${change > 0 ? '+' : '-'}${Math.abs(change).toFixed(1)}%` : '0.0%';
        const spoken = direction === 'flat' ? 'unchanged' : `${direction} ${Math.abs(change).toFixed(1)}%`;
        // Every copy in the loop, or the strip would show two different figures.
        ticker.querySelectorAll(`[data-price="${code}"]`).forEach((el) => { el.textContent = '$' + value.toLocaleString('en-US'); });
        ticker.querySelectorAll(`[data-change="${code}"]`).forEach((el) => {
          el.className = `dn ${direction}`;
          el.children[0].textContent = label + (code === 'ALL' ? ' 7D' : '');
          el.children[1].textContent = `, ${spoken} over seven days`;
        });
      }
    })
    .catch(() => {});
})();
