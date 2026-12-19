// =============================================
// FGI Web Frontend — ECharts Configurations
// =============================================

// 工具：如果已存在实例，先 dispose 释放内存
function _disposeIfExists(id) {
  const existing = getChart(id);
  if (existing) {
    existing.dispose();
    unregisterChart(id);
  }
}

// FGI 分区阈值（与 main.js 的 FGI_ZONES 一致）
const FGI_THRESHOLDS = [20, 40, 60, 80];

// 阈值参考线：curve 上跨区间的位置比分数本身更有解读价值
function _thresholdMarkLines() {
  return FGI_THRESHOLDS.map(v => ({
    yAxis: v,
    label: { formatter: String(v), position: 'end', color: '#9ca3af', fontSize: 10 },
    lineStyle: { color: '#e5e7eb', type: 'dashed', width: 1 },
  }));
}

// ── FGI + 上证综指 History Chart (initialized once) ──
function initHistoryChart(history) {
  const dom = document.getElementById('history-chart');
  if (!dom) return;
  _disposeIfExists('history');
  const chart = echarts.init(dom);
  registerChart('history', chart);

  const dates = history.map(d => d.date);
  const fgiVals = history.map(d => d.FGI_final);
  const closeVals = history.map(d => d.close);

  const closeFiltered = closeVals.filter(v => v != null);
  const closeMin = Math.min(...closeFiltered);
  const closeMax = Math.max(...closeFiltered);

  const option = {
    tooltip: {
      trigger: 'axis',
      formatter: params => {
        let html = `<strong>${params[0].axisValue}</strong>`;
        params.forEach(p => {
          if (p.seriesName === 'FGI') {
            const z = getZone(p.value);
            html += `<br/>FGI: <strong style="color:${z.color}">${p.value.toFixed(1)}</strong> (${z.label})`;
          } else if (p.seriesName === '上证综指') {
            html += `<br/>上证综指: <strong>${p.value.toFixed(0)}</strong>`;
          }
        });
        return html;
      }
    },
    legend: { data: ['FGI', '上证综指'], bottom: 5, left: 'center', icon: 'line', itemWidth: 20 },
    grid: { left: 45, right: 55, top: 10, bottom: 55 },
    xAxis: {
      type: 'category', data: dates, boundaryGap: false,
      axisLabel: { fontSize: 11, interval: 'auto', rotate: 0, color: '#6b7280' },
    },
    yAxis: [
      {
        type: 'value', min: 0, max: 100,
        splitLine: { lineStyle: { type: 'dashed', color: '#e0e0e0' } },
        axisLabel: { color: '#6b7280', fontSize: 11 },
        name: 'FGI', nameTextStyle: { color: '#6b7280', fontSize: 11 },
      },
      {
        type: 'value',
        min: Math.floor(closeMin / 500) * 500,
        max: Math.ceil(closeMax / 500) * 500,
        splitLine: { show: false },
        axisLabel: { color: '#6b7280', fontSize: 11 },
        name: '上证综指', nameTextStyle: { color: '#6b7280', fontSize: 11 },
      },
    ],
    dataZoom: [
      { type: 'inside', start: 70, end: 100 },
      { type: 'slider', show: true, height: 22, bottom: 28, start: 70, end: 100 },
    ],
    series: [
      {
        id: 'fgi',
        name: 'FGI',
        type: 'line',
        yAxisIndex: 0,
        data: fgiVals.map(v => ({
          value: v,
          itemStyle: { color: v != null ? zoneColor(v) : '#ccc' },
        })),
        smooth: true,
        symbol: 'none',
        lineStyle: { width: 2 },
        areaStyle: {
          color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
            { offset: 0, color: 'rgba(100,100,100,0.15)' },
            { offset: 1, color: 'rgba(100,100,100,0.02)' },
          ])
        },
        markLine: {
          silent: true,
          symbol: 'none',
          label: { position: 'end' },
          data: _thresholdMarkLines(),
        },
        markPoint: {
          data: history
            .filter(d => d.FGI_final != null && (d.FGI_final <= 20 || d.FGI_final >= 80))
            .map(d => ({
              name: d.date,
              coord: [d.date, d.FGI_final],
              value: d.FGI_final.toFixed(1),
              itemStyle: { color: d.FGI_final <= 20 ? '#d32f2f' : '#2e7d32' },
              symbol: 'diamond',
              symbolSize: 10,
            })),
          symbolSize: 10,
          label: { show: false },
        },
      },
      {
        id: 'shanghai',
        name: '上证综指',
        type: 'line',
        yAxisIndex: 1,
        data: closeVals,
        smooth: true,
        symbol: 'none',
        lineStyle: { width: 1.5, color: '#e65100' },
        areaStyle: {
          color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
            { offset: 0, color: 'rgba(230,81,0,0.10)' },
            { offset: 1, color: 'rgba(230,81,0,0.01)' },
          ])
        },
      },
    ],
  };
  chart.setOption(option);
}

