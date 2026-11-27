const byId = id => document.getElementById(id);
function barScale(maximum, unit) {
  const intervals = Math.min(4, Math.max(1, maximum));
  const rough = Math.max(1, maximum / intervals);
  const magnitude = 10 ** Math.floor(Math.log10(rough));
  const step = ([1, 2, 2.5, 5, 10].find(value => value * magnitude >= rough) ?? 10) * magnitude;
  const wholeStep = Math.ceil(step);
  const axis = document.createElement('div');
  axis.className = 'bar-axis';
  const ticks = document.createElement('div');
  ticks.className = 'bar-ticks';
  const format = new Intl.NumberFormat('es-AR');
  for (let i = 0; i <= intervals; i++) {
    const tick = element('span', format.format(i * wholeStep));
    tick.style.left = `${i / intervals * 100}%`;
    ticks.append(tick);
  }
  axis.append(ticks, element('span', unit));
  return { axis, maximum: wholeStep * intervals, grid: `${100 / intervals}%` };
}
let people = [];
let rosterReady = false;
let canEdit = false;
let selectedPerson = null;
let editingPerson = null;
let requestingExit = false;
const requestedExitStatus = 'Baja Solicitada';
const requestDateTime = new Intl.DateTimeFormat('es-AR', {
  dateStyle: 'short', timeStyle: 'short', timeZone: 'America/Argentina/Buenos_Aires',
});
let sortKey = 'name';
let sortDirection = 1;
const collator = new Intl.Collator('es-AR', { numeric: true, sensitivity: 'base' });

function dateLabel(iso) {
  return iso ? iso.split('-').reverse().join('/') : '—';
}

function element(tag, value) {
  const node = document.createElement(tag);
  node.textContent = value;
  return node;
}

function showPerson(person) {
  selectedPerson = person;
  byId('nombre-ficha').textContent = person.name;
  const fields = [
    ['Legajo de agencia', person.badge],
    ['Agencia', person.agency],
    ['Unidad organizativa', [person.uo, person.sector].filter(Boolean).join(' · ')],
    ['Estado del vínculo', person.status],
    ['Continuidad', person.continuity],
    ['Turno', person.shift],
    ['Ingreso', dateLabel(person.start)],
    ['Vencimiento contractual', dateLabel(person.contractExpiry)],
    ['Hito de seis meses', dateLabel(person.expiry)],
    ['Baja prevista', dateLabel(person.plannedExit)],
    ['Baja registrada', dateLabel(person.exit)],
    ['Motivo de continuidad', person.reason],
    ['Motivo de baja', person.exitReason],
    ['Legajo LOGISU', person.newBadge || '—'],
  ];
  if (person.exitRequestedAt) {
    fields.push(
      ['Fecha solicitada de baja', dateLabel(person.exitRequestedFor)],
      ['Solicitada por', person.exitRequestedBy],
      ['Fecha y hora de solicitud', requestDateTime.format(new Date(person.exitRequestedAt))],
      ['Motivo informado', person.exitRequestReason],
    );
  }
  byId('datos-ficha').replaceChildren(...fields.map(([label, value]) => {
    const field = document.createElement('div');
    field.append(element('dt', label), element('dd', value || '—'));
    return field;
  }));
  updatePersonActions(person);
  byId('history').hidden = !canEdit;
  byId('history').open = false;
  byId('history-items').replaceChildren();
  if (!byId('ficha').open) byId('ficha').showModal();
}

function exitMailto(person) {
  const to = 'SeguridadCD@coto.com.ar,operacionesCD093@redcoto.com.ar';
  const cc = ['cdrrecs@coto.com.ar', 'SupervisionSeguridad093@coto.com.ar', 'personal093@coto.com.ar', 'PlaneamientoCD@coto.com.ar'];
  if (/\bsecos\b/i.test(person.sector || '')) cc.push('JefesdeSecos@coto.com.ar');
  const singleLine = value => String(value ?? '').replace(/[\r\n]+/g, ' ').trim();
  const subject = `Solicitud de baja | CD 093 | Legajo ${singleLine(person.badge)} | ${dateLabel(person.exitRequestedFor)}`;
  const body = [
    'Hola, equipo:', '',
    `Solicito gestionar la baja del siguiente vínculo de agencia a partir del ${dateLabel(person.exitRequestedFor)}.`, '',
    'DATOS DEL VÍNCULO',
    `• Legajo: ${singleLine(person.badge)}`,
    `• Apellido y nombre: ${singleLine(person.name)}`,
    `• Agencia: ${singleLine(person.agency) || 'Sin informar'}`,
    `• Sector: ${singleLine(person.sector || person.uo) || 'Sin informar'}`,
    ...(person.shift ? [`• Turno: ${singleLine(person.shift)}`] : []),
    `• Fecha solicitada de baja: ${dateLabel(person.exitRequestedFor)}`,
    `• Motivo: ${singleLine(person.exitRequestReason) || 'Sin informar'}`, '',
    'Por favor, coordinar la actualización del legajero y los accesos según la fecha indicada.', '',
    'Gracias.',
  ].join('\r\n');
  return `mailto:${to}?cc=${encodeURIComponent(cc.join(','))}&subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(body)}`;
}

