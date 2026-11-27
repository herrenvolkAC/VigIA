(() => {
  const from = byId('indicator-from');
  const to = byId('indicator-to');
  const agency = byId('indicator-agency');
  const status = byId('indicator-status');
  const metrics = byId('indicator-metrics');
  const charts = byId('indicator-charts');
  const count = new Intl.NumberFormat('es-AR');
  const signed = new Intl.NumberFormat('es-AR', { signDisplay: 'exceptZero' });
  const day = 86400000;
  const localDate = new Intl.DateTimeFormat('sv-SE', { timeZone: 'America/Argentina/Buenos_Aires' });
  const shortDate = new Intl.DateTimeFormat('es-AR', { day: '2-digit', month: '2-digit', timeZone: 'UTC' });
  const monthDate = new Intl.DateTimeFormat('es-AR', { month: 'short', year: 'numeric', timeZone: 'UTC' });
  const iso = date => date.toISOString().slice(0, 10);
  const isConversion = person => person.continuity?.trim().toLocaleLowerCase('es-AR') === 'efectivizado';
  const movementSeries = [['Altas', 'green'], ['Otras bajas', 'amber'], ['Efectivizaciones', 'purple']];
  const colors = { green: '#238461', amber: '#bf752e', purple: '#6965aa' };

  function lastMonth() {
    const [year, month] = localDate.format(new Date()).split('-').map(Number);
    from.value = iso(new Date(Date.UTC(year, month - 2, 1)));
    to.value = iso(new Date(Date.UTC(year, month - 1, 0)));
  }

  function metric(label, value, color) {
    const card = element('div', '');
    card.className = `indicator-metric indicator-${color}`;
    card.append(element('span', label), element('strong', value));
    return card;
  }

  function barChart(title, series, rows) {
    const card = element('section', '');
    card.className = 'indicator-chart';
    card.append(element('h3', title));
    if (!rows.length) {
      card.append(element('p', 'Sin movimientos en el período.'));
      return card;
    }
    const legend = element('ul', '');
    legend.className = 'indicator-legend';
    series.forEach(([label, color]) => {
      const item = element('li', label);
      item.className = `indicator-${color}`;
      legend.append(item);
    });
    if (series.length > 1) card.append(legend);
    const scale = barScale(Math.max(...rows.map(([, ...values]) => values.reduce((sum, n) => sum + n, 0))), 'Movimientos');
    const plot = element('div', '');
    plot.className = 'indicator-plot';
    for (const [label, ...values] of rows) {
      const row = element('div', '');
      const caption = element('div', '');
      caption.className = 'chart-caption';
      const total = values.reduce((sum, value) => sum + value, 0);
      caption.append(element('span', label), element('strong', count.format(total)));
      const track = element('div', '');
      track.className = 'headcount-track';
      track.setAttribute('aria-hidden', 'true');
      track.style.setProperty('--bar-grid', scale.grid);
      values.forEach((value, index) => {
        const segment = element('span', '');
        segment.className = `indicator-${series[index][1]}`;
        segment.style.width = `${value / scale.maximum * 100}%`;
        track.append(segment);
      });
      row.append(caption, track);
      if (series.length > 1) {
        const detail = values.map((value, index) => `${series[index][0]} ${count.format(value)}`).join(' · ');
        row.append(element('small', detail));
      }
      plot.append(row);
    }
    card.append(plot, scale.axis);
    return card;
  }

  function distribution(title, rows, donut = false) {
    const card = element('section', '');
    card.className = 'indicator-chart';
    card.append(element('h3', title));
    const total = rows.reduce((sum, [, value]) => sum + value, 0);
    if (!total) {
      card.append(element('p', 'Sin movimientos en el período.'));
      return card;
    }
    const layout = element('div', '');
    layout.className = 'indicator-distribution';
    const shape = element('div', '');
    shape.className = donut ? 'indicator-disc indicator-donut' : 'indicator-disc';
    shape.setAttribute('aria-hidden', 'true');
    if (donut) shape.append(element('strong', count.format(total)));
    const legend = element('ul', '');
    let offset = 0;
    const share = new Intl.NumberFormat('es-AR', { style: 'percent', maximumFractionDigits: 1 });
    const stops = rows.filter(([, value]) => value > 0).map(([label, value, color], index) => {
      const tone = colors[color] || `hsl(${(index * 137 + 156) % 360} 48% 41%)`;
      const start = offset;
      offset += value;
      const item = element('li', '');
      item.style.setProperty('--segment', tone);
      item.append(element('span', label), element('strong', `${count.format(value)} · ${share.format(value / total)}`));
      legend.append(item);
      return `${tone} ${start / total * 100}% ${offset / total * 100}%`;
    });
    shape.style.background = `conic-gradient(${stops.join(', ')})`;
    layout.append(shape, legend);
    card.append(layout);
    return card;
  }

  function timeChart(title, series, rows, area = false) {
    const card = element('section', '');
    card.className = 'indicator-chart';
    card.append(element('h3', title));
    const svgNode = (tag, attributes, text) => {
      const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
      for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
      if (text !== undefined) node.textContent = text;
      return node;
    };
    const svg = svgNode('svg', { viewBox: '0 0 500 196', class: 'indicator-timeline', 'aria-hidden': 'true' });
    const values = rows.flatMap(([, ...values]) => values);
    const low = Math.min(0, ...values);
    const high = Math.max(0, low + 1, ...values);
    const x = index => rows.length === 1 ? 262 : 48 + index * 428 / (rows.length - 1);
    const y = value => 150 - (value - low) * 132 / (high - low);
    for (const tick of new Set([low, 0, high])) {
      svg.append(svgNode('line', { x1: 47, x2: 478, y1: y(tick), y2: y(tick), stroke: tick ? '#e1ebe4' : '#a7baad' }));
      svg.append(svgNode('text', { x: 42, y: y(tick) + 4, 'text-anchor': 'end' }, count.format(tick)));
    }
    const labelStep = Math.max(1, Math.ceil(rows.length / 3));
    rows.forEach(([label], index) => {
      if (index % labelStep === 0 || (index === rows.length - 1 && rows.length % labelStep === 0)) {
        svg.append(svgNode('text', { x: x(index), y: 177, 'text-anchor': index === 0 && rows.length > 1 ? 'start' : index === rows.length - 1 && rows.length > 1 ? 'end' : 'middle' }, label));
      }
    });
    const markers = [];
    const labels = [];
    series.forEach(([seriesLabel, color], index) => {
      const points = rows.map((row, i) => [x(i), y(row[index + 1])]);
      if (area && rows.length > 1) {
        const baseline = y(0);
        svg.append(svgNode('polygon', {
          points: [[points[0][0], baseline], ...points, [points.at(-1)[0], baseline]].map(point => point.join(',')).join(' '),
          fill: colors[color], 'fill-opacity': '.2',
        }));
      }
      svg.append(svgNode('polyline', { points: points.map(point => point.join(',')).join(' '), stroke: colors[color], fill: 'none', 'stroke-width': 3, 'stroke-linejoin': 'round' }));
      points.forEach(([cx, cy], rowIndex) => {
        const [period, ...periodValues] = rows[rowIndex];
        const value = periodValues[index];
        const formatted = (area ? signed : count).format(value);
        const marker = svgNode('circle', { cx, cy, r: points.length <= 24 ? 3.5 : 2.4, fill: colors[color] });
        marker.append(svgNode('title', {}, `${period} · ${seriesLabel}: ${formatted}`));
        markers.push(marker);
        if (points.length > 12) return;
        const below = series.length > 1 && index === 1;
        labels.push(svgNode('text', {
          x: labelX(cx, rowIndex),
          y: cy + (below ? 14 : -8),
          'text-anchor': rowIndex === rows.length - 1 && rows.length > 1 ? 'end' : 'middle',
          style: `fill:${colors[color]};font-weight:700;paint-order:stroke;stroke:white;stroke-width:3px;stroke-linejoin:round`,
        }, formatted));
      });
    });
    function labelX(cx, index) {
      return index === rows.length - 1 && rows.length > 1 ? cx + 5 : cx;
    }
    svg.append(...markers, ...labels);
    const legend = element('ul', '');
    legend.className = 'indicator-legend';
    series.forEach(([label, color]) => {
      const item = element('li', label);
      item.className = `indicator-${color}`;
      legend.append(item);
    });
    const detail = element('details', '');
    detail.className = 'indicator-values';
    const list = element('ul', '');
    for (const [label, ...values] of rows) {
      list.append(element('li', `${label} · ${values.map((value, index) => `${series[index][0]}: ${(area ? signed : count).format(value)}`).join(' · ')}`));
    }
    detail.append(element('summary', 'Ver valores por período'), list);
    card.append(legend, svg, detail);
    return card;
  }

  const group = (events, key, chronological = false) => {
    const groups = new Map();
    for (const event of events) {
      const label = key(event);
      if (!groups.has(label)) groups.set(label, [0, 0, 0]);
      groups.get(label)[event.type] += 1;
    }
    const entries = [...groups];
    if (!chronological) entries.sort((a, b) => b[1].reduce((x, n) => x + n, 0) - a[1].reduce((x, n) => x + n, 0) || collator.compare(a[0], b[0]));
    return entries.map(([label, values]) => [label, ...values]);
  };

  function render() {
    metrics.replaceChildren();
    charts.replaceChildren();
    byId('indicator-note').hidden = true;
    if (!rosterReady) return;
    if (!from.value || !to.value || from.value > to.value) {
      status.textContent = 'Ingresá un rango válido de fechas.';
      return;
    }
    const inside = value => value && value >= from.value && value <= to.value;
    const events = [];
    let undated = 0;
    for (const person of people) {
      if (agency.value && person.agency !== agency.value) continue;
      if (inside(person.start)) events.push({ person, date: person.start, type: 0 });
      if (inside(person.exit)) events.push({ person, date: person.exit, type: isConversion(person) ? 2 : 1 });
      if (isConversion(person) && !person.exit) undated += 1;
    }
    const [entries, otherExits, conversions] = movementSeries.map((_, type) => events.filter(event => event.type === type).length);
    const exits = otherExits + conversions;
    const balance = entries - exits;
    metrics.replaceChildren(
      metric('Altas', count.format(entries), 'green'),
      metric('Bajas totales', count.format(exits), 'amber'),
      metric('Efectivizaciones', count.format(conversions), 'purple'),
      metric('Saldo de movimientos', signed.format(balance), balance < 0 ? 'amber' : 'green'),
    );
    status.textContent = `${count.format(events.length)} movimientos entre el ${dateLabel(from.value)} y el ${dateLabel(to.value)}.`
      + (undated ? ` Efectivizaciones sin fecha de baja en la nómina: ${count.format(undated)}.` : '');
    byId('indicator-note').hidden = false;
    if (!events.length) return;

    const start = Date.parse(from.value);
    const end = Date.parse(to.value);
    const weekly = (end - start) / day < 62;
    const yearly = (end - start) / day > 730;
    const yearDate = new Intl.DateTimeFormat('es-AR', { year: 'numeric', timeZone: 'UTC' });
    const periodKey = ({ date }) => weekly
      ? iso(new Date(start + Math.floor((Date.parse(date) - start) / (day * 7)) * day * 7))
      : date.slice(0, yearly ? 4 : 7);
    const periodCounts = new Map(group(events, periodKey, true).map(([key, ...values]) => [key, values]));
    const periods = [];
    const [year, month] = from.value.split('-').map(Number);
    const firstPeriod = weekly ? start : Date.UTC(year, yearly ? 0 : month - 1, 1);
    for (let date = new Date(firstPeriod); date.getTime() <= end;) {
      const key = periodKey({ date: iso(date) });
      const label = weekly ? `${shortDate.format(date)} al ${shortDate.format(Math.min(date.getTime() + 6 * day, end))}`
        : (yearly ? yearDate : monthDate).format(date);
      periods.push([label, ...(periodCounts.get(key) || [0, 0, 0])]);
      if (weekly) date = new Date(date.getTime() + day * 7);
      else if (yearly) date.setUTCFullYear(date.getUTCFullYear() + 1);
      else date.setUTCMonth(date.getUTCMonth() + 1);
    }
    const byAgency = group(events, ({ person }) => person.agency || 'Sin agencia');
    const byUnit = group(events, ({ person }) => person.sector || person.uo || 'Sin unidad informada');
    let cumulative = 0;
    const cumulativePeriods = periods.map(([label, a, b, c]) => {
      cumulative += a - b - c;
      return [label, cumulative];
    });
    charts.replaceChildren(
      timeChart(`Evolución ${weekly ? 'semanal' : yearly ? 'anual' : 'mensual'} de altas y bajas`, [['Altas', 'green'], ['Bajas totales', 'amber']], periods.map(([label, a, b, c]) => [label, a, b + c])),
      timeChart('Saldo acumulado del período', [['Altas menos bajas', 'purple']], cumulativePeriods, true),
      barChart('Movimientos por agencia', movementSeries, byAgency),
      barChart('Movimientos por unidad organizativa', movementSeries, byUnit),
      distribution('Composición de las bajas', [['Otras bajas', otherExits, 'amber'], ['Efectivizaciones', conversions, 'purple']], true),
      distribution('Efectivizaciones por agencia', byAgency.map(([label, , , c]) => [label, c])),
    );
  }

  function refresh() {
    const selected = agency.value;
    const values = [...new Set(people.map(person => person.agency).filter(Boolean))].sort(collator.compare);
    agency.replaceChildren(new Option('Todas', ''), ...values.map(value => new Option(value, value)));
    if (values.includes(selected)) agency.value = selected;
    render();
  }

  lastMonth();
  status.textContent = 'Cargando movimientos de la nómina…';
  if (rosterReady) refresh();
  document.addEventListener('nomina:loaded', refresh);
  document.addEventListener('nomina:load-error', () => { status.textContent = 'No se pudo cargar la nómina.'; });
  for (const input of [from, to, agency]) input.addEventListener('change', render);
  byId('indicator-reset').addEventListener('click', () => { lastMonth(); render(); });
})();