// ── Update mark line on history chart (debounced) ──
let _markLineTimer = null;
function _updateHistoryMarkLine(dateStr) {
  if (_markLineTimer) clearTimeout(_markLineTimer);
  _markLineTimer = setTimeout(() => {
    _markLineTimer = null;
    const chart = getChart('history');
    if (!chart) return;
    const idx = state.history.findIndex(d => d.date === dateStr);
    if (idx < 0) return;

    chart.setOption({
      series: [
        { id: 'fgi',
          markLine: {
            silent: true,
            symbol: 'none',
            animation: false,
            // setOption 会整体替换 markLine.data，所以阈值线必须一起带上，
            // 否则选中日期后 20/40/60/80 参考线消失。
            data: [
              ..._thresholdMarkLines(),
              {
              xAxis: idx,
              label: {
                formatter: `⬅ ${dateStr}`,
                position: 'start',
                color: '#ff9800',
                fontSize: 11,
                fontWeight: 'bold',
              },
              lineStyle: { color: '#ff9800', type: 'dashed', width: 2 },
              },
            ],
          },
        },
      ],
    }, { lazyUpdate: true });
  }, 100);
}

// ── Radar (re-renderable) ──
function initRadarChart(dimensions) {
  const dom = document.getElementById('radar-chart');
  if (!dom) return;
  _disposeIfExists('radar');
  const chart = echarts.init(dom);
  registerChart('radar', chart);

  const indicatorNames = { momentum: '动量', sentiment: '情绪', valuation: '估值', volatility: '波动率', funding: '资金' };
  const keys = Object.keys(indicatorNames);
  const indicator = keys.map(k => ({ name: indicatorNames[k], max: 100 }));
  // 缺失维度必须保持 null：`|| 0` 会把「无数据」画成 0 分，看起来像「极度恐惧」，
  // 这是直接的数据失真（docs/audits/full-review-2026-11-18.md P0-6）。
  const data = keys.map(k => {
    const v = dimensions ? dimensions[k] : null;
    return v == null ? null : v;
  });
  const missing = keys.filter((k, i) => data[i] == null).map(k => indicatorNames[k]);

  chart.setOption({
    tooltip: {
      trigger: 'item',
      formatter: () => keys.map((k, i) =>
        `${indicatorNames[k]}: ${data[i] == null ? '暂无数据' : data[i].toFixed(1)}`
      ).join('<br/>'),
    },
    radar: {
      indicator,
      center: ['50%', '50%'],
      radius: '65%',
      axisName: { color: '#6b7280', fontSize: 11 },
    },
    series: [{
      type: 'radar',
      data: [{ value: data, name: '当前', areaStyle: { color: 'rgba(25, 118, 210, 0.2)' }, lineStyle: { color: '#1976d2', width: 2 }, itemStyle: { color: '#1976d2' }, symbolSize: 5 }],
    }],
  });

  // 明确写出缺哪几维，不依赖渲染器对 null 的处理方式
  if (missing.length) {
    chart.setOption({
      graphic: [{
        type: 'text',
        left: 'center',
        bottom: 0,
        style: { text: `无数据：${missing.join('、')}`, fill: '#6b7280', fontSize: 11 },
      }],
    });
  }
}

