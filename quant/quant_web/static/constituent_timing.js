(() => {
    const data = document.getElementById('constituentTimingData');
    if (!data || typeof echarts === 'undefined') return;
    const {history, pools, shown} = JSON.parse(data.textContent);
    const shortNames = {'000300': '沪深300', '000905': '中证500', '000852': '中证1000'};
    const singleColors = {
        spot: '#4da6ff',      // 主策略净值
        reference: '#2ed573', // 全市场基准
    };
    const multiColors = {
        '000300': {spot: '#4da6ff', reference: '#8c7ae6'},
        '000905': {spot: '#ff9f43', reference: '#ff6b81'},
        '000852': {spot: '#2ed573', reference: '#18dcff'},
    };
    const finished = history.filter(day => shown.some(code => !day.pools[code].pending));
    if (!finished.length) return;
    const start = {date_raw: finished[0].signal_date_raw, date: finished[0].signal_date};
    const dates = [start, ...finished];
    const isComparison = shown.length > 1;
    const isDark = document.documentElement.getAttribute('data-theme') === 'dark';
    const themeName = isDark ? 'kq-dark' : 'kq-light';

    for (const [id, field, origin, suffix] of [
        ['constituentNavChart', 'nav', 1, ''],
        ['constituentDrawdownChart', 'drawdown', 0, '%'],
    ]) {
        const el = document.getElementById(id);
        const chart = echarts.init(el, themeName);
        const legend = {
            type: 'plain',
            top: 0,
            icon: 'roundRect',
            itemWidth: 16,
            itemHeight: 8,
            itemGap: 14,
            selected: {},
        };
        const series = shown.flatMap(code => {
            const palette = isComparison ? multiColors[code] : singleColors;
            const items = [{
                name: isComparison ? `${shortNames[code]} 策略` : `${shortNames[code]} 策略净值`,
                type: 'line', connectNulls: false, showSymbol: false,
                data: [origin, ...finished.map(day => day.pools[code][field])],
                lineStyle: {width: 2.5, type: 'solid', color: palette.spot},
                itemStyle: {color: palette.spot},
            }];
            const refName = isComparison ? `${shortNames[code]} 全市场基准` : '全市场信号基准';
            if (isComparison) legend.selected[refName] = false;
            items.push({
                name: refName, type: 'line', connectNulls: false, showSymbol: false,
                data: [origin, ...finished.map(day => day.pools[code]['reference_' + field])],
                lineStyle: {width: 1.8, type: 'dashed', color: palette.reference},
                itemStyle: {color: palette.reference},
            });
            return items;
        });
        chart.setOption({
            backgroundColor: 'transparent',
            tooltip: {trigger: 'axis', valueFormatter: value => value == null ? '—' : Number(value).toFixed(suffix ? 2 : 4) + suffix},
            legend,
            grid: {left: '3%', right: '4%', top: isComparison ? 64 : 46, bottom: '8%', containLabel: true},
            xAxis: {type: 'category', boundaryGap: false, data: dates.map(day => day.date), axisLabel: {rotate: 30}},
            yAxis: suffix ? {type: 'value', max: 0, axisLabel: {formatter: '{value}%'}} : {type: 'value', scale: true},
            series,
        });
        if (typeof registerChartTimeRange === 'function') registerChartTimeRange(chart, dates);
        window.addEventListener('resize', () => chart.resize());
    }
})();
