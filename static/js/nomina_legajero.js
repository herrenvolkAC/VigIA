(() => {
  const get = id => document.getElementById(id);
  const node = (tag, text, className) => {
    const result = document.createElement(tag);
    if (text !== undefined) result.textContent = text;
    if (className) result.className = className;
    return result;
  };
  const number = new Intl.NumberFormat('es-AR');
  const sum = values => values.reduce((total, value) => total + value, 0);
  const searchKey = value => String(value ?? '').normalize('NFD').replace(/\p{Diacritic}/gu, '').toLocaleLowerCase('es-AR');
  const isExternal = employee => String(employee.GRUPO_PERS ?? '').trim() === '2';
  const isOwn = employee => String(employee.GRUPO_PERS ?? '').trim() === '1';

  function workType(employee) {
    const role = searchKey(employee.DES_FUNCION).trim();
    if (/^armador\b/.test(role)) return 'Armado';
    if (/\bretrabajos?\b/.test(role)) return 'Retrabajo';
    return 'Otras funciones';
  }

  function providerName(employee) {
    const name = String(employee.NOM_PROV ?? '').trim();
    const key = searchKey(name);
    if (/manpower|cotecsud/.test(key)) return 'Manpower';
    if (/randstad|ranstand/.test(key)) return 'Randstad';
    return name || 'Sin proveedor informado';
  }

  function chart(title, series, rows, iconPath, { amber = false, compareOwn = false } = {}) {
    const card = node('div', undefined, 'headcount-card');
    card.classList.add(compareOwn ? 'headcount-sector' : 'headcount-provider');
    const heading = node('h3', undefined, 'panel-title');
    const icon = node('span', undefined, amber ? 'panel-icon panel-icon--amber' : 'panel-icon');
    icon.setAttribute('aria-hidden', 'true');
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    const path = document.createElementNS(svg.namespaceURI, 'path');
    path.setAttribute('d', iconPath);
    svg.append(path);
    icon.append(svg);
    heading.append(icon, title);
    card.append(heading);
    const visibleSeries = series.map((label, index) => ({ label, index }))
      .filter(({ index }) => compareOwn || rows.some(row => row[index + 1] > 0));
    if (visibleSeries.length > 1) {
      const legend = node('ul', undefined, 'headcount-legend');
      visibleSeries.forEach(({ label, index }) => legend.append(node('li', label, `series-${index}`)));
      card.append(legend);
    }
    const scale = barScale(Math.max(...rows.map(row => sum(row.slice(1)))), 'Personas');
    for (const [label, ...values] of rows) {
      const row = node('div', undefined, 'headcount-row');
      const caption = node('div', undefined, 'chart-caption');
      const name = node('span', label);
      if (!compareOwn) {
        const tones = ['#2449a0', '#963766', '#196b58', '#924a14', '#61459b'];
        const index = label === 'Manpower' ? 0 : label === 'Randstad' ? 1
          : 2 + Array.from(label).reduce((code, char) => code + char.codePointAt(0), 0) % 3;
        name.className = 'provider-name';
        name.style.setProperty('--provider-color', tones[index]);
      }
      caption.append(name, node('strong', number.format(sum(values))));
      const track = node('div', undefined, 'headcount-track');
      track.setAttribute('aria-hidden', 'true');
      track.style.setProperty('--bar-grid', scale.grid);
      values.forEach((value, index) => {
        const segment = node('span', undefined, `series-${index}`);
        segment.style.width = `${value / scale.maximum * 100}%`;
        track.append(segment);
      });
      const detail = visibleSeries.length > 1
        ? visibleSeries.filter(({ index }) => compareOwn || values[index]).map(({ label, index }) => `${label} ${number.format(values[index])}`).join(' · ')
        : '';
      row.append(caption, track);
      if (detail) row.append(node('small', detail));
      card.append(row);
    }
    card.append(scale.axis);
    return card;
  }

  function renderHeadcount(employees, ownEmployees, selectedWork, hasSearch) {
    const sectors = new Map([['NOA', ['NOA', 0, 0]], ['REFRI', ['REFRI', 0, 0]], ['SECOS', ['SECOS', 0, 0]]]);
    const workTypes = ['Armado', 'Retrabajo', 'Otras funciones'];
    const providers = new Map();
    const counts = [0, 0, 0];
    for (const employee of employees) {
      const external = isExternal(employee);
      const work = workType(employee);
      const workIndex = workTypes.indexOf(work);
      counts[workIndex] += 1;
      if (external) {
        const provider = providerName(employee);
        const key = searchKey(provider);
        if (!providers.has(key)) providers.set(key, [provider, 0, 0, 0]);
        providers.get(key)[workIndex + 1] += 1;
      }
    }
    const sectorEmployees = externalOnly.checked ? [...employees, ...ownEmployees] : employees;
    for (const employee of sectorEmployees) {
      if (workType(employee) !== 'Armado') continue;
      const external = isExternal(employee);
      const sector = searchKey(employee.SECTOR);
      const department = /\bnoa\b|no alimentos/.test(sector) ? 'NOA'
        : /refri|otras c.maras/.test(sector) ? 'REFRI'
        : /\bsecos\b/.test(sector) ? 'SECOS' : 'Otros sectores';
      if (!external && !isOwn(employee)) continue;
      if (!sectors.has(department)) sectors.set(department, [department, 0, 0]);
      sectors.get(department)[external ? 1 : 2] += 1;
    }

    const departments = [...sectors.values()].filter(row => row[1] || row[2])
      .sort((a, b) => sum(b.slice(1)) - sum(a.slice(1)));
    const providerRows = [...providers.values()].sort((a, b) =>
      sum(b.slice(1)) - sum(a.slice(1)) || collator.compare(a[0], b[0])
    );
    get('headcount-title').textContent = externalOnly.checked ? 'Dotación externa · CD 093' : 'Dotación del legajero · CD 093';
    const scope = selectedWork.size ? [...selectedWork].join(' y ') : 'Todas las funciones';
    get('headcount-context').textContent = hasSearch ? `${scope} · Búsqueda aplicada` : scope;
    get('headcount-date').textContent = `Consulta: ${queryDate.format(lastQuery)}`;
    const metrics = [[externalOnly.checked ? 'Externos' : 'Personas', employees.length],
      ...['Armadores', 'Retrabajo', 'Otras funciones'].map((label, index) => [label, counts[index]]).filter(([, count]) => count)];
    get('headcount-metrics').replaceChildren(...metrics.map(([label, value]) => {
      const metric = node('div', undefined, 'headcount-metric');
      metric.append(node('strong', number.format(value)), node('span', label));
      return metric;
    }));
    get('headcount-own').replaceChildren(
      node('strong', number.format(ownEmployees.length)),
      node('span', externalOnly.checked ? 'Propios · referencia para el mismo filtro' : 'Propios incluidos en el total'),
    );
    const charts = [];
    if (departments.length) charts.push(chart('Armadores por sector', ['Externos', 'Propios'], departments,
      'M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2m20 0v-2a4 4 0 0 0-3-3.87M13 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0Zm4-3.87a4 4 0 0 1 0 7.75', { compareOwn: true }));
    if (providerRows.length) charts.push(chart('Dotación externa por proveedor', workTypes, providerRows,
      'M4 19h16M7 15v-3m5 3V8m5 7V5', { amber: true }));
    get('headcount-charts').replaceChildren(...charts);
    get('headcount-export').hidden = false;
  }

  function reportImage(card) {
    const box = card.getBoundingClientRect();
    const width = Math.ceil(box.width);
    const height = Math.ceil(box.height);
    const scale = Math.min(3, 4096 / Math.max(width, height));
    const clone = card.cloneNode(true);
    const originals = [card, ...card.querySelectorAll('*')];
    const copies = [clone, ...clone.querySelectorAll('*')];
    originals.forEach((original, index) => {
      const computed = getComputedStyle(original);
      const copy = copies[index];
      for (const property of computed) {
        copy.style.setProperty(property, computed.getPropertyValue(property));
      }
      copy.style.setProperty('font-family', 'Arial, sans-serif');
      if (original.matches('.headcount-legend li, .provider-name')) {
        const markerStyle = getComputedStyle(original, '::before');
        const marker = node('span');
        for (const property of ['display', 'width', 'height', 'margin-right', 'border-radius', 'background-color']) {
          marker.style.setProperty(property, markerStyle.getPropertyValue(property));
        }
        copy.prepend(marker);
      }
    });
    clone.style.margin = '0';
    clone.style.boxShadow = 'none';
    clone.style.width = `${width}px`;
    clone.style.height = `${height}px`;
    const markup = new XMLSerializer().serializeToString(clone);
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}"><foreignObject width="100%" height="100%">${markup}</foreignObject></svg>`;
    const image = new Image();
    image.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
    return image.decode().then(() => {
      const canvas = document.createElement('canvas');
      canvas.width = Math.ceil(width * scale);
      canvas.height = Math.ceil(height * scale);
      const context = canvas.getContext('2d');
      context.fillStyle = '#fff';
      context.fillRect(0, 0, canvas.width, canvas.height);
      context.drawImage(image, 0, 0, canvas.width, canvas.height);
      return new Promise((resolve, reject) => canvas.toBlob(
        blob => blob ? resolve(blob) : reject(new Error('No se pudo generar la imagen.')), 'image/png',
      ));
    });
  }

  const copyButton = get('headcount-copy');
  copyButton.addEventListener('click', async () => {
    const message = get('headcount-copy-status');
    copyButton.disabled = true;
    message.textContent = 'Preparando imagen…';
    try {
      const png = reportImage(get('headcount-title').closest('section'));
      if (window.isSecureContext && navigator.clipboard?.write && window.ClipboardItem) {
        try {
          await navigator.clipboard.write([new ClipboardItem({ 'image/png': png })]);
          message.textContent = 'Imagen copiada. Pegala en WhatsApp.';
          return;
        } catch {
          // Download the same image if clipboard access is denied.
        }
      }
      const url = URL.createObjectURL(await png);
      const link = node('a');
      link.href = url;
      link.download = 'dotacion-cd093.png';
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      message.textContent = 'PNG descargado. Podés adjuntarlo en WhatsApp.';
    } catch {
      message.textContent = 'No se pudo generar la imagen. Intentá nuevamente.';
    } finally {
      copyButton.disabled = false;
    }
  });

  let rows = [];
  let columns = [];
  let page = 0;
  let loaded = false;
  let lastQuery;
  const queryDate = new Intl.DateTimeFormat('es-AR', {
    dateStyle: 'short', timeStyle: 'short', timeZone: 'America/Argentina/Buenos_Aires',
  });
  let sortColumn = 'LEGAJO';
  let sortDirection = 1;
  const collator = new Intl.Collator('es-AR', { numeric: true, sensitivity: 'base' });
  const pageSize = 50;
  const search = get('legajero-search');
  const externalOnly = get('legajero-external');
  const pickersOnly = get('legajero-pickers');
  const reworkOnly = get('legajero-rework');
  const status = get('legajero-status');
  const refresh = get('legajero-refresh');
  const hiddenColumns = new Set([
    'ORGTX', 'FOTO', 'PROVEEDOR', 'ORGEH', 'TIPDOC', 'DIVISION', 'COD_PUESTO',
    'AREA_PERS', 'AREA_PERS_TXT', 'GRUPO_PERS', 'FUNCION',
  ]);
  const columnLabels = {
    LEGAJO: 'Legajo', NOMBRE: 'Nombre y apellido', GERENCIA: 'Gerencia', SECTOR: 'Sector',
    PUESTO: 'Puesto', CCOSTO: 'Centro de costo', SUBDIVISION: 'Subdivisión',
    FEC_ING: 'Fecha de ingreso', GRU_PERS_TXT: 'Grupo de personal', HORAS_DIA: 'Horas por día',
    NRODOC: 'N.º de documento', DES_FUNCION: 'Descripción de la función', NOM_PROV: 'Proveedor / agencia',
    FECHA_ACT: 'Última actualización', PHDT: 'Código PHDT',
  };
  const dateColumns = new Set(['FEC_ING', 'FECHA_ACT']);

  function sortValue(row) {
    const value = String(row[sortColumn] ?? '').trim();
    if (dateColumns.has(sortColumn)) {
      const date = value.match(/^(\d{2})[/-](\d{2})[/-](\d{4})(.*)$/);
      if (date) return `${date[3]}-${date[2]}-${date[1]}${date[4]}`;
    }
    return value;
  }

  function updateSortHeader() {
    for (const button of get('legajero-columns').querySelectorAll('button')) {
      const header = button.parentElement;
      if (button.dataset.column === sortColumn) {
        header.setAttribute('aria-sort', sortDirection === 1 ? 'ascending' : 'descending');
      } else {
        header.removeAttribute('aria-sort');
      }
    }
  }

  function renderEmployees() {
    if (!loaded) return;
    const term = searchKey(search.value.trim());
    const selectedWork = new Set();
    if (pickersOnly.checked) selectedWork.add('Armado');
    if (reworkOnly.checked) selectedWork.add('Retrabajo');
    const inScope = rows.filter(row =>
      (!selectedWork.size || selectedWork.has(workType(row)))
      && (!term || columns.some(column => searchKey(row[column]).includes(term)))
    );
    const matching = externalOnly.checked ? inScope.filter(isExternal) : inScope;
    renderHeadcount(matching, inScope.filter(isOwn), selectedWork, Boolean(term));
    matching.sort((left, right) => {
      const a = sortValue(left);
      const b = sortValue(right);
      if (!a || !b) return Number(!a) - Number(!b);
      return sortDirection * collator.compare(a, b);
    });
    const pages = Math.ceil(matching.length / pageSize);
    const start = page * pageSize;
    get('legajero-wrap').hidden = !matching.length;
    get('legajero-pages').hidden = pages <= 1;
    status.textContent = matching.length
      ? `${number.format(matching.length)} de ${number.format(rows.length)} registros`
      : rows.length ? 'No se encontraron empleados con estos filtros.' : 'No hay empleados para la subdivisión 093.';
    get('legajero-page').textContent = `Página ${page + 1} de ${pages}`;
    get('legajero-prev').disabled = page === 0;
    get('legajero-next').disabled = page + 1 >= pages;
    get('legajero-rows').replaceChildren(...matching.slice(start, start + pageSize).map(row => {
      const tr = node('tr');
      for (const column of columns) tr.append(node('td', row[column] ?? '—'));
      return tr;
    }));
    get('legajero-wrap').scrollTop = 0;
  }

  async function loadEmployees() {
    if (refresh.disabled) return;
    refresh.disabled = true;
    status.textContent = 'Consultando legajero…';
    try {
      const response = await fetch('/api/nomina-agencia/legajero', { cache: 'no-store' });
      if (!response.ok) throw new Error('Legajero no disponible');
      const result = await response.json();
      rows = result.rows;
      if (result.confirmedExitIds?.length) loadRoster();
      lastQuery = new Date();
      columns = [...new Set(rows.flatMap(Object.keys))].filter(column => !hiddenColumns.has(column.trim().toUpperCase()));
      const header = node('tr');
      for (const column of columns) {
        const th = node('th');
        th.scope = 'col';
        const button = node('button', columnLabels[column] ?? column.replaceAll('_', ' '));
        button.type = 'button';
        button.dataset.column = column;
        button.addEventListener('click', () => {
          sortDirection = column === sortColumn ? -sortDirection : 1;
          sortColumn = column;
          page = 0;
          updateSortHeader();
          renderEmployees();
        });
        th.append(button);
        header.append(th);
      }
      get('legajero-columns').replaceChildren(header);
      updateSortHeader();
      page = 0;
      loaded = true;
      renderEmployees();
    } catch {
      status.textContent = loaded
        ? 'No se pudo actualizar el legajero. Se muestran los datos de la última consulta.'
        : 'No se pudo cargar el legajero. Usá Actualizar para reintentar.';
    } finally {
      refresh.disabled = false;
    }
  }

  refresh.addEventListener('click', loadEmployees);
  search.addEventListener('input', () => { page = 0; renderEmployees(); });
  for (const filter of [externalOnly, pickersOnly, reworkOnly]) {
    filter.addEventListener('change', () => { page = 0; renderEmployees(); });
  }
  get('legajero-prev').addEventListener('click', () => { page -= 1; renderEmployees(); });
  get('legajero-next').addEventListener('click', () => { page += 1; renderEmployees(); });

  const tabs = [...document.querySelectorAll('.module-tabs [role="tab"]')];
  function selectTab(tab) {
    for (const candidate of tabs) {
      const selected = candidate === tab;
      candidate.setAttribute('aria-selected', String(selected));
      candidate.tabIndex = selected ? 0 : -1;
      get(candidate.getAttribute('aria-controls')).hidden = !selected;
    }
    if (tab.id === 'tab-legajero' && !loaded) loadEmployees();
  }
  for (const tab of tabs) {
    tab.addEventListener('click', () => selectTab(tab));
    tab.addEventListener('keydown', event => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const offset = event.key === 'ArrowLeft' ? -1 : 1;
      const next = event.key === 'Home' ? tabs[0] : event.key === 'End' ? tabs.at(-1)
        : tabs[(tabs.indexOf(tab) + offset + tabs.length) % tabs.length];
      selectTab(next);
      next.focus();
    });
  }
})();
