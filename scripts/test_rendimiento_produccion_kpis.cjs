// Run: node scripts/test_rendimiento_produccion_kpis.cjs
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert/strict');
const html = fs.readFileSync(path.join(__dirname, '../static/rendimiento_online.html'), 'utf8');
const elements = {};
const $ = id => elements[id] ||= {value:'', innerHTML:'', textContent:'', setAttribute(){}, classList:{add(){},remove(){},toggle(){}}};
let calls = 0;
const context = vm.createContext({$, Date, Number, Set, Map, URLSearchParams,
  esc:value=>String(value).replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
  num:value=>Number(value).toLocaleString('es-AR',{maximumFractionDigits:1}), pct:value=>`${value.toFixed(1)}%`,
  fetch(){ calls++; throw new Error('KPI actions must not perform requests'); },
});
vm.runInContext(html.slice(html.indexOf('  let productionData = null;'), html.indexOf('  function setMainSection(next)')), context);
context.data = {
  operacion:'PICKING', fecha_desde:'2026-09-01', fecha_hasta:'2026-09-04',
  dias_consultados:['2026-09-01','2026-09-02','2026-09-03','2026-09-04'],
  detalle:[
    {fecha:'2026-09-01',division:'NOA',sector:'TV',cantidad:20},
    {fecha:'2026-09-01',division:'NOA',sector:'LB',cantidad:10},
    {fecha:'2026-09-03',division:'NOA',sector:'TV',cantidad:20},
    {fecha:'2026-09-03',division:'SECOS',sector:'TV',cantidad:10},
  ], query_seconds:4, cache_hit:false, consultado_en:'2026-11-12T10:00:00',
};
const metrics = vm.runInContext('productionMetrics(data)', context);
assert.equal(metrics.total,60);
assert.equal(metrics.activeDays,2);
assert.equal(metrics.average,30);
assert.equal(metrics.peak.day,'2026-09-01');
assert.equal(metrics.peakTies,2);
assert.equal(metrics.points[1].quantity,0);
assert.equal(metrics.points[3].accumulated,60);
assert.equal(metrics.sectors.length,3,'Same sector in different divisions stays distinct');
assert.equal(metrics.sectors[0].quantity,40);
assert.equal(vm.runInContext("productionMetrics(data, 'NOA', 'TV').total",context),40);
assert.equal(vm.runInContext("productionMetrics(data, '', 'TV').total",context),50);
const empty = vm.runInContext("productionMetrics(data, '', 'MISSING')",context);
assert.equal(empty.total,0);
assert.equal(empty.activeDays,0);
assert.equal(empty.average,null);
assert.equal(empty.peak,null);
assert.equal(empty.points.length,4);
context.empty = empty;
for (const accumulated of [false,true]) {
  const chart = vm.runInContext(`productionChart(empty.points, ${accumulated}, 'bultos')`, context);
  assert(chart.includes('<svg'));
  assert(!/NaN|Infinity/.test(chart));
}
const single = vm.runInContext("productionChart([{day:'2026-09-01',quantity:5,accumulated:5}], true, 'bultos')",context);
assert(single.includes('<circle'));
assert(!/NaN|Infinity/.test(single));
vm.runInContext('productionData=data; renderProduction();',context);
let rendered=$('prod-results').innerHTML;
for (const title of ['Promedio diario','Día de mayor producción','Días con producción','Evolución diaria','Producción acumulada','Participación por sector','Detalle diario']) assert(rendered.includes(title));
assert(rendered.includes('Primer día de 2'));
$('prod-division').value='NOA';
$('prod-sector').value='TV';
vm.runInContext("renderProduction(); setProductionTab('detalle'); setProductionTab('kpis');",context);
assert($('prod-results').innerHTML.includes('>40</div>'));
context.data.detalle=[];
vm.runInContext('renderProduction()',context);
rendered=$('prod-results').innerHTML;
assert(rendered.includes('Sin producción para comparar sectores'));
assert(rendered.includes('>—</div>'));
assert(!/NaN|Infinity/.test(rendered));
context.data.operacion='CLARK_SPC';
context.data.detalle=[{fecha:'2026-09-01',division:'NOA',sector:'TV',cantidad:7}];
vm.runInContext('renderProduction()',context);
assert($('prod-results').innerHTML.includes('unidades registradas'));
assert(!$('prod-results').innerHTML.includes('Bultos preparados'));
assert.equal(calls,0);
console.log('Production KPIs: totals, active-day average, ties, zeros, one-day chart, division/sector filters, units and zero requests OK');
