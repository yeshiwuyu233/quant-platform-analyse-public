/* ═══════════════════════════════════════════════════════════════════════
   Quant Platform — Warm Editorial ECharts Theme
   Transparent backgrounds, ink-toned axes, and a muted paper palette.
   Legacy Bootstrap hues hard-coded in charts.js are remapped on the fly.
   ═══════════════════════════════════════════════════════════════════════ */
(function () {
    'use strict';

    if (typeof window === 'undefined' || typeof window.echarts === 'undefined') return;
    const echarts = window.echarts;

    const PALETTE = {
        light: ['#1e6fd9', '#e67e22', '#1b9e5a', '#d63031', '#8e44ad', '#0097a7', '#c29200', '#e84393', '#2d3436'],
        dark: ['#4da6ff', '#ff9f43', '#2ed573', '#ff6b81', '#c56cf0', '#18dcff', '#ffd32a', '#ff7f50', '#7bed9f'],
    };

    function tokens(mode) {
        const dark = mode === 'dark';
        return {
            dark,
            ink: dark ? '#f3f5f8' : '#1b1d21',
            ink2: dark ? '#c8cdd6' : '#4a4e57',
            ink3: dark ? '#9aa2b1' : '#6b7280',
            inactive: dark ? 'rgba(255,255,255,0.26)' : 'rgba(0,0,0,0.26)',
            axis: dark ? 'rgba(240,234,220,0.18)' : 'rgba(40,34,24,0.18)',
            split: dark ? 'rgba(240,234,220,0.08)' : 'rgba(40,34,24,0.08)',
            tipBg: dark ? 'rgba(30,33,39,0.97)' : 'rgba(255,255,255,0.97)',
            tipBorder: dark ? 'rgba(255,255,255,0.16)' : 'rgba(40,34,24,0.16)',
            palette: dark ? PALETTE.dark : PALETTE.light,
        };
    }

    function buildTheme(mode) {
        const t = tokens(mode);
        const axis = {
            axisLine: { show: true, lineStyle: { color: t.axis } },
            axisTick: { show: false },
            axisLabel: { color: t.ink3, fontSize: 11 },
            splitLine: { show: true, lineStyle: { color: [t.split], type: 'dashed' } },
            splitArea: { show: false },
            nameTextStyle: { color: t.ink3 },
        };
        return {
            color: t.palette,
            backgroundColor: 'transparent',
            textStyle: {
                color: t.ink2,
                fontFamily: '-apple-system, BlinkMacSystemFont, "Inter", "PingFang SC", sans-serif',
            },
            title: { textStyle: { color: t.ink, fontWeight: 600 }, subtextStyle: { color: t.ink3 } },
            legend: {
                type: 'plain',
                icon: 'roundRect',
                itemWidth: 16,
                itemHeight: 8,
                itemGap: 14,
                textStyle: { color: t.ink, fontSize: 13, fontWeight: 500 },
                inactiveColor: t.inactive,
                pageTextStyle: { color: t.ink2 },
            },
            tooltip: {
                backgroundColor: t.tipBg,
                borderColor: t.tipBorder,
                borderWidth: 1,
                padding: [8, 12],
                textStyle: { color: t.ink, fontSize: 12 },
                extraCssText: 'border-radius:8px;box-shadow:0 8px 24px rgba(40,34,24,0.12);',
                axisPointer: {
                    lineStyle: { color: t.axis, width: 1, type: 'dashed' },
                    crossStyle: { color: t.axis, width: 1 },
                },
            },
            categoryAxis: axis,
            valueAxis: axis,
            logAxis: axis,
            timeAxis: axis,
            line: { symbolSize: 5, lineStyle: { width: 2 } },
            bar: { itemStyle: { borderRadius: [3, 3, 0, 0] } },
            dataZoom: {
                backgroundColor: 'transparent',
                dataBackgroundColor: t.split,
                fillerColor: t.dark ? 'rgba(217,119,87,0.14)' : 'rgba(193,95,60,0.1)',
                borderColor: t.axis,
                handleColor: t.palette[0],
                textStyle: { color: t.ink3 },
            },
            pie: { label: { color: t.ink2 }, itemStyle: { borderColor: 'transparent' } },
        };
    }

    echarts.registerTheme('kq-light', buildTheme('light'));
    echarts.registerTheme('kq-dark', buildTheme('dark'));

    function currentMode() {
        return document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
    }

    // Legacy Bootstrap hues → warm editorial palette (by role)
    function legacyMap(mode) {
        const p = tokens(mode).palette;
        const opposite = mode === 'dark' ? PALETTE.light : PALETTE.dark;
        return {
            ...Object.fromEntries(opposite.map((color, index) => [color.slice(1), p[index]])),
            '0d6efd': p[0], '0a58ca': p[0], '0a84ff': p[0], '0071e3': p[0],
            'ffc107': p[3], 'f6c453': p[3],
            '198754': p[2], '157347': p[2], '20c997': p[5],
            'dc3545': p[6], '6f42c1': p[4], '0dcaf0': p[1],
            'e68bc8': p[6], 'f783ac': p[6], 'adb5bd': tokens(mode).ink3,
        };
    }

    function hexToRgb(hex) {
        const h = hex.replace('#', '');
        return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
    }

    function remapColor(str, map) {
        if (typeof str !== 'string') return str;
        const s = str.trim().toLowerCase();
        if (s[0] === '#' && s.length === 7 && map[s.slice(1)]) return map[s.slice(1)];
        const m = s.match(/^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([\d.]+))?\s*\)$/);
        if (m) {
            const key = m.slice(1, 4).map(part => Number(part).toString(16).padStart(2, '0')).join('');
            if (map[key]) {
                const [r, g, b] = hexToRgb(map[key]);
                return m[4] !== undefined ? `rgba(${r},${g},${b},${m[4]})` : `rgb(${r},${g},${b})`;
            }
        }
        return str;
    }

    const COLOR_KEYS = new Set(['color', 'borderColor', 'shadowColor', 'textBorderColor', 'backgroundColor']);

    function walk(node, map, depth) {
        if (!node || depth > 9) return node;
        if (Array.isArray(node)) {
            if (node.length > 400 && typeof node[0] !== 'object') return node;
            for (let i = 0; i < node.length; i++) {
                const v = node[i];
                if (typeof v === 'string') node[i] = remapColor(v, map);
                else if (v && typeof v === 'object') walk(v, map, depth + 1);
            }
            return node;
        }
        if (typeof node === 'object') {
            Object.keys(node).forEach((k) => {
                const v = node[k];
                if (typeof v === 'string') {
                    if (COLOR_KEYS.has(k) || k === 'color') node[k] = remapColor(v, map);
                } else if (v && typeof v === 'object') {
                    if (k === 'data' && Array.isArray(v) && v.length > 400) return;
                    walk(v, map, depth + 1);
                }
            });
        }
        return node;
    }

    function normalizeLegends(option, dom, mode) {
        if (!option || typeof option !== 'object' || !option.legend) return;
        const t = tokens(mode);
        const list = Array.isArray(option.legend) ? option.legend : [option.legend];
        let totalItems = 0;
        list.forEach((leg) => {
            if (!leg || typeof leg !== 'object') return;
            // Always wrap legends onto multiple rows instead of hiding behind scroll arrows
            leg.type = 'plain';
            if (!leg.icon) leg.icon = 'roundRect';
            leg.itemWidth = leg.itemWidth || 16;
            leg.itemHeight = leg.itemHeight || 8;
            leg.itemGap = leg.itemGap || 14;
            leg.inactiveColor = t.inactive;
            leg.textStyle = Object.assign({ color: t.ink, fontSize: 13, fontWeight: 500 }, leg.textStyle || {}, { color: t.ink });
            if (Array.isArray(leg.data)) totalItems += leg.data.length;
        });
        if (!totalItems && Array.isArray(option.series)) {
            totalItems = option.series.filter(s => s && s.name).length;
        }
        if (totalItems > 0 && option.grid && !Array.isArray(option.grid)) {
            const width = (dom && dom.clientWidth) ? dom.clientWidth : 900;
            const estItemWidth = width < 540 ? 135 : 155;
            const perRow = Math.max(1, Math.floor((width - 24) / estItemWidth));
            const rows = Math.ceil(totalItems / perRow);
            const neededTop = 26 + rows * 26;
            const currentTop = typeof option.grid.top === 'number' ? option.grid.top : 48;
            if (neededTop > currentTop) option.grid.top = neededTop;
        }
    }

    const tracked = new Set();
    const originalInit = echarts.init.bind(echarts);

    function hideChartTip(chart) {
        if (!chart || (chart.isDisposed && chart.isDisposed())) return;
        try {
            chart.dispatchAction({ type: 'hideTip' });
            chart.dispatchAction({ type: 'updateAxisPointer', currTrigger: 'leave' });
        } catch (_) { /* ignore */ }
    }

    function dismissAllTips(exceptDom) {
        tracked.forEach((chart) => {
            if (!chart || (chart.isDisposed && chart.isDisposed())) return;
            const dom = chart.getDom && chart.getDom();
            if (exceptDom && dom && (dom === exceptDom || dom.contains(exceptDom))) return;
            hideChartTip(chart);
        });
    }

    let globalDismissBound = false;
    function ensureGlobalDismiss() {
        if (globalDismissBound || typeof document === 'undefined') return;
        globalDismissBound = true;
        document.addEventListener('touchstart', (e) => {
            dismissAllTips(e.target);
        }, { passive: true, capture: true });
        window.addEventListener('scroll', () => dismissAllTips(null), { passive: true });
        const mainScroll = document.querySelector('.workspace-main');
        if (mainScroll) {
            mainScroll.addEventListener('scroll', () => dismissAllTips(null), { passive: true });
        }
    }

    function hasVisibleSlider(chart) {
        try {
            const opt = chart.getOption && chart.getOption();
            if (!opt || !Array.isArray(opt.dataZoom)) return false;
            return opt.dataZoom.some(z => z && z.type === 'slider' && z.show !== false);
        } catch (_) {
            return false;
        }
    }

    function bindMobileTouch(chart, dom) {
        if (!dom || dom.__kqTouchBound) return;
        dom.__kqTouchBound = true;
        dom.style.touchAction = 'pan-y';
        ensureGlobalDismiss();

        let mode = 'idle'; // idle | slider | pending | scroll | scrub
        let startX = 0;
        let startY = 0;
        let rafId = 0;
        let pendingPoint = null;

        function dispatchTip(clientX, clientY) {
            if (!chart || (chart.isDisposed && chart.isDisposed())) return;
            const rect = dom.getBoundingClientRect();
            const x = Math.max(1, Math.min(rect.width - 1, clientX - rect.left));
            const y = Math.max(1, Math.min(rect.height - 1, clientY - rect.top));
            try {
                chart.dispatchAction({ type: 'showTip', x, y });
            } catch (_) { /* ignore */ }
        }

        function scheduleTip(clientX, clientY) {
            pendingPoint = [clientX, clientY];
            if (rafId) return;
            rafId = requestAnimationFrame(() => {
                rafId = 0;
                if (pendingPoint) {
                    const [cx, cy] = pendingPoint;
                    pendingPoint = null;
                    dispatchTip(cx, cy);
                }
            });
        }

        dom.addEventListener('touchstart', (e) => {
            if (!e.touches || e.touches.length !== 1) {
                mode = 'idle';
                return;
            }
            const t = e.touches[0];
            const rect = dom.getBoundingClientRect();
            startX = t.clientX;
            startY = t.clientY;
            // Let ECharts handle bottom slider dataZoom handles directly.
            if (hasVisibleSlider(chart) && (t.clientY - rect.top) >= rect.height - 40) {
                mode = 'slider';
                return;
            }
            mode = 'pending';
        }, { capture: true, passive: true });

        dom.addEventListener('touchmove', (e) => {
            if (mode === 'idle' || mode === 'slider' || !e.touches || e.touches.length !== 1) return;
            const t = e.touches[0];
            const dx = t.clientX - startX;
            const dy = t.clientY - startY;

            if (mode === 'pending') {
                if (Math.hypot(dx, dy) < 6) return;
                if (Math.abs(dy) >= Math.abs(dx) * 1.15) {
                    mode = 'scroll';
                    hideChartTip(chart);
                } else {
                    mode = 'scrub';
                }
            }

            if (mode === 'scroll') {
                // Stop ZRender from calling preventDefault so native vertical scroll stays smooth.
                e.stopImmediatePropagation();
                return;
            }

            if (mode === 'scrub') {
                if (e.cancelable) e.preventDefault();
                e.stopImmediatePropagation();
                scheduleTip(t.clientX, t.clientY);
            }
        }, { capture: true, passive: false });

        function endTouch(e) {
            if (rafId) {
                cancelAnimationFrame(rafId);
                rafId = 0;
            }
            pendingPoint = null;
            if (mode === 'pending' && e.changedTouches && e.changedTouches.length === 1) {
                const t = e.changedTouches[0];
                const rect = dom.getBoundingClientRect();
                const x = t.clientX - rect.left;
                const y = t.clientY - rect.top;
                // Only force showTip inside the plot grid so legend taps still toggle series.
                try {
                    if (chart.containPixel && chart.containPixel('grid', [x, y])) {
                        dispatchTip(t.clientX, t.clientY);
                    }
                } catch (_) { /* ignore */ }
            }
            mode = 'idle';
        }

        dom.addEventListener('touchend', endTouch, { capture: true, passive: true });
        dom.addEventListener('touchcancel', endTouch, { capture: true, passive: true });
    }

    function applyMobileTooltipDefaults(option) {
        if (!option || typeof option !== 'object' || !option.tooltip || Array.isArray(option.tooltip)) return;
        const tip = option.tooltip;
        tip.confine = true;
        if (tip.enterable === undefined) tip.enterable = false;
        if (typeof window !== 'undefined' && window.innerWidth < 768) {
            tip.transitionDuration = 0.08;
            if (typeof tip.position !== 'function' && !Array.isArray(tip.position)) {
                tip.position = function (point, params, dom, rect, size) {
                    const viewW = size.viewSize[0];
                    const contentW = size.contentSize[0];
                    const onLeft = point[0] > viewW / 2;
                    const x = onLeft ? 8 : Math.max(8, viewW - contentW - 8);
                    return [x, 8];
                };
            }
        }
    }

    echarts.init = function (dom, theme, opts) {
        const mode = currentMode();
        const useTheme = !theme || theme === 'dark' || theme === 'light' ? `kq-${mode}` : theme;
        const chart = originalInit(dom, useTheme, opts);
        if (!chart || chart.__kqPatched) return chart;
        chart.__kqPatched = true;
        bindMobileTouch(chart, dom);

        const origSetOption = chart.setOption.bind(chart);
        chart.setOption = function (option, ...rest) {
            try {
                if (option && typeof option === 'object') {
                    walk(option, legacyMap(currentMode()), 0);
                    normalizeLegends(option, dom, currentMode());
                    applyMobileTooltipDefaults(option);
                }
            } catch (_) { /* never block rendering */ }
            return origSetOption(option, ...rest);
        };

        tracked.add(chart);
        const origDispose = chart.dispose.bind(chart);
        chart.dispose = function () {
            tracked.delete(chart);
            return origDispose();
        };
        return chart;
    };

    // Live re-skin on theme switch (axes, legends, tooltips, text)
    window.applyChartTheme = function (mode) {
        const t = tokens(mode);
        tracked.forEach((chart) => {
            if (!chart || (chart.isDisposed && chart.isDisposed())) {
                tracked.delete(chart);
                return;
            }
            try {
                const opt = chart.getOption() || {};
                const axisPatch = () => ({
                    axisLine: { lineStyle: { color: t.axis } },
                    axisLabel: { color: t.ink3 },
                    splitLine: { lineStyle: { color: [t.split] } },
                });
                const patch = {
                    backgroundColor: 'transparent',
                    color: opt.color || t.palette,
                    textStyle: { color: t.ink2 },
                    tooltip: { backgroundColor: t.tipBg, borderColor: t.tipBorder, textStyle: { color: t.ink } },
                };
                if (opt.series && opt.series.length) {
                    patch.series = opt.series.map(series => {
                        const styles = {};
                        for (const key of ['color', 'lineStyle', 'itemStyle', 'areaStyle', 'label', 'emphasis']) {
                            if (series[key] !== undefined) styles[key] = series[key];
                        }
                        return styles;
                    });
                }
                if (opt.legend && opt.legend.length) {
                    patch.legend = opt.legend.map(() => ({
                        type: 'plain',
                        textStyle: { color: t.ink, fontSize: 13, fontWeight: 500 },
                        inactiveColor: t.inactive,
                    }));
                }
                if (opt.xAxis && opt.xAxis.length) patch.xAxis = opt.xAxis.map(axisPatch);
                if (opt.yAxis && opt.yAxis.length) patch.yAxis = opt.yAxis.map(axisPatch);
                chart.setOption(patch);
            } catch (_) { /* ignore non-cartesian charts */ }
        });
    };

})();