function updatePersonActions(person) {
  const pending = person.status === requestedExitStatus;
  const mail = byId('exit-mail');
  byId('edit-link').hidden = !canEdit;
  byId('request-exit').hidden = !canRequestExit(person);
  byId('close-link').hidden = !canEdit || pending || (person.status === 'Baja' && !person.inferredExit);
  mail.hidden = !canEdit || !person.exitRequestedAt;
  if (!mail.hidden) mail.href = exitMailto(person);
  else mail.removeAttribute('href');
}

function canRequestExit(person) {
  return canEdit && person.status !== requestedExitStatus && person.status !== 'Baja';
}

function personButton(person, label = person.name) {
  const button = element('button', label);
  button.type = 'button';
  button.className = 'person';
  button.addEventListener('click', () => showPerson(person));
  return button;
}

function renderAgenda() {
  const today = new Intl.DateTimeFormat('sv-SE', { timeZone: 'America/Argentina/Buenos_Aires' }).format(new Date());
  const agenda = people.filter(person => person.status !== 'Baja' && person.expiry && person.expiry >= today)
    .sort((a, b) => a.expiry.localeCompare(b.expiry));
  const toggle = byId('agenda-toggle');
  const limit = 6;
  const expanded = toggle.getAttribute('aria-expanded') === 'true';
  toggle.hidden = agenda.length <= limit;
  toggle.textContent = expanded ? 'Mostrar menos' : `Ver los ${agenda.length} hitos`;
  byId('agenda-count').textContent = agenda.length > limit && !expanded
    ? `Mostrando ${limit} de ${agenda.length}`
    : `${agenda.length} ${agenda.length === 1 ? 'hito' : 'hitos'}`;
  const visible = expanded ? agenda : agenda.slice(0, limit);
  byId('agenda').replaceChildren(...visible.map(person => {
    const item = document.createElement('li');
    const time = element('time', dateLabel(person.expiry));
    time.dateTime = person.expiry;
    item.append(personButton(person), time);
    return item;
  }));
  if (!agenda.length) byId('agenda').append(element('li', 'No hay próximos hitos en la carga.'));
}

byId('agenda-toggle').addEventListener('click', event => {
  const toggle = event.currentTarget;
  toggle.setAttribute('aria-expanded', toggle.getAttribute('aria-expanded') === 'false');
  renderAgenda();
});

const rosterUnit = person => person.sector?.trim() || person.uo?.trim() || 'Sin informar';

function renderUnitChart(records) {
  const chart = byId('unit-chart');
  if (!records.length) {
    const message = element('p', 'No hay registros para estos filtros.');
    message.className = 'secondary';
    chart.replaceChildren(message);
    return;
  }
  const totals = new Map();
  for (const person of records) {
    const unit = rosterUnit(person);
    totals.set(unit, (totals.get(unit) || 0) + 1);
  }
  const units = [...totals].sort(([nameA, countA], [nameB, countB]) =>
    countB - countA || collator.compare(nameA, nameB));
  const palette = ['#22795a', '#b56a25', '#6655a6', '#28749b', '#a64666', '#63772b'];
  const legend = element('ul', '');
  const donut = element('div', '');
  donut.className = 'indicator-disc indicator-donut';
  const format = new Intl.NumberFormat('es-AR');
  donut.setAttribute('role', 'img');
  donut.setAttribute('aria-label', `${format.format(records.length)} registros en total`);
  donut.append(element('strong', format.format(records.length)));
  let accumulated = 0;
  const stops = units.map(([name, count], index) => {
    const color = palette[index] || `hsl(${(index * 137) % 360} 55% 40%)`;
    const start = accumulated;
    accumulated += count;
    const item = element('li', '');
    item.style.setProperty('--unit-color', color);
    item.append(element('span', name), element('strong', format.format(count)));
    legend.append(item);
    return `${color} ${start / records.length * 100}% ${accumulated / records.length * 100}%`;
  });
  donut.style.background = `conic-gradient(${stops.join(', ')})`;
  chart.replaceChildren(donut, legend);
}

