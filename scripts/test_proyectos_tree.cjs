const fs=require('node:fs');
const vm=require('node:vm');
const assert=require('node:assert/strict');
const source=fs.readFileSync('static/js/proyectos.js','utf8');
const start=source.indexOf('    const treeFilterKey=');
const end=source.indexOf("    $('tasks').innerHTML=",start);
const calculate=new vm.Script(`(function(){${source.slice(start,end)}return displayRows.map(r=>r.t.id);})()`);
const context=vm.createContext({state:{collapsed:new Set([1,2])},selected:'',search:'',owner:'Ana',projectOwner:'',activeOnly:true,filtering:true,visible:new Set([1,2,3]),flat:[{t:{id:1},depth:0,root:1},{t:{id:2},depth:1,root:1},{t:{id:3},depth:2,root:1},{t:{id:4},depth:0,root:4}]});
const rows=()=>Array.from(calculate.runInContext(context));
assert.deepEqual(rows(),[1,2,3]); // Aplicar filtro revela coincidencias.
context.state.collapsed=new Set([1,2]);
assert.deepEqual(rows(),[1]); // Contraer todo conserva el filtro.
context.state.collapsed.delete(1);
assert.deepEqual(rows(),[1,2]); // Flecha respeta niveles intermedios.
context.state.collapsed.clear();
assert.deepEqual(rows(),[1,2,3]); // Expandir todo.
context.search='nuevo';context.state.collapsed.add(1);
assert.deepEqual(rows(),[1,2,3]); // Un nuevo filtro revela resultados.
context.filtering=false;context.owner='';context.search='';context.state.collapsed.add(1);
assert.deepEqual(rows(),[1,4]); // Sin filtros sigue funcionando.
assert(!source.includes('aria-expanded="${filtering'));
console.log('OK: filtros, contraer, expandir, múltiples niveles y atributos accesibles.');
