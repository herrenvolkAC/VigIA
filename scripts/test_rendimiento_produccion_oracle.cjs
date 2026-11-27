// Run: node scripts/test_rendimiento_produccion_oracle.cjs
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
const path = require('path');
const html = fs.readFileSync(path.join(__dirname, '../static/rendimiento_online.html'), 'utf8');
new vm.Script(html.match(/<script>([\s\S]*?)<\/script>/)[1]);
const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(m => m[1]);
assert.equal(new Set(ids).size, ids.length);
assert(!ids.includes('prod-source'));
assert(!html.includes('productionOracleTrial'));
const elements = {};
const $ = id => elements[id] ||= {value:'', innerHTML:'', textContent:'', disabled:false, setAttribute(){}, classList:{add(){}, remove(){}, toggle(){}}};
const requests = [];
const result = {
  source:'oracle_direct', operacion:'CLARK_SPC', fecha_desde:'2026-09-01', fecha_hasta:'2026-09-30',
  query_seconds:4, consultado_en:'2026-11-04T10:00:00', cache_hit:false,
  dias_consultados:['2026-09-01','2026-09-02'],
  detalle:[{fecha:'2026-09-01', division:'NOA', sector:'LB', cantidad:83}, {fecha:'2026-09-01',division:'NOA',sector:'TV',cantidad:20}],
};
const context = vm.createContext({$, Date, Number, Set, Map, URLSearchParams, esc:String, num:String, pct:value=>`${value}%`,
  fetch: async url => { requests.push(url); return {ok:true,json:async()=>result}; },
});
vm.runInContext(html.slice(html.indexOf('  let productionData = null;'), html.indexOf('  function setMainSection(next)')), context);
(async () => {
  $('prod-operation').value = 'CLARK_SPC';
  $('prod-from').value = '2026-09-01';
  $('prod-to').value = '2026-10-01';
  await vm.runInContext('loadProduction()', context);
  assert.equal(requests.length, 0);
  assert($('prod-status').textContent.includes('un mes'));
  $('prod-to').value = '2026-09-30';
  await vm.runInContext('loadProduction()', context);
  assert.equal(requests.length, 1);
  assert(requests[0].includes('/produccion/oracle?'));
  assert(requests[0].includes('operacion=CLARK_SPC'));
  assert($('prod-status').textContent.includes('Consulta nueva'));
  assert($('prod-results').innerHTML.includes('>103</div>'));
  assert($('prod-results').innerHTML.includes('unidades registradas'));
  assert(!$('prod-results').innerHTML.includes('Bultos preparados'));
  $('prod-sector').value = 'LB';
  vm.runInContext('renderProduction()', context);
  assert($('prod-results').innerHTML.includes('>83</div>'));
  assert($('prod-results').innerHTML.includes('>0</td>'));
  vm.runInContext("setProductionTab('detalle'); setProductionTab('kpis');", context);
  assert.equal(requests.length, 1, 'Filters and KPI tabs must not call Oracle');
  vm.runInContext('resetProduction()', context);
  assert.equal($('prod-to').max, '2026-09-30');
  assert(!$('prod-results').innerHTML.includes('>83</div>'));
  // Todas las consultas conservan Oracle como origen, tambien al elegir Picking.
  $('prod-operation').value = 'PICKING';
  await vm.runInContext('loadProduction()', context);
  assert(requests[1].includes('/produccion/oracle?'));
  assert(requests[1].includes('operacion=PICKING'));
  console.log('Production UI: Oracle only, no source selector, one-month limit, units and filters OK');
})().catch(error => {console.error(error); process.exitCode=1;});