// ── Indicator Bars (re-renderable) ──
function initIndicatorChart(scores, statuses, extremeSignals) {
  const dom = document.getElementById('indicator-chart');
  if (!dom) return;
  _disposeIfExists('indicator');
  const chart = echarts.init(dom);
  registerChart('indicator', chart);

  const names = { M1: '涨停板数', M2: '散户意愿', M3: '偏离60日线', M4: '创业板活跃', S2: '股吧热度', S3: '封单量', V1: '风险溢价', V2: 'ERP 偏离', V4: '期权隐含波动率', F1: '融资余额', F2: '基金仓位', F3: '主力偏好' };
  const indDim = { M1: '动量', M2: '动量', M3: '动量', M4: '动量', S2: '情绪', S3: '情绪', V1: '估值', V2: '估值', V4: '波动率', F1: '资金', F2: '资金', F3: '资金' };
  const indOrder = ['M1','M2','M3','M4','S2','S3','V1','V2','V4','F1','F2','F3'];
  const vals = indOrder.map(k => (scores && scores[k] != null) ? scores[k] : null);

  const extremeSet = new Set();
  if (extremeSignals) {
    (extremeSignals.high || []).forEach(e => extremeSet.add(e[0]));
    (extremeSignals.low || []).forEach(e => extremeSet.add(e[0]));
  }

  const colors = vals.map(v => {
    if (v == null) return '#ccc';
    if (v >= 80) return '#2e7d32';
    if (v <= 20) return '#d32f2f';
    return '#1976d2';
  });

  const legend = document.getElementById('indicator-legend');
  if (legend) {
    legend.innerHTML = indOrder.map((k, i) => {
      const st = (statuses && statuses[k]) || 'normal';
      const v = vals[i];
      return `<span class="indicator-chip${st !== 'normal' ? ' ' + escapeHtml(st) : ''}"><b>${escapeHtml(indDim[k])} · ${escapeHtml(names[k])}</b><em>${escapeHtml(k)} · ${v != null ? v.toFixed(1) : '--'}</em></span>`;
    }).join('');
  }

  chart.setOption({
    tooltip: {
      trigger: 'axis',
      formatter: params => {
        const p = params[0];
        const key = indOrder[p.dataIndex];
        const st = (statuses && statuses[key]) || 'normal';
        const stLabel = st !== 'normal' ? ` (${st})` : '';
        return `<strong>${indDim[key] || ''} · ${names[key] || p.name}</strong>（${key}）<br/>得分: <strong>${p.value != null ? p.value.toFixed(1) : '--'}</strong>${stLabel}`;
      }
    },
    grid: { left: 70, right: 20, top: 8, bottom: 30 },
    xAxis: {
      type: 'category',
      data: indOrder.map(k => `${k}`),
      axisLabel: { fontSize: 11, interval: 0, fontWeight: 600, color: '#556074' },
    },
    yAxis: { type: 'value', min: 0, max: 100, splitLine: { lineStyle: { type: 'dashed', color: '#e0e0e0' } } },
    series: [{
      type: 'bar',
      data: vals.map((v, i) => ({
        value: v,
        itemStyle: {
          color: colors[i],
          borderColor: extremeSet.has(indOrder[i]) ? '#000' : 'transparent',
          borderWidth: extremeSet.has(indOrder[i]) ? 2 : 0,
        },
      })),
      barWidth: '60%',
      markLine: {
        silent: true,
        data: [
          { yAxis: 85, label: { formatter: '85 ⬆', color: '#2e7d32', fontSize: 9 }, lineStyle: { color: '#2e7d32', type: 'dashed' } },
          { yAxis: 15, label: { formatter: '15 ⬇', color: '#d32f2f', fontSize: 9 }, lineStyle: { color: '#d32f2f', type: 'dashed' } },
        ],
      },
    }],
  });
}

// ── Distribution (re-renderable) ──
function initDistributionChart(history, currentFgi, dateStr) {
  const dom = document.getElementById('distribution-chart');
  if (!dom) return;
  _disposeIfExists('distribution');
  const chart = echarts.init(dom);
  registerChart('distribution', chart);

  const bucketSize = 5;
  const buckets = Array(20).fill(0);
  history.forEach(d => {
    if (d.FGI_final != null) {
      const idx = Math.min(Math.floor(d.FGI_final / bucketSize), 19);
      buckets[idx]++;
    }
  });
  const labels = buckets.map((_, i) => `${i * bucketSize}-${(i+1) * bucketSize}`);
  const currentBucket = currentFgi != null ? Math.min(Math.floor(currentFgi / bucketSize), 19) : -1;
  const barColors = buckets.map((_, i) => i === currentBucket ? '#ff9800' : '#1976d2');

  chart.setOption({
    tooltip: {
      trigger: 'axis',
      formatter: params => {
        const p = params[0];
        const extra = p.dataIndex === currentBucket ? `<br/>⬅ ${dateStr}` : '';
        return `${p.axisValue} 分位<br/>交易日: <strong>${p.value}</strong>${extra}`;
      }
    },
    grid: { left: 45, right: 10, top: 5, bottom: 30 },
    xAxis: {
      type: 'category', data: labels,
      axisLabel: { fontSize: 11, interval: 1, rotate: 45, color: '#6b7280' },
    },
    yAxis: { type: 'value', splitLine: { lineStyle: { type: 'dashed', color: '#e0e0e0' } } },
    series: [{
      type: 'bar',
      data: buckets.map((v, i) => ({ value: v, itemStyle: { color: barColors[i] } })),
      barWidth: '90%',
    }],
  });
}

