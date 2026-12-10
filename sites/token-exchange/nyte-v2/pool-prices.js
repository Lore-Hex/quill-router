(() => {
  'use strict';
  const book = document.getElementById('price-book');
  if (!book) return;
  const status = document.getElementById('price-status');
  const results = document.getElementById('price-results');
  const rows = document.getElementById('price-rows');
  const more = document.getElementById('price-more');
  const source = document.getElementById('price-source');
  const endpoint = new URL(source.href);
  endpoint.search = '';
  const chart = document.getElementById('price-chart');
  const svg = chart.querySelector('svg');
  const dollars = new Intl.NumberFormat('en-US', {
    style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: 8
  });
  const decimals = new Intl.NumberFormat('en-US', {maximumFractionDigits: 1});
  const minute = at => new Date(at).toISOString().slice(0, 16).replace('T', ' ');
  // Ten weighted units per uncached input token; the wire price is in
  // microdollars per billion weighted tokens.
  const rate = p => dollars.format(p / 100000000);
  function difference(price, index) {
    if (index === null) return 'No index';
    if (price === index) return 'At index';
    const pct = Math.abs(price - index) * 100 / index;
    const amount = pct < 0.1 ? '<0.1%' : price < index && pct > 99.9 ? '>99.9%' : decimals.format(pct) + '%';
    return amount + (price < index ? ' below' : ' above');
  }
  function node(tag, attrs) {
    const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, String(value));
    return el;
  }
  function plot(trades, end) {
    const points = trades.filter(t => t.index !== null);
    chart.hidden = !points.length;
    svg.replaceChildren();
    if (!points.length) return;
    const top = Math.max(1, ...points.map(t => t.price / t.index));
    const y = ratio => 134 - 128 * ratio / top;
    svg.append(node('line', {x1: 0, x2: 600, y1: y(1), y2: y(1)}));
    for (const t of points) {
      const x = 3 + 594 * (1 - (end - Date.parse(t.at)) / 86400000);
      svg.append(node('circle', {cx: x, cy: y(t.price / t.index), r: 2.5}));
    }
  }
  let trades = [], limit = 8, pending, timer;
  function table() {
    const fragment = document.createDocumentFragment();
    for (const t of trades.slice(0, limit)) {
      const tr = document.createElement('tr');
      tr.insertCell().textContent = minute(t.at);
      tr.insertCell().textContent = rate(t.price);
      const comparison = tr.insertCell();
      comparison.textContent = difference(t.price, t.index);
      if (t.index !== null) {
        const benchmark = document.createElement('small');
        benchmark.textContent = rate(t.index) + ' index';
        comparison.append(benchmark);
      }
      fragment.append(tr);
    }
    rows.replaceChildren(fragment);
    more.hidden = trades.length <= limit;
  }
  async function refresh(reset = false) {
    clearTimeout(timer);
    pending?.abort();
    const request = new AbortController();
    pending = request;
    const selected = book.value;
    const url = new URL(endpoint);
    url.searchParams.set('book', selected);
    source.href = url.href;
    if (reset) {
      limit = 8;
      results.hidden = true;
      status.textContent = 'Loading clearing prices…';
    }
    const timeout = setTimeout(() => request.abort(), 10000);
    try {
      const response = await fetch(url, {credentials: 'omit', signal: request.signal});
      if (!response.ok) throw new Error('Unavailable');
      const data = await response.json();
      if (pending !== request) return;
      const end = Date.parse(data.end_exclusive);
      const positive = n => Number.isSafeInteger(n) && n > 0;
      if (data.book !== selected || data.window_minutes !== 1440 ||
          data.price_unit !== 'microdollars_per_billion_weighted_tokens' ||
          !Number.isFinite(end) || !Number.isInteger(data.rounds_recorded) ||
          data.rounds_recorded < 0 || data.rounds_recorded > 1440 ||
          !Array.isArray(data.trades) || data.trades.length > data.rounds_recorded ||
          !data.trades.every(t => positive(t.price) && (t.index === null || positive(t.index)) &&
            Date.parse(t.at) >= end - 86400000 && Date.parse(t.at) < end)) throw new Error('Invalid tape');
      trades = data.trades;
      results.hidden = !trades.length;
      const windowEnd = '24 hours ending ' + minute(end) + ' UTC.';
      if (trades.length) {
        const last = trades[0];
        status.textContent = 'Latest match: ' + rate(last.price) + '/M input at ' + minute(last.at) +
          ' UTC. ' + (last.index === null ? 'No index published for that round.' : last.price === last.index ? 'At the grade index.' : difference(last.price, last.index) + ' the grade index.') +
          ' Matched in ' + trades.length + ' of ' + data.rounds_recorded + ' recorded rounds. ' + windowEnd;
      } else {
        status.textContent = (data.rounds_recorded ? 'No matches in ' + data.rounds_recorded + ' recorded rounds. ' :
          'No scheduled rounds recorded for this book. ') + windowEnd;
      }
      plot(trades, end);
      table();
    } catch {
      if (pending !== request) return;
      results.hidden = true;
      status.textContent = 'Clearing prices are temporarily unavailable.';
    } finally {
      clearTimeout(timeout);
      if (pending === request && !document.hidden) timer = setTimeout(refresh, 60000);
    }
  }
  more.addEventListener('click', () => { limit += 24; table(); });
  const initial = new URL(location.href).searchParams.get('book');
  if (Array.from(book.options).some(option => option.value === initial)) book.value = initial;
  book.addEventListener('change', () => {
    const page = new URL(location.href);
    page.searchParams.set('book', book.value);
    page.hash = 'clearing-prices';
    history.replaceState(history.state, '', page);
    refresh(true);
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) clearTimeout(timer);
    else refresh();
  });
  refresh(true);
})();
