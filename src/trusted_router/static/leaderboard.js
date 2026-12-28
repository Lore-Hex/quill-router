"use strict";
(() => {
    const params = new URLSearchParams(location.search);
    const defaultOrder = (key) => ['throughput', 'percentile', 'uptime', 'samples', 'config'].includes(key) ? 'desc' : 'asc';
    const initialOrder = (key) => {
        const order = params.get('dir');
        return order === 'asc' || order === 'desc' ? order : defaultOrder(key);
    };
    const names = new Intl.Collator('en', { numeric: true, sensitivity: 'base' });
    const compare = (key, order) => (a, b) => {
        const left = a.dataset[key], right = b.dataset[key];
        // Never reverse the unmeasured group to the top of the table.
        if (!left || !right)
            return Number(!left) - Number(!right);
        const diff = key === 'name' ? names.compare(left, right) : Number(left) - Number(right);
        return diff * (order === 'asc' ? 1 : -1) || names.compare(a.dataset.name, b.dataset.name);
    };
    const headers = (scope, choose) => {
        const cells = scope.querySelectorAll('th[data-lb-key]');
        cells.forEach(cell => {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'lb-sort-header';
            const label = document.createElement('span');
            label.append(...cell.childNodes);
            button.append(label);
            if (cell.dataset.lbKey === 'rank')
                button.setAttribute('aria-label', 'Rank');
            button.addEventListener('click', () => choose(cell.dataset.lbKey));
            cell.append(button);
        });
        return (key, order) => cells.forEach(cell => {
            if (cell.dataset.lbKey === key)
                cell.setAttribute('aria-sort', order === 'asc' ? 'ascending' : 'descending');
            else
                cell.removeAttribute('aria-sort');
        });
    };
    const writeSort = (url, key, order) => {
        if (key === 'rank')
            url.searchParams.delete('sort');
        else
            url.searchParams.set('sort', key);
        if (order === defaultOrder(key))
            url.searchParams.delete('dir');
        else
            url.searchParams.set('dir', order);
    };
    const nextOrder = (next, current, order) => next === current ? (order === 'asc' ? 'desc' : 'asc') : defaultOrder(next);
    const comparison = document.querySelector('[data-lb-comparison]');
    if (comparison) {
        const body = comparison.querySelector('tbody');
        const labels = Array.from(comparison.querySelectorAll('th'), th => th.firstChild.textContent.trim());
        for (const row of body.rows) {
            for (const cell of row.cells)
                cell.dataset.label = labels[cell.cellIndex];
        }
        let key = comparison.dataset.lbComparison;
        let order = defaultOrder(key);
        const mark = headers(comparison, next => {
            order = nextOrder(next, key, order);
            key = next;
            render();
            const url = new URL(location.href);
            writeSort(url, key, order);
            history.replaceState(null, '', url);
        });
        const render = () => {
            body.append(...Array.from(body.rows).sort(compare(key, order)));
            mark(key, order);
        };
        const requested = params.get('sort');
        if (requested && Array.from(comparison.querySelectorAll('[data-lb-key]')).some(cell => cell.dataset.lbKey === requested)) {
            key = requested;
            order = initialOrder(key);
            render();
        }
        else
            mark(key, order);
        return;
    }
    const root = document.querySelector('[data-leaderboard]');
    if (!root)
        return;
    const controls = root.querySelector('[data-lb-controls]');
    const search = root.querySelector('[data-lb-search]');
    const provider = root.querySelector('[data-lb-provider]');
    const sort = root.querySelector('[data-lb-sort]');
    const evidence = root.querySelector('[data-lb-evidence]');
    const tabs = Array.from(root.querySelectorAll('[data-lb-tab]'));
    const panels = Array.from(root.querySelectorAll('[data-lb-panel]'));
    // Keep the server order as a stable tie-break, independent of which
    // page was most recently moved to the front of the table.
    const panelRows = panels.map(panel => ({
        panel, rows: Array.from(panel.querySelectorAll('[data-lb-row]')),
        ranks: new Map(),
    }));
    // Compute across the entire panel, independent of search, page and sort
    // direction. Use the server's latency tie-break for the default metric.
    const metricRanks = (rows, metric) => {
        const ranks = new Map();
        if (['rank', 'ttft', 'name'].includes(metric)) {
            for (const row of rows)
                if (row.dataset.rank)
                    ranks.set(row, row.dataset.rank);
            return ranks;
        }
        const eligible = rows.filter(row => {
            if (!row.dataset[metric])
                return false;
            if (metric === 'throughput')
                return Number(row.dataset.throughputSamples) >= 3;
            if (metric === 'percentile')
                return true;
            return row.dataset.qualified === 'yes';
        });
        eligible.sort(compare(metric, defaultOrder(metric)));
        let rank = 0;
        eligible.forEach((row, index) => {
            if (!index || row.dataset[metric] !== eligible[index - 1].dataset[metric])
                rank = index + 1;
            ranks.set(row, String(rank));
        });
        return ranks;
    };
    const previous = root.querySelector('[data-lb-prev]');
    const next = root.querySelector('[data-lb-next]');
    const count = root.querySelector('[data-lb-count]');
    const reverse = root.querySelector('[data-lb-reverse]');
    let view = params.get('view') === 'models' ? 'models' : 'providers';
    let page = 0;
    const pageSize = 25;
    search.value = params.get('q') || '';
    for (const [name, select] of [['provider', provider], ['sort', sort], ['evidence', evidence]]) {
        const value = name === 'sort' && params.get(name) === 'completion' ? 'uptime' : params.get(name);
        if (value !== null && Array.from(select.options).some(option => option.value === value))
            select.value = value;
    }
    let order = initialOrder(sort.value);
    const mark = headers(root, next => {
        order = nextOrder(next, sort.value, order);
        sort.value = next;
        page = 0;
        update();
    });
    const update = () => {
        sort.querySelector('[value="percentile"]').hidden = view !== 'models';
        if (view !== 'models' && sort.value === 'percentile') {
            sort.value = 'rank';
            order = defaultOrder(sort.value);
        }
        mark(sort.value, order);
        reverse.textContent = order === 'asc' ? '↑' : '↓';
        reverse.title = order === 'asc' ? 'Sort descending' : 'Sort ascending';
        reverse.setAttribute('aria-label', reverse.title);
        const terms = search.value.toLowerCase().trim().split(/\s+/).filter(Boolean);
        for (const { panel, rows, ranks } of panelRows) {
            panel.hidden = panel.dataset.lbPanel !== view;
            panel.setAttribute('role', 'tabpanel');
            if (panel.hidden)
                continue;
            const metric = sort.value;
            if (!ranks.has(metric))
                ranks.set(metric, metricRanks(rows, metric));
            const positions = ranks.get(metric);
            const matches = rows.filter(row => {
                row.hidden = true;
                return terms.every(term => row.dataset.search.toLowerCase().includes(term))
                    && (!provider.value || row.dataset.provider === provider.value)
                    && (evidence.value !== 'qualified' || positions.has(row))
                    && (evidence.value !== 'warming' || !positions.has(row))
                    && (evidence.value !== 'config' || Number(row.dataset.config) > 0);
            });
            const byMetric = compare(metric, order);
            matches.sort((a, b) => {
                if (metric === 'throughput' || metric === 'percentile') {
                    const group = Number(positions.has(b)) - Number(positions.has(a));
                    if (group)
                        return group;
                }
                return byMetric(a, b);
            });
            page = Math.min(page, Math.max(0, Math.ceil(matches.length / pageSize) - 1));
            const start = page * pageSize;
            const tbody = panel.querySelector('tbody');
            const visible = matches.slice(start, start + pageSize);
            tbody.prepend(...visible);
            for (const row of visible) {
                const rank = positions.get(row);
                row.cells[0].textContent = rank || '—';
                row.cells[0].title = metric === 'name' ? 'Latency rank' : sort.selectedOptions[0].text;
                row.querySelector('[data-lb-limited]').hidden = !!rank;
                row.hidden = false;
            }
            count.value = matches.length ? `${start + 1}-${Math.min(start + pageSize, matches.length)} of ${matches.length} ${view}` : `0 ${view}`;
            panel.querySelector('[data-lb-empty]').hidden = matches.length > 0 || rows.length === 0;
            previous.disabled = page === 0;
            next.disabled = start + pageSize >= matches.length;
        }
        for (const tab of tabs) {
            const selected = tab.dataset.lbTab === view;
            tab.setAttribute('aria-selected', String(selected));
            tab.tabIndex = selected ? 0 : -1;
        }
        const url = new URL(location.href);
        writeSort(url, sort.value, order);
        for (const [key, value] of [['view', view === 'models' ? view : ''], ['q', search.value], ['provider', provider.value], ['evidence', evidence.value === 'all' ? '' : evidence.value]]) {
            if (value)
                url.searchParams.set(key, value);
            else
                url.searchParams.delete(key);
        }
        history.replaceState(null, '', url);
        root.querySelectorAll('[data-lb-window]').forEach(link => {
            const target = new URL(link.href);
            const windowValue = target.searchParams.get('window');
            target.search = url.search;
            if (windowValue)
                target.searchParams.set('window', windowValue);
            else
                target.searchParams.delete('window');
            link.href = target.href;
        });
    };
    for (const input of [search, provider, sort, evidence]) {
        input.addEventListener(input === search ? 'input' : 'change', () => {
            if (input === sort)
                order = defaultOrder(sort.value);
            page = 0;
            update();
        });
    }
    reverse.addEventListener('click', () => {
        order = order === 'asc' ? 'desc' : 'asc';
        page = 0;
        update();
    });
    for (const [index, tab] of tabs.entries()) {
        tab.addEventListener('click', () => { view = tab.dataset.lbTab; page = 0; update(); });
        tab.addEventListener('keydown', event => {
            if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key))
                return;
            event.preventDefault();
            const target = event.key === 'Home' ? tabs[0] : event.key === 'End' ? tabs[tabs.length - 1] : tabs[(index + (event.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length];
            target.click();
            target.focus();
        });
    }
    previous.addEventListener('click', () => { page--; update(); });
    next.addEventListener('click', () => { page++; update(); });
    controls.hidden = false;
    root.querySelector('[data-lb-pagination]').hidden = false;
    update();
})();