function renderRoster() {
  if (!rosterReady) return;
  const query = byId('buscar').value.trim().toLocaleLowerCase('es-AR');
  const agency = byId('agencia').value;
  const statuses = new Set([...statusOptions].filter(option => option.checked).map(option => option.value));
  const continuity = byId('continuidad').value;
  const unit = byId('unidad-organizativa').value;
  const results = people.filter(person =>
    `${person.name} ${person.badge} ${person.newBadge ?? ''}`.toLocaleLowerCase('es-AR').includes(query)
    && (!agency || person.agency === agency)
    && statuses.has(person.status)
    && (!continuity || (person.continuity?.trim() || 'Sin informar') === continuity)
    && (!unit || rosterUnit(person) === unit)
  );
  renderUnitChart(results);
  results.sort((left, right) => {
    const a = sortKey === 'sector' ? rosterUnit(left) : left[sortKey];
    const b = sortKey === 'sector' ? rosterUnit(right) : right[sortKey];
    if (!a || !b) return Number(!a) - Number(!b);
    return sortDirection * collator.compare(a, b);
  });
  byId('resultados').textContent = results.length ? `Registros encontrados · ${results.length}` : 'No hay registros para estos filtros.';
  byId('filas').replaceChildren(...results.map(person => {
    const row = document.createElement('tr');
    row.insertCell().append(personButton(person));
    row.insertCell().append(personButton(person, person.badge || '—'));
    if (canEdit) {
      const actions = row.insertCell();
      if (canRequestExit(person)) {
        const request = element('button', 'Solicitar baja');
        request.type = 'button';
        request.className = 'roster-request';
        request.setAttribute('aria-label', `Solicitar baja del legajo ${person.badge || person.name}`);
        request.addEventListener('click', () => {
          showPerson(person);
          openExitDialog(true);
        });
        actions.append(request);
      } else {
        actions.textContent = '—';
      }
    }
    for (const value of [person.agency, rosterUnit(person)]) row.insertCell().textContent = value || '—';
    const state = element('span', person.status);
    state.className = person.status === 'Baja' ? 'state state--exit'
      : person.status === requestedExitStatus ? 'state state--requested' : 'state';
    row.insertCell().append(state);
    row.insertCell().textContent = person.continuity || '—';
    row.insertCell().textContent = dateLabel(person.expiry);
    return row;
  }));
}

