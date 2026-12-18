/* Deterministic charts from structured SQLite results; no model-generated numbers. */
(function (root) {
  'use strict';

  const MAX_CHARTS = 6;
  const MAX_METRICS = 3;
  const MAX_TIME_POINTS = 36;
  const MAX_CATEGORY_POINTS = 24;
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const palette = ['#0066cc', '#0d9488', '#d97706', '#7c3aed', '#16a34a', '#3b82f6', '#db2777', '#78716c'];

  const readableNames = {
    month: '月份', year: '年份', day: '日期', date: '日期', city: '城市',
    category: '商品类别', product_name: '商品名称', product_count: '商品数量',
    order_count: '订单量（单）', orders_cnt: '订单量（单）',
    valid_orders: '有效订单量（单）', revenue_cny: '销售额（元）',
    revenue_cents: '销售额（分）', profit_cny: '利润（元）',
    units: '售出件数', quantity: '数量', average_order_cents: '客单价（分）',
    avg_order_cny: '客单价（元）'
  };

  function readable(name) { const key = name.toLowerCase(); return Object.hasOwn(readableNames, key) ? readableNames[key] : name; }
  function isId(name) { return /(?:^|_)(?:id|uuid|sku|code|rank)(?:_|$)|编号|标识|排名/i.test(name); }

  function dateCoordinate(value, column = '') {
    const name = column.toLowerCase();
    const isYear = /^(?:year|年份|年)$/.test(name);
    const isMonth = /^(?:month|月份|月)$/.test(name);
    if (typeof value === 'number' && Number.isInteger(value)) {
      if (isYear && value >= 1000 && value <= 9999) return {unit: 'year', x: value};
      if (isMonth && value >= 1 && value <= 12) return {unit: 'month-number', x: value};
      return null;
    }
    if (typeof value !== 'string') return null;
    const match = /^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?$/.exec(value);
    if (!match) return null;
    const y = Number(match[1]), m = Number(match[2]), d = Number(match[3]);
    if (y < 1000 || y > 9999) return null;
    if (!match[2]) return isYear ? {unit: 'year', x: y} : null;
    if (m < 1 || m > 12) return null;
    if (!match[3]) return {unit: 'month', x: y * 12 + m - 1};
    const date = new Date(Date.UTC(y, m - 1, d));
    if (date.getUTCFullYear() !== y || date.getUTCMonth() !== m - 1 || date.getUTCDate() !== d) return null;
    return {unit: 'day', x: date.getTime() / 86400000};
  }

  function valueDomain(points) {
    const values = points.map(p => p.value).filter(Number.isFinite);
    let low = Math.min(0, ...values), high = Math.max(0, ...values);
    if (low === high) high = low + 1;
    return [low, high];
  }

  function niceStep(rawStep) {
    if (!Number.isFinite(rawStep) || rawStep <= 0) return 0;
    const magnitude = Math.pow(10, Math.floor(Math.log10(rawStep)));
    if (!Number.isFinite(magnitude) || magnitude <= 0) return 0;
    const fraction = rawStep / magnitude;
    let nice = 10;
    if (fraction <= 1) nice = 1;
    else if (fraction <= 2) nice = 2;
    else if (fraction <= 2.5) nice = 2.5;
    else if (fraction <= 5) nice = 5;
    const step = nice * magnitude;
    return Number.isFinite(step) && step > 0 ? step : 0;
  }

  function cleanFloat(value, step = 0) {
    if (value === 0 || Object.is(value, -0)) return 0;
    if (step > 0 && Math.abs(value) < step * 1e-9) return 0;
    return Number(value.toPrecision(12));
  }

  function normalizeRatio(value, low, high) {
    const span = high - low;
    if (Number.isFinite(span)) {
      return span === 0 ? 0 : (value - low) / span;
    }
    const halfHigh = high * 0.5;
    const halfLow = low * 0.5;
    const spanHalf = (halfHigh - halfLow) || 1;
    return ((value * 0.5) - halfLow) / spanHalf;
  }

  function niceScale(low, high, targetIntervals = 4) {
    if (!Number.isFinite(low) || !Number.isFinite(high)) return {low: 0, high: 1, step: 1, ticks: [0, 1]};
    if (low === high) high = low + 1;
    const intervals = Math.max(1, targetIntervals);
    const finiteSpan = high - low;
    const rawStep = Number.isFinite(finiteSpan)
      ? finiteSpan / intervals
      : (high / intervals) - (low / intervals);
    const step = niceStep(rawStep);
    const niceLow = step > 0 ? (low === 0 ? 0 : cleanFloat(Math.floor(low / step) * step, step)) : NaN;
    const niceHigh = step > 0 ? (high === 0 ? 0 : cleanFloat(Math.ceil(high / step) * step, step)) : NaN;
    const halfSpan = (niceHigh * 0.5) - (niceLow * 0.5);

    if (!Number.isFinite(step) || step <= 0 || !Number.isFinite(niceLow) || !Number.isFinite(niceHigh)
        || !Number.isFinite(halfSpan) || niceHigh <= niceLow) {
      const fallbackTicks = [];
      if (Number.isFinite(finiteSpan) && finiteSpan > 0) {
        for (let i = 0; i <= intervals; i++) {
          const raw = i === 0 ? low : i === intervals ? high : cleanFloat(low + finiteSpan * (i / intervals));
          const val = Number.isFinite(raw) ? raw : high;
          if (fallbackTicks.length === 0 || val > fallbackTicks[fallbackTicks.length - 1]) {
            fallbackTicks.push(val);
          }
        }
      } else {
        const lowStep = low / intervals;
        const highStep = high / intervals;
        for (let i = 0; i <= intervals; i++) {
          const raw = i === 0 ? low : i === intervals ? high
            : cleanFloat((lowStep * (intervals - i)) + (highStep * i));
          const val = Number.isFinite(raw) ? raw : high;
          if (fallbackTicks.length === 0 || val > fallbackTicks[fallbackTicks.length - 1]) {
            fallbackTicks.push(val);
          }
        }
      }
      if (fallbackTicks.length === 1) fallbackTicks.push(high);
      const fallbackStep = Number.isFinite(rawStep) && rawStep > 0 ? rawStep : finiteSpan;
      return {low, high, step: fallbackStep, ticks: fallbackTicks};
    }

    const ticks = [];
    for (let i = 0; i <= 12; i++) {
      const v = i === 0 ? niceLow : ticks[ticks.length - 1] + step;
      if (!Number.isFinite(v) || v > niceHigh + step * 1e-6) break;
      ticks.push(cleanFloat(v, step));
    }
    return {low: niceLow, high: niceHigh, step, ticks};
  }

  function axisScaleUnit(ticks) {
    const maxAbs = Math.max(0, ...ticks.map(v => Math.abs(v)));
    if (maxAbs >= 1e8) return {divisor: 1e8, suffix: '亿'};
    if (maxAbs >= 1e4) return {divisor: 1e4, suffix: '万'};
    return {divisor: 1, suffix: ''};
  }

  function formatScaledTick(value, divisor, step = 1) {
    const scaled = cleanFloat(value / divisor, step / divisor);
    if (scaled === 0) return '0';
    if (Math.abs(scaled) < 1e-4) return scaled.toExponential(1);
    if (Math.abs(scaled) >= 1e12) return scaled.toExponential(2);
    const stepScaled = Math.abs(step / divisor);
    const decimals = stepScaled >= 1 ? 2 : Math.min(8, Math.max(2, Math.ceil(-Math.log10(stepScaled)) + 1));
    return new Intl.NumberFormat('zh-CN', {maximumFractionDigits: decimals}).format(scaled);
  }

  function selectXTicks(points, xPosFn, minGapPx = 72) {
    if (!points.length) return [];
    if (points.length === 1) return [{index: 0, point: points[0], anchor: 'start'}];
    const minX = xPosFn(points[0].x);
    const maxX = xPosFn(points[points.length - 1].x);
    const plotWidth = Math.max(1, maxX - minX);
    const maxCount = Math.max(2, Math.floor(plotWidth / minGapPx) + 1);
    const step = Math.max(1, Math.ceil((points.length - 1) / Math.max(1, maxCount - 1)));
    const selected = [];
    let previousX = -Infinity;
    for (let i = 0; i < points.length; i++) {
      if (i !== 0 && i !== points.length - 1 && i % step !== 0) continue;
      const px = xPosFn(points[i].x);
      if (i !== 0 && i !== points.length - 1) {
        if (px - previousX < minGapPx || maxX - px < minGapPx) continue;
      }
      if (i === points.length - 1 && selected.length && maxX - previousX < Math.min(48, minGapPx * 0.7)) {
        if (selected.length > 1) selected.pop();
      }
      previousX = px;
      selected.push({
        index: i,
        point: points[i],
        anchor: i === 0 ? 'start' : i === points.length - 1 ? 'end' : 'middle',
      });
    }
    return selected;
  }

  function sharePoints(metric, points) {
    if (!/(?:^|_)(?:share|ratio|pct|percent|percentage)(?:_|$)|占比|比例|百分比/i.test(metric)
        || points.length > 8 || points.some(p => p.value === null || p.value <= 0)) return null;
    const sum = points.reduce((total, p) => total + p.value, 0);
    const explicitPercent = /(?:^|_)(?:pct|percent|percentage)(?:_|$)|百分比/i.test(metric);
    const factor = !explicitPercent && Math.abs(sum - 1) <= 0.001 ? 100 : Math.abs(sum - 100) <= 0.1 ? 1 : null;
    return factor === null ? null : points.map(p => ({...p, percent: p.value * factor}));
  }

  function chartKindFromText(text) {
    if (/(?:环形图|甜甜圈图|donut(?:\s*chart)?|doughnut(?:\s*chart)?)/i.test(text)) return 'donut';
    if (/(?:折线图|line\s*chart)/i.test(text)) return 'line';
    if (/(?:柱状图|条形图|bar\s*chart)/i.test(text)) return 'bar';
    return null;
  }

  function requestedChartKinds(question, queryCount) {
    const preferences = Array(queryCount).fill(null);
    if (typeof question !== 'string' || !question.trim() || !queryCount) return preferences;
    const markers = [...question.matchAll(/(?:^|\n)\s*(?:(?:\d+|[一二三四五六七八九十]+)[.)、]|[-*+])\s*/g)];
    const numbered = markers.filter(match => /^(?:\d+|[一二三四五六七八九十]+)/.test(match[0].trim()));
    if (numbered.length > 1) {
      numbered.slice(0, queryCount).forEach((match, index) => {
        const next = markers.find(item => item.index > match.index);
        const start = match.index + match[0].length;
        const end = next ? next.index : question.length;
        preferences[index] = chartKindFromText(question.slice(start, end));
      });
      return preferences;
    }
    const requested = [...question.matchAll(/环形图|甜甜圈图|donut(?:\s*chart)?|doughnut(?:\s*chart)?|折线图|line\s*chart|柱状图|条形图|bar\s*chart/gi)]
      .map(match => chartKindFromText(match[0]));
    if (queryCount === 1 && requested.length === 1) preferences[0] = requested[0];
    else if (requested.length >= queryCount) {
      requested.slice(0, queryCount).forEach((kind, index) => { preferences[index] = kind; });
    }
    return preferences;
  }

  function countCompositionPoints(points) {
    if (points.length > 8 || points.some(point => !Number.isFinite(point.value) || point.value < 0)) return null;
    const total = points.reduce((sum, point) => sum + point.value, 0);
    if (!(total > 0)) return null;
    return points.map(point => ({...point, percent: point.value / total * 100}));
  }

  function buildChartSpecs(queries, generic = false, question = '') {
    const charts = [];
    const requestedKinds = requestedChartKinds(question, Array.isArray(queries) ? queries.length : 0);
    let skipped = 0, limited = false;
    for (const [queryIndex, query] of (Array.isArray(queries) ? queries : []).entries()) {
      if (query?.status !== 'success') continue;
      const {columns, rows} = query;
      if (query.truncated !== false || !Array.isArray(columns) || !Array.isArray(rows)
          || rows.length < 2 || rows.length > MAX_TIME_POINTS
          || columns.some(c => typeof c !== 'string' || !c.trim())
          || new Set(columns).size !== columns.length
          || rows.some(row => !Array.isArray(row) || row.length !== columns.length)) {
        skipped++;
        continue;
      }
      const dimensions = [];
      for (const [i, name] of columns.entries()) {
        if (isId(name)) continue;
        const values = rows.map(row => row[i]);
        const coordinates = values.map(v => dateCoordinate(v, name));
        const temporal = coordinates.every(c => c && c.unit === coordinates[0].unit);
        const text = values.every(v => typeof v === 'string' && v.trim() && v.length <= 80);
        if (!temporal && !text) continue;
        const labels = values.map(v => String(v).trim());
        if (new Set(labels).size !== labels.length
            || (temporal && new Set(coordinates.map(c => c.x)).size !== labels.length)) continue;
        dimensions.push({i, name, labels, temporal, coordinates});
      }
      if (dimensions.length !== 1 || (!dimensions[0].temporal && rows.length > MAX_CATEGORY_POINTS)) {
        skipped++;
        continue;
      }
      const dimension = dimensions[0];
      if (columns.some((_, i) => i !== dimension.i && !isId(columns[i])
          && rows.some(row => typeof row[i] === 'string'))) {
        skipped++;
        continue;
      }
      let count = 0, hasMetric = false;
      for (const [i, metric] of columns.entries()) {
        if (i === dimension.i || isId(metric) || /^(year|month|day|date|年份|月份|日期)$/.test(metric.toLowerCase())) continue;
        const values = rows.map(row => row[i]);
        if (!values.every(v => v === null || (typeof v === 'number' && Number.isFinite(v)))
            || values.filter(Number.isFinite).length < 2) continue;
        let points = values.map((value, index) => ({
          label: dimension.labels[index],
          value,
          x: dimension.temporal ? dimension.coordinates[index].x : index
        }));
        const [low, high] = valueDomain(points);
        if (!Number.isFinite((high * 0.5) - (low * 0.5))) continue;
        hasMetric = true;
        if (count >= MAX_METRICS || charts.length >= MAX_CHARTS) {
          limited = true;
          continue;
        }
        if (dimension.temporal) points.sort((a,b) => a.x - b.x);
        else {
          points.sort((a,b) => a.value === null ? (b.value === null ? 0 : 1)
            : b.value === null ? -1 : b.value - a.value);
        }
        let kind = dimension.temporal ? 'line' : 'bar';
        let valueMode = 'value';
        let fallbackReason = null;
        const requestedKind = requestedKinds[queryIndex];
        if (requestedKind === 'donut') {
          const shares = sharePoints(metric, points);
          const composition = shares || countCompositionPoints(points);
          if (composition) {
            kind = 'donut';
            points = composition;
            valueMode = shares ? 'share' : 'count';
          } else {
            fallbackReason = '当前结果包含空值、负数或过多分类，无法可靠计算占比，已保留为基础图表。';
          }
        } else if (requestedKind) {
          kind = requestedKind;
        } else if (!dimension.temporal) {
          const shares = generic ? null : sharePoints(metric, points);
          if (shares) { kind = 'donut'; points = shares; valueMode = 'share'; }
        }
        charts.push({queryIndex, kind, dimension: dimension.name, metric, points, valueMode, fallbackReason});
        count++;
      }
      if (!hasMetric) skipped++;
    }
    return {charts, skipped, limited};
  }

  const numberFormat = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 8});
  function formatValue(value) {
    if (value === null) return '无数据';
    if (value && typeof value === 'object' && value[Symbol.for('datalens.ExactInteger')] === true) return String(value);
    const raw = String(value);
    if (Math.abs(value) > 1e15 || raw.includes('e') || (raw.split('.')[1] || '').length > 8) return raw;
    return numberFormat.format(value);
  }

  function html(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined) el.textContent = text;
    return el;
  }
  function svg(tag, attributes = {}, text) {
    const el = document.createElementNS(SVG_NS, tag);
    for (const [name, value] of Object.entries(attributes)) el.setAttribute(name, String(value));
    if (text !== undefined) el.textContent = text;
    return el;
  }
  function makeSVG(viewBox, description) {
    return svg('svg', {viewBox, role: 'group', 'aria-label': description, class: 'chart-svg'});
  }

  function renderLine(figure, spec, labelName = readable, metricName = labelName(spec.metric), unit = '', containerWidth = 0) {
    const measured = containerWidth > 0 ? containerWidth : (typeof figure.clientWidth === 'number' && figure.clientWidth > 0 ? figure.clientWidth : 540);
    const width = Math.max(300, Math.min(720, Math.round(measured)));
    const height = width < 380 ? 204 : 196;
    const points = spec.points;
    const [rawLow, rawHigh] = valueDomain(points);
    const scale = niceScale(rawLow, rawHigh, 4);
    const axisUnit = axisScaleUnit(scale.ticks);
    const left = width < 380 ? 52 : 62;
    const top = axisUnit.suffix ? 26 : 16;
    const right = 20;
    const bottom = 32;

    const minX = points[0].x, maxX = points[points.length - 1].x;
    const spanX = maxX === minX ? 1 : (maxX - minX);
    const x = value => left + (value - minX) / spanX * (width - left - right);
    const y = value => top + (1 - normalizeRatio(value, scale.low, scale.high)) * (height - top - bottom);
    const graph = makeSVG('0 0 ' + width + ' ' + height, metricName + '随' + labelName(spec.dimension) + '变化');
    graph.classList.add('line-chart');

    if (axisUnit.suffix) {
      graph.append(svg('text', {x: left - 8, y: 14, 'text-anchor': 'end', class: 'chart-unit-label'}, '单位：' + axisUnit.suffix));
    }
    for (const tickVal of scale.ticks) {
      const offset = y(tickVal);
      graph.append(
        svg('line', {x1: left, y1: offset, x2: width - right, y2: offset, class: 'chart-grid'}),
        svg('text', {x: left - 8, y: offset + 4, 'text-anchor': 'end', class: 'chart-tick'}, formatScaledTick(tickVal, axisUnit.divisor, scale.step))
      );
    }
    if (scale.low < 0 && scale.high > 0) {
      graph.append(svg('line', {x1: left, y1: y(0), x2: width - right, y2: y(0), class: 'chart-zero'}));
    }

    const minGap = width < 380 ? 64 : 76;
    for (const tick of selectXTicks(points, x, minGap)) {
      graph.append(svg('text', {
        x: x(tick.point.x),
        y: height - 10,
        'text-anchor': tick.anchor,
        class: 'chart-tick'
      }, tick.point.label));
    }

    let path = '', connected = false;
    for (const point of points) {
      if (point.value === null) { connected = false; continue; }
      path += (connected ? ' L ' : ' M ') + x(point.x) + ' ' + y(point.value);
      connected = true;
    }
    graph.append(svg('path', {d: path, class: 'chart-line', fill: 'none'}));

    const readout = html('div', 'chart-readout', '选择数据点查看数值');
    readout.setAttribute('aria-live', 'polite');
    for (const point of points) {
      if (point.value === null) continue;
      const label = point.label + ' · ' + metricName + '：' + formatValue(point.value) + (unit ? ' ' + unit : '');
      const group = svg('g', {tabindex: 0, role: 'button', 'aria-label': label, class: 'chart-point'});
      group.append(
        svg('circle', {cx: x(point.x), cy: y(point.value), r: 12, fill: 'transparent'}),
        svg('circle', {cx: x(point.x), cy: y(point.value), r: 4.5, class: 'chart-dot'}),
        svg('title', {}, label)
      );
      const select = () => { readout.textContent = label; };
      group.addEventListener('mouseenter', select);
      group.addEventListener('focus', select);
      group.addEventListener('click', select);
      group.addEventListener('keydown', event => {
        if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); select(); }
      });
      graph.append(group);
    }
    const scroll = html('div', 'chart-scroll');
    scroll.append(graph);
    figure.append(scroll, readout);
    const missing = points.filter(p => p.value === null).length;
    if (missing) figure.append(html('p', 'chart-caveat', missing + ' 个时间点无数据，折线断开，不按 0 处理。'));
  }

  function renderBars(figure, spec, unit = '') {
    const [low, high] = valueDomain(spec.points);
    const position = v => normalizeRatio(v, low, high) * 100;
    const zero = position(0);
    const list = html('div', 'result-bars');
    for (const point of spec.points) {
      const row = html('div', 'result-bar-row');
      const label = html('span', 'result-bar-label', point.label);
      const track = html('div', 'result-bar-track');
      track.setAttribute('aria-hidden', 'true');
      if (low < 0 && high > 0) {
        const baseline = html('span', 'bar-baseline');
        baseline.style.left = zero + '%';
        track.append(baseline);
      }
      if (point.value !== null) {
        const bar = html('span', point.value < 0 ? 'result-bar-fill negative' : 'result-bar-fill');
        bar.style.left = Math.min(zero, position(point.value)) + '%';
        bar.style.width = Math.abs(position(point.value) - zero) + '%';
        track.append(bar);
      }
      row.append(label, track, html('strong', 'result-bar-value', formatValue(point.value) + (point.value !== null && unit ? ' ' + unit : '')));
      list.append(row);
    }
    figure.append(list);
    if (low < 0) figure.append(html('p', 'chart-caveat', '使用零基线，负数向左延伸。'));
  }

  function renderDonut(figure, spec, labelName = readable, metricName = labelName(spec.metric)) {
    const countMode = spec.valueMode === 'count';
    const graph = makeSVG('0 0 210 210', metricName + (countMode ? '构成' : '占比'));
    graph.classList.add('donut-chart');
    const radius = 73, circumference = 2 * Math.PI * radius;
    const total = spec.points.reduce((sum, p) => sum + p.percent, 0);
    const totalValue = spec.points.reduce((sum, p) => sum + (Number.isFinite(p.value) ? p.value : 0), 0);
    let offset = 0;
    const legend = html('ul', 'donut-legend');
    spec.points.forEach((point, index) => {
      const color = palette[index % palette.length];
      const length = point.percent / total * circumference;
      const circle = svg('circle', {
        cx: 105, cy: 105, r: radius, fill: 'none', stroke: color, 'stroke-width': 34,
        'stroke-dasharray': length + ' ' + (circumference - length),
        'stroke-dashoffset': -offset, transform: 'rotate(-90 105 105)'
      });
      circle.append(svg('title', {}, countMode
        ? point.label + '：' + formatValue(point.value) + '（' + formatValue(point.percent) + '%）'
        : point.label + '：' + formatValue(point.percent) + '%'));
      graph.append(circle);
      offset += length;
      const row = html('li', 'donut-legend-row');
      const swatch = html('span', 'legend-swatch');
      swatch.style.backgroundColor = color;
      swatch.setAttribute('aria-hidden', 'true');
      const valueLabel = countMode
        ? formatValue(point.value) + ' · ' + formatValue(point.percent) + '%'
        : formatValue(point.percent) + '%';
      row.append(swatch, html('span', 'legend-label', point.label), html('strong', 'legend-value', valueLabel));
      legend.append(row);
    });
    graph.append(
      svg('text', {x: 105, y: 103, 'text-anchor': 'middle', class: 'donut-total'},
        countMode ? formatValue(totalValue) : formatValue(total) + '%'),
      svg('text', {x: 105, y: 122, 'text-anchor': 'middle', class: 'chart-tick'}, countMode ? '合计数量' : '返回比例合计')
    );
    const layout = html('div', 'donut-layout');
    layout.append(graph, legend);
    figure.append(layout, html('p', 'chart-caveat', countMode
      ? '按查询返回的实际数量计算占比；图例同时保留数量与比例。'
      : '按查询返回的占比绘制；微小舍入差异按返回比例总和归一化。'));
  }

  function exportSVG(spec, generic = false, fieldUnits = {}) {
    const name = generic ? value => value : readable;
    const unit = typeof fieldUnits?.[spec.metric] === 'string' ? fieldUnits[spec.metric].trim() : '';
    const metricName = unit ? name(spec.metric) + '（' + unit + '）' : name(spec.metric);
    const escape = value => String(value).replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\ufffe\uffff]/g, '\uFFFD')
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&apos;');
    const clip = (value, limit) => {
      const chars = Array.from(String(value));
      return chars.length > limit ? chars.slice(0, limit - 1).join('') + '…' : chars.join('');
    };
    const width = 960, points = spec.points;
    const blue = '#0066cc', ink = '#18181b', muted = '#71717a', grid = '#e5e7eb', zeroColor = '#a1a1aa', track = '#f3f4f6', negative = '#71717a';
    const height = spec.kind === 'bar' ? Math.max(270, 135 + 32 * points.length) : 440;
    const out = [];
    const txt = (x, y, value, size = 16, color = ink, anchor = 'start', limit = 100) =>
      '<text x="' + x + '" y="' + y + '" font-size="' + size + '" fill="' + color + '" text-anchor="' + anchor + '"><title>' + escape(value) + '</title>' + escape(clip(value, limit)) + '</text>';
    const line = (x1, y1, x2, y2, color = grid) => '<line x1="' + x1 + '" y1="' + y1 + '" x2="' + x2 + '" y2="' + y2 + '" stroke="' + color + '"/>';
    const rect = (x, y, w, h, color) => '<rect x="' + x + '" y="' + y + '" width="' + w + '" height="' + h + '" fill="' + color + '" rx="4"/>';
    out.push(rect(0, 0, width, height, '#ffffff'), txt(30, 37, metricName, 24, ink, 'start', 45),
      txt(30, 65, '查询 ' + (spec.queryIndex + 1) + ' · ' + name(spec.dimension) + ' · 字段：' + spec.metric, 14, muted, 'start', 65));
    const [low, high] = valueDomain(points);
    if (spec.kind === 'line') {
      const scale = niceScale(low, high, 4);
      const axisUnit = axisScaleUnit(scale.ticks);
      const l = 115, r = 920, t = axisUnit.suffix ? 116 : 102, b = 350;
      const minX = points[0].x, maxX = points[points.length - 1].x;
      const spanX = maxX === minX ? 1 : (maxX - minX);
      const x = v => l + (v - minX) / spanX * (r - l);
      const y = v => t + (1 - normalizeRatio(v, scale.low, scale.high)) * (b - t);
      if (axisUnit.suffix) {
        out.push(txt(l - 10, t - 14, '单位：' + axisUnit.suffix, 13, muted, 'end'));
      }
      for (const tickVal of scale.ticks) {
        out.push(line(l, y(tickVal), r, y(tickVal)), txt(l - 10, y(tickVal) + 5, formatScaledTick(tickVal, axisUnit.divisor, scale.step), 14, muted, 'end'));
      }
      if (scale.low < 0 && scale.high > 0) out.push(line(l, y(0), r, y(0), zeroColor));
      let path = '', connected = false;
      for (const p of points) {
        if (p.value === null) { connected = false; continue; }
        path += (connected ? ' L ' : ' M ') + x(p.x) + ' ' + y(p.value);
        connected = true;
      }
      out.push('<path d="' + path + '" fill="none" stroke="' + blue + '" stroke-width="3"/>');
      for (const tick of selectXTicks(points, x, 120)) {
        out.push(txt(x(tick.point.x), b + 25, tick.point.label, 14, muted, tick.anchor, 15));
      }
      points.forEach(p => {
        if (p.value !== null) {
          out.push('<circle cx="' + x(p.x) + '" cy="' + y(p.value) + '" r="5" fill="' + blue + '" stroke="white"><title>' + escape(p.label + ' · ' + metricName + '：' + formatValue(p.value) + (unit ? ' ' + unit : '')) + '</title></circle>');
        }
      });
      if (points.some(p => p.value === null)) out.push(txt(30, 402, '空值处断开折线，不按 0 处理。', 14, muted));
    } else if (spec.kind === 'bar') {
      const l = 310, r = 785;
      const x = v => l + normalizeRatio(v, low, high) * (r - l), zero = x(0);
      points.forEach((p, i) => {
        const y = 92 + i * 32;
        out.push(txt(30, y + 16, p.label, 15, ink, 'start', 17), rect(l, y, r - l, 19, track));
        if (p.value !== null) out.push(rect(Math.min(zero, x(p.value)), y, Math.abs(x(p.value) - zero), 19, p.value < 0 ? negative : blue));
        if (low < 0 && high > 0) out.push(line(zero, y - 2, zero, y + 21, zeroColor));
        out.push(txt(930, y + 16, formatValue(p.value) + (unit ? ' ' + unit : ''), 15, ink, 'end', 24));
      });
    } else {
      const radius = 117, circ = 2 * Math.PI * radius, total = points.reduce((a, p) => a + p.percent, 0);
      let offset = 0;
      const countMode = spec.valueMode === 'count';
      const totalValue = points.reduce((sum, p) => sum + (Number.isFinite(p.value) ? p.value : 0), 0);
      points.forEach((p, i) => {
        const length = p.percent / total * circ, color = palette[i % palette.length], y = 112 + i * 35;
        const detail = countMode ? formatValue(p.value) + '（' + formatValue(p.percent) + '%）' : formatValue(p.percent) + '%';
        out.push('<circle cx="205" cy="239" r="' + radius + '" fill="none" stroke="' + color + '" stroke-width="52" stroke-dasharray="' + length + ' ' + (circ - length) + '" stroke-dashoffset="' + (-offset) + '" transform="rotate(-90 205 239)"><title>' + escape(p.label + '：' + detail) + '</title></circle>');
        offset += length;
        out.push(rect(410, y - 13, 18, 18, color), txt(443, y + 1, p.label, 16, ink, 'start', 24), txt(925, y + 1, detail, 16, ink, 'end', 22));
      });
      out.push(txt(205, 240, countMode ? formatValue(totalValue) : formatValue(total) + '%', 23, ink, 'middle'),
        txt(205, 264, countMode ? '合计数量' : '返回比例合计', 14, muted, 'middle'));
    }
    out.push(txt(30, height - 12, 'DataLens · 图表基于已保存的数据库查询结果生成；原始字段和值可在查询结果中核对。', 13, muted, 'start', 100));
    return '<svg xmlns="' + SVG_NS + '" width="' + width + '" height="' + height + '" viewBox="0 0 ' + width + ' ' + height + '" font-family="Inter, PingFang SC, Microsoft YaHei, Noto Sans CJK SC, sans-serif" role="img"><title>' + escape(metricName) + '</title>' + out.join('') + '</svg>';
  }

  function renderCharts(target, queries, generic = false, onDownload = null, fieldUnits = {}, question = '', containerWidth = 0) {
    const result = buildChartSpecs(queries, generic, question);
    const labelName = name => generic ? name : readable(name);
    const fieldUnit = name => typeof fieldUnits?.[name] === 'string' ? fieldUnits[name].trim() : '';
    const metricName = name => labelName(name) + (fieldUnit(name) ? '（' + fieldUnit(name) + '）' : '');
    target.replaceChildren();
    const hasResults = Array.isArray(queries) && queries.some(q => q?.status === 'success');
    target.hidden = !hasResults;
    if (!hasResults) return 0;
    if (!result.charts.length) {
      target.append(html('p', 'chart-caveat', '当前查询结果不适合自动生成图表，请查看数据库原始结果。'));
      return 0;
    }
    target.append(html('h3', 'query-charts-heading', '数据可视化'));
    const grid = html('div', 'query-chart-grid charts-count-' + result.charts.length);
    for (const [chartIndex, spec] of result.charts.entries()) {
      const figure = html('figure', 'query-chart-card');
      const titleText = !generic && spec.dimension.toLowerCase() === 'category' && spec.metric.toLowerCase() === 'product_count'
        ? '商品分类数量' : metricName(spec.metric);
      const title = html('figcaption', 'query-chart-title', titleText);
      const badge = html('span', 'chart-kind', spec.kind === 'line' ? '趋势' : spec.kind === 'bar' ? '对比' : '占比');
      title.append(badge);
      const dimensionLabel = spec.kind === 'line' ? '时间字段' : '分组字段';
      const pointLabel = spec.kind === 'line' ? '个时间点' : '个类别';
      figure.append(title, html('p', 'chart-source', '查询 ' + (spec.queryIndex + 1) + ' · ' + dimensionLabel + '：' + labelName(spec.dimension) + ' · ' + spec.points.length + ' ' + pointLabel));
      if (spec.kind === 'line') renderLine(figure, spec, labelName, metricName(spec.metric), fieldUnit(spec.metric), containerWidth);
      else if (spec.kind === 'bar') renderBars(figure, spec, fieldUnit(spec.metric));
      else renderDonut(figure, spec, labelName, metricName(spec.metric));
      if (spec.fallbackReason) figure.append(html('p', 'chart-caveat', spec.fallbackReason));
      if (onDownload) {
        const actions = html('div', 'chart-export-actions');
        for (const format of ['png', 'svg']) {
          const button = html('button', 'pill-btn', format.toUpperCase());
          button.type = 'button';
          button.setAttribute('aria-label', '下载 ' + metricName(spec.metric) + ' ' + format.toUpperCase());
          button.addEventListener('click', () => onDownload(spec, format, chartIndex));
          actions.append(button);
        }
        figure.append(actions);
      }
      grid.append(figure);
    }
    target.append(grid);
    if (result.skipped || result.limited) {
      target.append(html('p', 'chart-caveat',
        (result.skipped ? '有 ' + result.skipped + ' 条结果不适合自动绘图。' : '')
        + (result.limited ? '图表最多展示 6 张，每条查询最多 3 个指标。' : '')
        + '可查看数据结果 Tab 获取全部返回数据。'));
    }
    return result.charts.length;
  }

  const api = {
    buildChartSpecs, renderCharts, exportSVG, dateCoordinate,
    valueDomain, formatValue, niceScale, axisScaleUnit, selectXTicks, palette
  };
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.SalesCharts = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