// ── Trend Explorer (initialized once) ──
function initTrendChart(indicatorsHistory) {
  const dom = document.getElementById('trend-chart');
  if (!dom) return;
  _disposeIfExists('trend');
  const chart = echarts.init(dom);
  registerChart('trend', chart);

  if (!indicatorsHistory || !indicatorsHistory.indicators) return;

  const dimNames = { momentum: '动量', sentiment: '情绪', valuation: '估值', volatility: '波动率', funding: '资金' };
  const dimIndicators = { momentum: ['M1','M2','M3','M4'], sentiment: ['S2','S3'], valuation: ['V1','V2'], volatility: ['V4'], funding: ['F1','F2','F3'] };
  const indNames = { M1:'动量 · 涨停板数',M2:'动量 · 散户意愿',M3:'动量 · 偏离60日线',M4:'动量 · 创业板活跃',S2:'情绪 · 股吧热度',S3:'情绪 · 封单量',V1:'估值 · 风险溢价',V2:'估值 · ERP 偏离',V4:'波动率 · 期权隐含波动率',F1:'资金 · 融资余额',F2:'资金 · 基金仓位',F3:'资金 · 主力偏好' };

  const trendType = document.getElementById('trend-type');
  const trendSeries = document.getElementById('trend-series');

  function populateSeries() {
    trendSeries.innerHTML = '';
    if (trendType.value === 'dimension') {
      Object.keys(dimNames).forEach(k => {
        const opt = document.createElement('option');
        opt.value = k; opt.textContent = dimNames[k];
        trendSeries.appendChild(opt);
      });
    } else {
      Object.keys(indNames).forEach(k => {
        const opt = document.createElement('option');
        opt.value = k; opt.textContent = indNames[k];
        trendSeries.appendChild(opt);
      });
    }
  }

  function updateChart() {
    const type = trendType.value;
    const series = trendSeries.value;

    let dataPoints = [];
    if (type === 'dimension' && dimIndicators[series]) {
      const indKeys = dimIndicators[series];
      const indMaps = {};
      indKeys.forEach(k => {
        const arr = indicatorsHistory.indicators[k];
        if (arr) {
          arr.forEach(d => {
            if (!indMaps[d.date]) indMaps[d.date] = [];
            indMaps[d.date].push(d.value);
          });
        }
      });
      dataPoints = Object.entries(indMaps)
        .map(([date, vals]) => ({ date, value: vals.reduce((a,b) => a + b, 0) / vals.length }))
        .filter(d => d.value != null)
        .sort((a, b) => a.date.localeCompare(b.date));
    } else if (type === 'indicator') {
      const arr = indicatorsHistory.indicators[series];
      if (arr) dataPoints = arr;
    }

    if (!dataPoints.length) return;

    chart.setOption({
      tooltip: { trigger: 'axis', formatter: p => `<strong>${p[0].axisValue}</strong><br/>${p[0].seriesName}: <strong>${p[0].value.toFixed(1)}</strong>` },
      grid: { left: 45, right: 15, top: 5, bottom: 40 },
      xAxis: { type: 'category', data: dataPoints.map(d => d.date), boundaryGap: false, axisLabel: { fontSize: 11, interval: 'auto', color: '#6b7280' } },
      yAxis: { type: 'value', min: 0, max: 100, splitLine: { lineStyle: { type: 'dashed', color: '#e0e0e0' } } },
      dataZoom: [
        { type: 'inside', start: 60, end: 100 },
        { type: 'slider', show: true, height: 15, bottom: 5, start: 60, end: 100 },
      ],
      series: [{
        type: 'line',
        data: dataPoints.map(d => d.value),
        smooth: true,
        symbol: 'none',
        lineStyle: { width: 2, color: '#1976d2' },
        areaStyle: { color: 'rgba(25, 118, 210, 0.1)' },
      }],
    });
  }

  trendType.addEventListener('change', () => { populateSeries(); updateChart(); });
  trendSeries.addEventListener('change', updateChart);
  populateSeries();
  updateChart();
}

// ── Click handler on history chart to switch date (debounced) ──
function enableHistoryChartClick() {
  const chart = getChart('history');
  if (!chart) return;

  let _clickTimer = null;
  chart.on('click', params => {
    if (params.componentType === 'series') {
      const dateStr = params.name;
      if (dateStr && state.allDatesIndex[dateStr]) {
        if (_clickTimer) clearTimeout(_clickTimer);
        _clickTimer = setTimeout(() => switchToDate(dateStr), 150);
      }
    }
  });
}