function renderChart(id, records, field) {
  const counts = new Map();
  for (const record of records) {
    const label = record[field] || 'Sin dato';
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  const groups = [...counts].sort((a, b) => b[1] - a[1] || collator.compare(a[0], b[0]));
  byId(id).replaceChildren(...groups.map(([label, count], index) => {
    const row = document.createElement('div');
    row.className = 'chart-row';
    const caption = document.createElement('div');
    caption.className = 'chart-caption';
    caption.append(element('span', label), element('strong', count));
    const bar = document.createElement('progress');
    bar.max = records.length;
    bar.value = count;
    bar.className = `chart-bar tone-${index % 3}`;
    bar.setAttribute('aria-hidden', 'true');
    row.append(caption, bar);
    return row;
  }));
}

const sortButtons = document.querySelectorAll('[data-sort]');
for (const button of sortButtons) {
  button.addEventListener('click', () => {
    const nextKey = button.dataset.sort;
    sortDirection = nextKey === sortKey ? -sortDirection : 1;
    sortKey = nextKey;
    for (const header of sortButtons) header.parentElement.removeAttribute('aria-sort');
    button.parentElement.setAttribute('aria-sort', sortDirection === 1 ? 'ascending' : 'descending');
    document.querySelector('.table-wrap').scrollTop = 0;
    renderRoster();
  });
}

byId('buscar').addEventListener('input', renderRoster);
byId('agencia').addEventListener('change', renderRoster);
const statusFilter = byId('estado');
const statusOptions = statusFilter.querySelectorAll('input[type="checkbox"]');
function updateStatusFilter() {
  const selected = [...statusOptions].filter(option => option.checked);
  byId('estado-selection').textContent = selected.length === statusOptions.length ? 'Todos'
    : selected.length === 1 ? selected[0].value
    : selected.length ? `${selected.length} seleccionados` : 'Ninguno';
  renderRoster();
}
statusFilter.addEventListener('change', updateStatusFilter);
for (const [id, checked] of [['estado-all', true], ['estado-none', false]]) {
  byId(id).addEventListener('click', () => {
    for (const option of statusOptions) option.checked = checked;
    updateStatusFilter();
  });
}
document.addEventListener('click', event => {
  if (statusFilter.open && !statusFilter.contains(event.target)) statusFilter.open = false;
});
statusFilter.addEventListener('keydown', event => {
  if (event.key === 'Escape' && statusFilter.open) {
    statusFilter.open = false;
    statusFilter.querySelector('summary').focus();
  }
});
byId('continuidad').addEventListener('change', renderRoster);
byId('unidad-organizativa').addEventListener('change', renderRoster);
async function loadRoster() {
  byId('resultados').textContent = 'Cargando nómina…';
  try {
    const response = await fetch('/api/nomina-agencia/nomina', { cache: 'no-store' });
    if (!response.ok) throw new Error('No se pudo cargar la nómina.');
    ({ people } = await response.json());
    const selected = byId('agencia').value;
    byId('agencia').replaceChildren(new Option('Todas', ''));
    byId('agency-options').replaceChildren();
    for (const agency of [...new Set(people.map(person => person.agency).filter(Boolean))].sort()) {
      byId('agencia').add(new Option(agency, agency));
      byId('agency-options').append(new Option(agency, agency));
    }
    if ([...byId('agencia').options].some(option => option.value === selected)) byId('agencia').value = selected;
    const continuity = byId('continuidad');
    const selectedContinuity = continuity.value;
    const values = [...new Set(people.map(person => person.continuity?.trim() || 'Sin informar'))].sort(collator.compare);
    continuity.replaceChildren(new Option('Todas', ''), ...values.map(value => new Option(value, value)));
    if (values.includes(selectedContinuity)) continuity.value = selectedContinuity;
    const unit = byId('unidad-organizativa');
    const selectedUnit = unit.value;
    const units = [...new Set(people.map(rosterUnit))].sort(collator.compare);
    unit.replaceChildren(new Option('Todas', ''), ...units.map(value => new Option(value, value)));
    if (units.includes(selectedUnit)) unit.value = selectedUnit;
    rosterReady = true;
    if (people.length) {
      renderChart('state-chart', people, 'status');
      renderChart('agency-chart', people, 'agency');
      byId('overview').hidden = false;
    }
    renderRoster();
    renderAgenda();
    document.dispatchEvent(new Event('nomina:loaded'));
    return true;
  } catch {
    byId('resultados').textContent = 'No se pudo cargar la nómina. Volvé a intentar desde el selector.';
    document.dispatchEvent(new Event('nomina:load-error'));
    return false;
  }
}

loadRoster();

async function loadModuleAccess() {
  try {
    const response = await fetch('/api/auth/apps', { credentials: 'same-origin', cache: 'no-store' });
    if (!response.ok) return;
    const session = await response.json();
    byId('rrhh-link').hidden = !session.access?.novedades_cd;
    canEdit = Boolean(session.access?.nomina_agencia_edicion);
    byId('new-link').hidden = !canEdit;
    byId('roster-actions').hidden = !canEdit;
    renderRoster();
    if (selectedPerson) {
      updatePersonActions(selectedPerson);
      byId('history').hidden = !canEdit;
    }
  } catch {
    // The roster remains available if the navigation check fails.
  }
}

loadModuleAccess();

async function rosterRequest(path, method = 'GET', body) {
  const response = await fetch(`/api/nomina-agencia${path}`, {
    method, cache: 'no-store',
    ...(body && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
  });
  const result = await response.json();
  if (!response.ok) {
    throw new Error(typeof result.detail === 'string' ? result.detail : 'Revisá los datos ingresados e intentá nuevamente.');
  }
  return result;
}

const linkForm = byId('link-form');
const exitForm = byId('exit-form');

function openEditor(person) {
  editingPerson = person;
  linkForm.reset();
  linkForm.querySelector('.form-error').textContent = '';
  byId('identity-status').textContent = '';
  byId('identity-fields').hidden = Boolean(person);
  byId('link-title').textContent = person ? 'Editar vínculo' : 'Nuevo ingreso';
  for (const field of ['dni', 'name', 'sex']) linkForm.elements.namedItem(field).disabled = Boolean(person);
  for (const field of ['name', 'sex']) linkForm.elements.namedItem(field).readOnly = false;
  if (person) {
    for (const name of ['agency', 'badge', 'start', 'contractExpiry', 'sector', 'uo', 'shift', 'continuity', 'plannedExit', 'reason']) {
      linkForm.elements.namedItem(name).value = person[name] ?? '';
    }
  }
  byId('link-dialog').showModal();
}

byId('new-link').addEventListener('click', () => openEditor(null));
byId('edit-link').addEventListener('click', () => openEditor(selectedPerson));
function openExitDialog(request) {
  requestingExit = request;
  exitForm.reset();
  exitForm.querySelector('.form-error').textContent = '';
  byId('exit-title').textContent = request ? 'Solicitar baja' : 'Registrar baja';
  byId('exit-date-label').textContent = request ? 'Solicitar baja a partir del' : 'Fecha efectiva de baja';
  byId('exit-submit').textContent = request ? 'Guardar y abrir correo' : 'Confirmar baja';
  byId('exit-person').textContent = selectedPerson.name;
  exitForm.elements.namedItem('exit').value = selectedPerson.plannedExit || '';
  byId('exit-dialog').showModal();
}
byId('close-link').addEventListener('click', () => openExitDialog(false));
byId('request-exit').addEventListener('click', () => openExitDialog(true));

const dniField = linkForm.elements.namedItem('dni');
dniField.addEventListener('input', () => {
  for (const field of ['name', 'sex']) {
    const input = linkForm.elements.namedItem(field);
    if (input.readOnly) input.value = '';
    input.readOnly = false;
  }
  byId('identity-status').textContent = '';
});

byId('find-dni').addEventListener('click', async () => {
  if (!dniField.reportValidity()) return;
  const dni = dniField.value;
  const status = byId('identity-status');
  status.textContent = 'Buscando…';
  try {
    const match = await rosterRequest('/personas/buscar', 'POST', { dni });
    if (dniField.value !== dni || !byId('link-dialog').open || editingPerson) return;
    for (const field of ['name', 'sex']) {
      const input = linkForm.elements.namedItem(field);
      input.readOnly = Boolean(match);
      if (match) input.value = match[field] ?? '';
    }
    status.textContent = match ? 'Persona encontrada. Completá el nuevo vínculo.' : 'DNI sin coincidencias. Completá los datos de la persona.';
  } catch (error) {
    if (dniField.value === dni) status.textContent = error.message;
  }
});

function handleSave(form, save) {
  const dialog = form.closest('dialog');
  const submit = form.querySelector('[type="submit"]');
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (submit.disabled) return;
    submit.disabled = true;
    const error = form.querySelector('.form-error');
    error.textContent = '';
    try {
      const result = await save(Object.fromEntries(new FormData(form)));
      dialog.close();
      if (await loadRoster()) {
        const saved = people.find(person => person.id === result.id);
        if (saved) showPerson(saved);
      } else {
        byId('ficha').close();
        byId('resultados').textContent = 'El cambio se guardó. Actualizá la página para ver la nómina.';
      }
    } catch (failure) {
      error.textContent = failure.message;
    } finally {
      submit.disabled = false;
    }
  });
  dialog.addEventListener('cancel', event => {
    if (submit.disabled) event.preventDefault();
  });
  form.querySelector('[data-cancel]').addEventListener('click', () => {
    if (!submit.disabled) dialog.close();
  });
}

