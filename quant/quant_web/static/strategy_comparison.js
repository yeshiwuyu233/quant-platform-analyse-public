function renderStrategyComparison(names, rows, firstForwardDate) {
    const dates = rows.map(row => row.trade_date);
    const strategies = ['renaissance', 'enlightenment'].filter(key => names[key]);
    const isDark = () => document.documentElement.getAttribute('data-theme') === 'dark';
    const palette = () => isDark()
        ? {
            renaissance: '#4da6ff',
            enlightenment: '#2ed573',
            renAreaTop: 'rgba(77,166,255,0.22)',
            renAreaBot: 'rgba(77,166,255,0.01)',
            enlAreaTop: 'rgba(46,213,115,0.20)',
            enlAreaBot: 'rgba(46,213,115,0.01)',
            ddRenTop: 'rgba(77,166,255,0.02)',
            ddRenBot: 'rgba(77,166,255,0.18)',
            ddEnlTop: 'rgba(46,213,115,0.02)',
            ddEnlBot: 'rgba(46,213,115,0.15)',
            baseLine: 'rgba(240,234,220,0.28)',
            fwdLine: '#e59a7e',
            fwdBg: 'rgba(217,119,87,0.22)',
            muted: '#a09b90',
        }
        : {
            renaissance: '#1e6fd9',
            enlightenment: '#1b9e5a',
            renAreaTop: 'rgba(30,111,217,0.16)',
            renAreaBot: 'rgba(30,111,217,0.005)',
            enlAreaTop: 'rgba(27,158,90,0.15)',
            enlAreaBot: 'rgba(27,158,90,0.005)',
            ddRenTop: 'rgba(30,111,217,0.01)',
            ddRenBot: 'rgba(30,111,217,0.13)',
            ddEnlTop: 'rgba(27,158,90,0.01)',
            ddEnlBot: 'rgba(27,158,90,0.12)',
            baseLine: 'rgba(40,34,24,0.24)',
            fwdLine: '#c15f3c',
            fwdBg: 'rgba(193,95,60,0.13)',
            muted: '#6d695e',
        };

    const formatDate = value => value && value.length === 8
        ? `${value.slice(0, 4)}/${value.slice(4, 6)}/${value.slice(6)}`
        : value;

    const escapeHtml = text => String(text).replace(/[&<>"']/g, ch => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[ch]));

    let activeRange = '0';
    let activeScale = 'value';
    const instances = [];

    const makeGradient = (top, bottom) => (
        echarts.graphic && echarts.graphic.LinearGradient
            ? new echarts.graphic.LinearGradient(0, 0, 0, 1, [
                { offset: 0, color: top },
                { offset: 1, color: bottom },
            ])
            : top
    );

    const lastSettled = (() => {
        for (let i = rows.length - 1; i >= 0; i -= 1) {
            if (Object.values(rows[i].results).some(r => r && r.nav != null)) return i;
        }
        return rows.length - 1;
    })();

    const forwardStartIndex = (() => {
        if (!firstForwardDate) return -1;
        return rows.findIndex(r => r.trade_date >= firstForwardDate);
    })();

    const currentStartIndex = () => {
        if (activeRange === 'forward' && forwardStartIndex >= 0) return forwardStartIndex;
        const sessions = Number(activeRange);
        return sessions ? Math.max(0, lastSettled + 1 - sessions) : 0;
    };

    const getBaseNav = (key, start) => {
        if (activeRange !== 'forward' && !Number(activeRange)) return 1.0;
        if (start <= 0) return 1.0;
        for (let i = start - 1; i >= 0; i -= 1) {
            const candidate = rows[i].results[key] ? rows[i].results[key].nav : null;
            if (candidate != null && candidate > 0) return candidate;
        }
        return 1.0;
    };

    function buildOption(metric) {
        const c = palette();
        const isDrawdown = metric === 'drawdown';
        const useLog = !isDrawdown && activeScale === 'log';
        const start = currentStartIndex();
        const rebase = activeRange === 'forward';
        const includeAnchor = rebase && start > 0;
        const visibleRows = includeAnchor ? rows.slice(start - 1) : rows.slice(start);
        const visibleDates = visibleRows.map(row => row.trade_date);
        const sparseSeries = visibleRows.length <= 5;
        const boundary = (!rebase && visibleDates.includes(firstForwardDate))
            ? [{
                xAxis: firstForwardDate,
                name: '样本外起点',
                lineStyle: { color: c.fwdLine, width: 1.5, type: 'dashed', opacity: 0.9 },
                label: {
                    show: true,
                    formatter: '样本外起点',
                    position: 'insideEndTop',
                    align: 'right',
                    color: c.fwdLine,
                    backgroundColor: c.fwdBg,
                    padding: [3, 8],
                    borderRadius: 999,
                    fontSize: 11,
                    fontWeight: 600,
                    distance: 6,
                },
            }]
            : [];

        return {
            animationDuration: 360,
            animationEasing: 'cubicOut',
            tooltip: {
                trigger: 'axis',
                confine: true,
                enterable: false,
                alwaysShowContent: false,
                axisPointer: { type: 'line' },
                formatter(params) {
                    if (!Array.isArray(params) || !params.length) return '';
                    const rawDate = params[0].axisValue;
                    const isFwd = Boolean(firstForwardDate && rawDate >= firstForwardDate);
                    const phaseTag = firstForwardDate
                        ? `<span style="margin-left:8px;font-size:10.5px;padding:1px 6px;border-radius:999px;background:${isFwd ? c.fwdBg : 'rgba(128,128,128,0.14)'};color:${isFwd ? c.fwdLine : c.muted};font-weight:600;">${isFwd ? '样本外' : '历史回放'}</span>`
                        : '';
                    const lines = params.map(item => {
                        const val = item.value;
                        const text = (val == null || val === '-')
                            ? '—'
                            : `${Number(val).toFixed(isDrawdown ? 2 : 4)}${isDrawdown ? '%' : ''}`;
                        const color = item.color || c.renaissance;
                        return `<div style="display:flex;align-items:center;justify-content:space-between;gap:14px;margin-top:4px;">
                            <span style="display:inline-flex;align-items:center;gap:6px;">
                                <span style="width:8px;height:8px;border-radius:50%;background:${color};display:inline-block;"></span>
                                <span>${escapeHtml(item.seriesName)}</span>
                            </span>
                            <strong style="font-variant-numeric:tabular-nums;">${text}</strong>
                        </div>`;
                    }).join('');
                    return `<div style="min-width:155px;">
                        <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:4px;font-weight:600;font-variant-numeric:tabular-nums;">
                            <span>${escapeHtml(formatDate(rawDate))}</span>${phaseTag}
                        </div>${lines}
                    </div>`;
                },
            },
            legend: {
                top: 0,
                left: 6,
                itemWidth: 16,
                itemHeight: 3,
                itemGap: 18,
                icon: 'rect',
                data: strategies.map(key => names[key]),
            },
            grid: { top: 42, right: 16, left: 10, bottom: 20, containLabel: true },
            xAxis: {
                type: 'category',
                data: visibleDates,
                boundaryGap: sparseSeries,
                axisLabel: {
                    hideOverlap: true,
                    margin: 10,
                    formatter: value => formatDate(value).slice(2),
                },
            },
            yAxis: {
                type: useLog ? 'log' : 'value',
                scale: true,
                max: isDrawdown ? 0 : undefined,
                axisLabel: {
                    formatter: value => {
                        if (isDrawdown) return `${Number(value).toFixed(0)}%`;
                        return Number(value) >= 10 ? Number(value).toFixed(1) : Number(value).toFixed(2);
                    },
                },
            },
            series: strategies.map((key, index) => {
                const lineColor = c[key] || c.renaissance;
                const areaColor = key === 'enlightenment'
                    ? (isDrawdown ? makeGradient(c.ddEnlTop, c.ddEnlBot) : makeGradient(c.enlAreaTop, c.enlAreaBot))
                    : (isDrawdown ? makeGradient(c.ddRenTop, c.ddRenBot) : makeGradient(c.renAreaTop, c.renAreaBot));
                return {
                    name: names[key],
                    type: 'line',
                    showSymbol: sparseSeries,
                    symbol: 'circle',
                    symbolSize: 6,
                    emphasis: { lineStyle: { width: 2.8 } },
                    lineStyle: { color: lineColor, width: 2.4, type: index ? 'dashed' : 'solid' },
                    itemStyle: { color: lineColor },
                    areaStyle: { color: areaColor },
                    markLine: index === 0 ? {
                        silent: true,
                        symbol: 'none',
                        label: { show: false },
                        lineStyle: { color: c.baseLine, width: 1, type: 'dotted' },
                        data: isDrawdown ? boundary : [{ yAxis: 1 }, ...boundary],
                    } : undefined,
                    data: (() => {
                        const baseNav = rebase ? getBaseNav(key, start) : 1.0;
                        let peak = 1.0;
                        return visibleRows.map((row, rowIdx) => {
                            if (includeAnchor && rowIdx === 0) {
                                return isDrawdown ? 0 : 1.0;
                            }
                            const item = row.results[key];
                            if (!item) return null;
                            if (!rebase) {
                                const value = item[metric];
                                if (value == null) return null;
                                if (useLog && value <= 0) return null;
                                return value * (isDrawdown ? 100 : 1);
                            }
                            const rawNav = item.nav;
                            if (rawNav == null) return null;
                            const normNav = rawNav / baseNav;
                            if (normNav > peak) peak = normNav;
                            if (isDrawdown) return (normNav / peak - 1) * 100;
                            if (useLog && normNav <= 0) return null;
                            return normNav;
                        });
                    })(),
                };
            }),
        };
    }

    function updateKpis() {
        const start = currentStartIndex();
        const sessions = Number(activeRange);
        const labelText = activeRange === 'forward'
            ? '样本外累计净收益'
            : (sessions ? `近${sessions}日累计净收益` : '全区间累计净收益');
        for (const card of document.querySelectorAll('[data-strategy-series]')) {
            if (card.dataset.kpiLock === '1') continue;
            const key = card.dataset.strategySeries;
            const baseNav = getBaseNav(key, start);
            let lastNav = null;
            let peak = baseNav > 0 ? baseNav : 0;
            let maxDd = 0;
            let hasPoint = false;
            for (let i = start; i <= lastSettled; i += 1) {
                const item = rows[i] && rows[i].results[key];
                if (!item || item.nav == null) continue;
                hasPoint = true;
                lastNav = item.nav;
                if (lastNav > peak) peak = lastNav;
                if (peak > 0) {
                    const dd = lastNav / peak - 1;
                    if (dd < maxDd) maxDd = dd;
                }
            }
            if (!hasPoint) continue;
            const ret = baseNav > 0 ? (lastNav / baseNav - 1) : null;
            const displayNav = (activeRange === 'forward' && baseNav > 0) ? (lastNav / baseNav) : lastNav;
            const retEl = card.querySelector('[data-kpi-ret]');
            const mddEl = card.querySelector('[data-kpi-mdd]');
            const navEl = card.querySelector('[data-kpi-nav]');
            const eqEl = card.querySelector('[data-kpi-equity]');
            const lblEl = card.querySelector('[data-kpi-label]');
            if (retEl) {
                retEl.textContent = ret == null ? '—' : `${ret >= 0 ? '+' : ''}${(ret * 100).toFixed(2)}%`;
                retEl.classList.toggle('is-pos', ret != null && ret > 0);
                retEl.classList.toggle('is-neg', ret != null && ret < 0);
            }
            if (mddEl) mddEl.textContent = `${(maxDd * 100).toFixed(2)}%`;
            if (navEl) navEl.textContent = displayNav.toFixed(4);
            if (eqEl) eqEl.textContent = `${(displayNav * 200).toLocaleString('en-US', { minimumFractionDigits: 1, maximumFractionDigits: 1 })} 万`;
            if (lblEl) lblEl.textContent = labelText;
        }
    }

    function refreshAll(notMerge) {
        instances.forEach(({ chart, metric }) => {
            chart.setOption(buildOption(metric), Boolean(notMerge));
        });
    }

    for (const metric of ['nav', 'drawdown']) {
        const container = document.getElementById(`comparison-${metric}`);
        if (!container || rows.length === 0) continue;
        const chart = echarts.init(container);
        chart.setOption(buildOption(metric));
        instances.push({ chart, metric });
        new ResizeObserver(() => chart.resize()).observe(container);
    }

    const rangeButtons = [...document.querySelectorAll('[data-comparison-range]')];
    for (const button of rangeButtons) {
        button.addEventListener('click', () => {
            activeRange = button.dataset.comparisonRange || '0';
            rangeButtons.forEach(item => item.setAttribute('aria-pressed', String(item === button)));
            refreshAll(true);
            updateKpis();
        });
    }

    const scaleButtons = [...document.querySelectorAll('[data-comparison-scale]')];
    for (const button of scaleButtons) {
        button.addEventListener('click', () => {
            activeScale = button.dataset.comparisonScale === 'log' ? 'log' : 'value';
            scaleButtons.forEach(item => item.setAttribute('aria-pressed', String(item === button)));
            refreshAll(true);
        });
    }

    // Keep gradients and marker badges synchronized when toggling light/dark theme.
    if (instances.length && typeof MutationObserver !== 'undefined') {
        new MutationObserver(() => refreshAll(true)).observe(document.documentElement, {
            attributes: true,
            attributeFilter: ['data-theme'],
        });
    }

    // Optional detail table filter pills (all / same / split / forward).
    const filterButtons = [...document.querySelectorAll('[data-detail-filter]')];
    const detailRows = [...document.querySelectorAll('#comparison-details tbody tr')];
    const countEl = document.querySelector('[data-detail-count]');
    for (const button of filterButtons) {
        button.addEventListener('click', () => {
            const mode = button.dataset.detailFilter;
            let visible = 0;
            for (const tr of detailRows) {
                const show = mode === 'all'
                    || (mode === 'forward' ? tr.dataset.phase === 'forward' : tr.dataset.agree === mode);
                tr.hidden = !show;
                if (show) visible += 1;
            }
            if (countEl) countEl.textContent = `${visible} 日`;
            filterButtons.forEach(item => item.setAttribute('aria-pressed', String(item === button)));
        });
    }
}
