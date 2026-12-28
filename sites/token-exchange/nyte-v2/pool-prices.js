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
  const indexLabel = document.getElementById('price-index-label');
  const dollars = new Intl.NumberFormat('en-US', {
    style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: 2
  });
  const decimals = new Intl.NumberFormat('en-US', {maximumFractionDigits: 1});
  const minute = at => new Date(at).toISOString().slice(0, 16).replace('T', ' ');
  // Ten weighted units per uncached input token; the wire price is in
  // microdollars per billion weighted tokens.
  function rate(p) {
    const perMillion = p / 100000000;
    return perMillion > 0 && perMillion < 0.005 ? '<$0.01' : dollars.format(perMillion);
  }
  function difference(price, index) {
    if (index === null) return 'No index';
    if (price === index) return 'At ' + indexLabel.textContent + ' · $0.00 difference';
    const pct = Math.abs(price - index) * 100 / index;
    const amount = pct < 0.1 ? '<0.1%' : price < index && pct > 99.9 ? '>99.9%' : decimals.format(pct) + '%';
    return amount + (price < index ? ' below ' : ' above ') + indexLabel.textContent +
      ' · ' + rate(Math.abs(index - price)) + (price < index ? ' less' : ' more') + ' per 1M input';
  }
  function node(tag, attrs) {
    const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, String(value));
    return el;
  }
  const readout = document.getElementById('price-readout');
  let chartEnd = 0, hours = 24, redrawWidth = 0;
  function plot() {
    chart.hidden = results.hidden;
    if (chart.hidden) return;
    const width = Math.round(svg.getBoundingClientRect().width);
    if (!width) return;
    redrawWidth = width;
    const height = svg.clientHeight;
    svg.setAttribute('viewBox', '0 0 ' + width + ' ' + height);
    svg.replaceChildren();
    const start = chartEnd - hours * 3600000;
    const points = minutes.slice(-hours * 60);
    const high = Math.max(1, ...points.map(t => Math.max(t.last?.price || 0, t.index || 0)));
    const magnitude = 10 ** Math.floor(Math.log10(high / 3));
    const step = Math.max(1, ([1, 2, 5, 10].find(k => k * magnitude >= high / 3) || 10) * magnitude);
    const top = Math.ceil(high / step) * step;
    const left = Math.max(43, rate(top).length * 7 + 9), right = width - 8;
    const bottom = height - 26;
    const x = ms => left + (right - left) * (ms - start) / (chartEnd - start);
    const y = p => bottom - (bottom - 12) * p / top;
    const label = (s, attrs) => { const el = node('text', attrs); el.textContent = s; svg.append(el); };
    if (points.length) for (let p = 0; p <= top; p += step) {
      svg.append(node('line', {class: 'price-grid', x1: left, x2: right, y1: y(p), y2: y(p)}));
      label(rate(p), {x: left - 8, y: y(p) + 4, 'text-anchor': 'end'});
    }
    const ticks = width < 480 ? 2 : 4;
    for (let i = 0; i <= ticks; i++) {
      const at = start + (chartEnd - start) * i / ticks;
      label(minute(at).slice(11) + (i === ticks ? ' UTC' : ''), {x: x(at), y: height - 4,
        'text-anchor': i === 0 ? 'start' : i === ticks ? 'end' : 'middle'});
    }
    // A value covers exactly its minute. Missing index observations split
    // that line; only the explicitly historical last-clear series carries.
    function steps(value) {
      let path = '', previous = null;
      for (const p of points) {
        const next = value(p);
        if (next === previous) continue;
        const xx = x(p.ms).toFixed(2);
        if (previous !== null) path += 'H' + xx;
        if (next !== null) path += (previous === null ? 'M' + xx + ' ' : 'V') + y(next).toFixed(2);
        previous = next;
      }
      return previous === null ? path : path + 'H' + right;
    }
    const fills = points.filter(p => p.trade);
    const dots = fills.map(p => 'M' + x(p.ms).toFixed(2) + ' ' + y(p.trade.price).toFixed(2) + 'h0.01').join('');
    svg.append(node('path', {class: 'price-series series-index', d: steps(p => p.index)}),
      node('path', {class: 'price-series series-price', d: steps(p => p.last?.price ?? null)}),
      node('path', {class: 'price-marks series-price', d: dots}));
    const cursor = node('line', {class: 'price-cursor', y1: 8, y2: bottom});
    svg.append(cursor);
    const latest = fills.length ? points.indexOf(fills[fills.length - 1]) : points.length - 1;
    let selected = latest;
    function inspect(i) {
      selected = i;
      const {ms, index, trade, last} = points[i];
      let message = minute(ms) + ' UTC · ' + (trade ? 'Pool cleared at ' + rate(trade.price) : 'No recorded trade');
      if (!trade && last) message += ' · Last clear ' + rate(last.price) + ' at ' + minute(last.at) + ' UTC';
      message += index === null ? ' · No index recorded' : ' · ' + indexLabel.textContent + ' ' + rate(index);
      if (trade && index !== null) message += ' · ' + difference(trade.price, index);
      readout.textContent = message;
      cursor.setAttribute('x1', x(ms)); cursor.setAttribute('x2', x(ms));
      svg.setAttribute('aria-valuenow', Math.max(0, i));
      svg.setAttribute('aria-valuetext', message);
    }
    svg.setAttribute('aria-valuemin', 0);
    svg.setAttribute('aria-valuemax', Math.max(0, points.length - 1));
    svg.onkeydown = event => {
      if (!points.length) return;
      const to = {ArrowLeft: selected - 1, ArrowRight: selected + 1, Home: 0, End: points.length - 1}[event.key];
      if (to === undefined) return;
      event.preventDefault();
      inspect(Math.min(points.length - 1, Math.max(0, to)));
    };
    svg.onpointermove = svg.onpointerdown = event => {
      const dx = event.clientX - svg.getBoundingClientRect().left;
      inspect(Math.max(0, Math.min(points.length - 1, Math.round((dx - left) / (right - left) * points.length))));
    };
    svg.onpointerleave = () => inspect(latest);
    inspect(selected);
  }
  for (const button of chart.querySelectorAll('[data-hours]')) button.addEventListener('click', () => {
    hours = Number(button.dataset.hours);
    for (const b of chart.querySelectorAll('[data-hours]')) b.setAttribute('aria-pressed', String(b === button));
    plot();
  });
  new ResizeObserver(() => {
    if (!results.hidden && Math.round(svg.getBoundingClientRect().width) !== redrawWidth) plot();
  }).observe(svg);
  let trades = [], minutes = [], limit = 8, pending, timer;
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
        benchmark.textContent = indexLabel.textContent + ': ' + rate(t.index);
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
      const prior = data.prior_trade ?? null;
      const positive = n => Number.isSafeInteger(n) && n > 0;
      if (data.book !== selected || data.window_minutes !== 1440 ||
          data.price_unit !== 'microdollars_per_billion_weighted_tokens' ||
          !Number.isFinite(end) || !Number.isInteger(data.rounds_recorded) ||
          data.rounds_recorded < 0 || data.rounds_recorded > 1440 ||
          !Array.isArray(data.index_by_minute) || data.index_by_minute.length !== data.window_minutes ||
          !data.index_by_minute.every(n => n === null || positive(n)) ||
          (prior !== null && (!positive(prior.price) || !(Date.parse(prior.at) < end - 86400000))) ||
          !Array.isArray(data.trades) || data.trades.length > data.rounds_recorded ||
          !data.trades.every(t => positive(t.price) && (t.index === null || positive(t.index)) &&
            Date.parse(t.at) >= end - 86400000 && Date.parse(t.at) < end)) throw new Error('Invalid tape');
      trades = data.trades;
      const byMinute = new Map(trades.map(t => [Math.floor(Date.parse(t.at) / 60000) * 60000, t]));
      let last = prior;
      minutes = data.index_by_minute.map((index, i) => {
        const ms = end - (data.window_minutes - i) * 60000;
        const trade = byMinute.get(ms);
        if (trade) last = trade;
        return {ms, index, trade, last};
      });
      const grade = selected.split('-')[0];
      indexLabel.textContent = grade[0].toUpperCase() + grade.slice(1) + ' index';
      results.hidden = !last && !data.index_by_minute.some(positive);
      rows.closest('details').hidden = !trades.length;
      const windowEnd = '24 hours ending ' + minute(end) + ' UTC.';
      if (last) {
        const latest = document.createElement('strong');
        latest.textContent = rate(last.price);
        const unit = document.createElement('span');
        unit.textContent = '/M input';
        const stamp = document.createElement('small');
        stamp.textContent = 'Last clear ' + minute(last.at) + ' UTC · ' + (trades.length ?
          trades.length + ' of ' + data.rounds_recorded + ' recorded rounds matched' : 'No matches in window') +
          ' · ' + windowEnd;
        status.replaceChildren(latest, unit);
        if (trades.length) {
          const compare = document.createElement('b');
          compare.textContent = last.index === null ? 'No index published' : difference(last.price, last.index);
          status.append(compare);
        }
        status.append(stamp);
      } else {
        status.textContent = (data.rounds_recorded ? 'No matches in ' + data.rounds_recorded + ' recorded rounds. ' :
          'No scheduled rounds recorded for this book. ') + windowEnd;
      }
      chartEnd = end;
      plot();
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