handleSave(linkForm, data => {
  data.contractExpiry ||= null;
  data.plannedExit ||= null;
  if (!editingPerson) return rosterRequest('/vinculos', 'POST', data);
  data.version = editingPerson.version;
  return rosterRequest(`/vinculos/${editingPerson.id}`, 'PUT', data);
});

handleSave(exitForm, async data => {
  data.version = selectedPerson.version;
  const action = requestingExit ? 'solicitud-baja' : 'baja';
  const result = await rosterRequest(`/vinculos/${selectedPerson.id}/${action}`, 'POST', data);
  if (result.request) {
    const draft = element('a', '');
    draft.href = exitMailto(result.request);
    draft.hidden = true;
    document.body.append(draft);
    draft.click();
    draft.remove();
  }
  return result;
});

byId('history').addEventListener('toggle', async event => {
  if (!event.currentTarget.open || !selectedPerson) return;
  const person = selectedPerson;
  const list = byId('history-items');
  list.replaceChildren(element('li', 'Cargando historial…'));
  try {
    const entries = await rosterRequest(`/vinculos/${person.id}/historial`);
    if (person !== selectedPerson) return;
    list.replaceChildren(...entries.map(entry => element('li', `${entry.accion} · ${entry.usuario} · ${entry.fecha} UTC`)));
    if (!entries.length) list.append(element('li', 'Todavía no hay cambios registrados.'));
  } catch (error) {
    if (person === selectedPerson) list.replaceChildren(element('li', error.message));
  }
});
