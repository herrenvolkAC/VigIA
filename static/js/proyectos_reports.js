/* Reportes de Proyectos: filtros propios, sin modificar las tareas. */
window.ProjectReports = (() => {
  'use strict';
  const $=id=>document.getElementById(id);
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const date=s=>s?s.split('-').reverse().join('/'):'—';
  const pct=n=>`${Number(n).toLocaleString('es-AR',{maximumFractionDigits:1})} %`;
  const day=s=>{const [y,m,d]=s.split('-').map(Number);return Date.UTC(y,m-1,d)/86400000;};
  const states={pendiente:'Pendiente',en_curso:'En curso',cerrada:'Cerrada'};
  const situations={atrasada:'Atrasada',en_fecha:'En fecha',cerrada:'Cerrada en plazo / sin fecha real',cerrada_fuera_plazo:'Cerrada fuera de plazo'};
  const periods=[['past','Semanas anteriores'],['current','Semana actual'],['next','Próxima semana'],['future','Semanas posteriores']];
  const labels={projects:'Proyectos',projectOwners:'Responsable del proyecto',owners:'Responsable de la tarea',states:'Estados',situations:'Situación',periods:'Semanas'};
  let tasks=[],today='',callbacks={},records=[],options={},activeTab='indicators';
  const ownersApi=window.ProjectOwners;
  const selected={projects:null,projectOwners:null,owners:null,states:null,situations:null,periods:null};
  const matches=(key,value)=>selected[key]===null||selected[key].has(String(value));
  function rebuildRecords(){
    const byParent=new Map(),stack=[];records=[];
    for(const t of tasks){const key=t.parent_id||null;if(!byParent.has(key))byParent.set(key,[]);byParent.get(key).push(t);}
    for(const t of (byParent.get(null)||[]).slice().reverse())stack.push({task:t,root:t,path:t.nombre});
    while(stack.length){const r=stack.pop();records.push(r);for(const task of (byParent.get(r.task.id)||[]).slice().reverse())stack.push({task,root:r.root,path:`${r.path} / ${task.nombre}`});}
    options={projects:records.filter(r=>!r.task.parent_id).map(r=>[String(r.task.id),r.task.nombre]),projectOwners:ownersApi.options(records.filter(r=>!r.task.parent_id).map(r=>r.task)).map(u=>[u.key,u.label]),owners:[...new Set(tasks.filter(t=>t.parent_id).map(t=>t.responsable))].sort((a,b)=>a.localeCompare(b,'es')).map(v=>[v,v]),states:Object.entries(states),situations:Object.entries(situations),periods};
  }
  function selectionLabel(key){return selected[key]===null?'Todos':selected[key].size===0?'Ninguno':`${selected[key].size} seleccionados`;}
  function renderOptions(){
    const open=new Set([...$('report-multis').querySelectorAll('details[open]')].map(d=>d.dataset.filter));
    $('report-multis').innerHTML=Object.keys(labels).map(key=>`<details class="report-multi" data-filter="${key}" ${open.has(key)?'open':''}><summary>${labels[key]} · <span data-summary="${key}">${selectionLabel(key)}</span></summary><div class="report-multi-options"><div class="report-choice-actions"><button type="button" data-all="${key}">Todos</button><button type="button" data-none="${key}">Ninguno</button></div>${options[key].map(([value,label])=>`<label><input type="checkbox" data-report-filter="${key}" value="${esc(value)}" ${matches(key,value)?'checked':''}>${esc(label)}</label>`).join('')||'<span class="plan-note">Sin opciones</span>'}</div></details>`).join('');
  }
  function filtered(){
    const from=$('report-from').value,to=$('report-to').value,search=$('report-search').value.trim().toLocaleLowerCase('es');
    if(from&&to&&from>to)return [];
    const current=day(today),monday=current-(new Date(current*86400000).getUTCDay()+6)%7;
    return records.filter(({task:t,root,path})=>{
      if($('report-active-projects-only').checked&&!ownersApi.isActive(root))return false;
      if($('report-level').value==='leaves'&&t.children.length)return false;
      if($('report-level').value==='roots'&&t.parent_id)return false;
      if(!matches('projects',root.id)||!ownersApi.list(root).some(u=>matches('projectOwners',u.key))||!matches('owners',t.parent_id?t.responsable:'')||!matches('states',t.estado)||!matches('situations',t.situacion))return false;
      if(from&&t.fin<from||to&&t.inicio>to)return false;
      if(search&&!`${path} ${ownersApi.text(root)} ${t.parent_id?t.responsable:''} ${t.descripcion} ${t.ultimo_comentario?.texto||''}`.toLocaleLowerCase('es').includes(search))return false;
      if(selected.periods!==null){const start=day(t.inicio),end=day(t.fin);if(![...selected.periods].some(p=>p==='past'?start<monday:p==='current'?start<=monday+6&&end>=monday:p==='next'?start<=monday+13&&end>=monday+7:end>=monday+14))return false;}
      return true;
    });
  }
  const colors={pendiente:'#B25F00',en_curso:'#0B5FAE',cerrada:'#1F7A4D',atrasada:'#C8102E',en_fecha:'#0B5FAE',cerrada_fuera_plazo:'#8052A0'};
  function panel(title,note,body,wide=false){return `<section class="report-chart ${wide?'chart-wide':''}"><header><h4>${title}</h4><p>${note}</p></header>${body}</section>`;}
  function emptyChart(){return '<div class="chart-empty">Sin resultados con estos filtros.</div>';}
  function legend(entries){return `<div class="chart-legend">${entries.map(([key,label])=>`<span><i style="background:${colors[key]}"></i>${esc(label)}</span>`).join('')}</div>`;}
  function donut(entries,total,caption){
    if(!total)return emptyChart();
    const circumference=2*Math.PI*66;let offset=0;
    const rings=entries.map(([key,label,count])=>{const length=count/total*circumference;const segment=count?`<circle cx="100" cy="100" r="66" fill="none" stroke="${colors[key]}" stroke-width="26" stroke-dasharray="${length} ${circumference-length}" stroke-dashoffset="${-offset}" transform="rotate(-90 100 100)"><title>${esc(label)}: ${count} (${pct(count/total*100)})</title></circle>`:'';offset+=length;return segment;}).join('');
    return `<div class="chart-donut-wrap"><svg class="chart-donut" viewBox="0 0 200 200" role="img" aria-label="${esc(entries.map(([,label,n])=>`${label}: ${n}`).join(', '))}"><circle cx="100" cy="100" r="66" fill="none" stroke="#e7ece8" stroke-width="26"/>${rings}<text x="100" y="97" text-anchor="middle" class="donut-total">${total}</text><text x="100" y="118" text-anchor="middle" class="donut-caption">${caption}</text></svg><div class="chart-donut-legend">${entries.map(([key,label,n])=>`<div><i style="background:${colors[key]}"></i><span>${esc(label)}</span><strong>${n}</strong><small>${pct(n/total*100)}</small></div>`).join('')}</div></div>`;
  }
  function renderCharts(rows){
    const total=rows.length;
    const stateEntries=Object.entries(states).map(([key,label])=>[key,label,rows.filter(r=>r.task.estado===key).length]);
    const situationEntries=Object.entries(situations).map(([key,label])=>[key,label,rows.filter(r=>r.task.situacion===key).length]);
    const groupByProject=$('report-owner-group').value==='project';
    const owners=new Map(),projects=new Map();
    for(const {task:t,root} of rows){
      const participants=groupByProject?ownersApi.list(root).map(u=>({key:u.key,label:u.username?`${u.nombre} (${u.username})`:u.nombre})):[{key:t.parent_id?t.responsable:'__project__',label:t.parent_id?t.responsable:'Proyectos (sin responsable de tarea)'}];
      for(const participant of participants){const ownerName=participant.key;
      if(!owners.has(ownerName))owners.set(ownerName,{name:participant.label,total:0,pendiente:0,en_curso:0,cerrada:0,late:0});
      const owner=owners.get(ownerName);owner.total++;owner[t.estado]++;if(t.situacion==='atrasada')owner.late++;
      }
      if(!projects.has(root.id))projects.set(root.id,{name:root.nombre,weight:0,actual:0,planned:0});
      const project=projects.get(root.id),weight=Math.max(1,day(t.fin)-day(t.inicio));
      project.weight+=weight;project.actual+=t.avance*weight;project.planned+=t.estimado*weight;
    }
    const sortedOwners=[...owners.values()].map(x=>[x.name,x]).sort((a,b)=>b[1].total-a[1].total||a[0].localeCompare(b[0],'es'));
    const maxOwner=Math.max(1,...sortedOwners.map(([,x])=>x.total));
    const ownerBars=total?legend(Object.entries(states))+`<div class="chart-scroll">${sortedOwners.map(([name,x])=>`<div class="chart-owner-row"><div class="chart-owner-name" title="${esc(name)}">${esc(name)}<small>${x.late?`${x.late} con atraso`:'Sin atrasos abiertos'}</small></div><div class="chart-stacked" role="img" aria-label="${esc(name)}: ${x.pendiente} pendientes, ${x.en_curso} en curso, ${x.cerrada} cerrados"><div style="width:${x.total/maxOwner*100}%">${Object.keys(states).map(key=>`<span style="width:${x[key]/x.total*100}%;background:${colors[key]}" title="${esc(name)} · ${states[key]}: ${x[key]}">${x[key]||''}</span>`).join('')}</div></div><strong>${x.total}</strong></div>`).join('')}</div>`:emptyChart();
    const projectBars=total?`<div class="chart-legend"><span><i style="background:#0B5FAE"></i>Estimado</span><span><i style="background:#1F7A4D"></i>Real</span></div><div class="chart-scroll">${[...projects.values()].sort((a,b)=>a.name.localeCompare(b.name,'es')).map(p=>{const expected=p.planned/p.weight,actual=p.actual/p.weight;return `<div class="chart-project-row"><div title="${esc(p.name)}">${esc(p.name)}</div><div class="chart-progress-pair"><div><span class="chart-progress-track"><span style="width:${expected}%;background:#0B5FAE"></span></span><span>${pct(expected)}</span></div><div><span class="chart-progress-track"><span style="width:${actual}%;background:#1F7A4D"></span></span><span>${pct(actual)}</span></div></div></div>`;}).join('')}</div>`:emptyChart();
    const now=day(today),monday=now-(new Date(now*86400000).getUTCDay()+6)%7;
    const weeks=Array.from({length:8},(_,index)=>{const start=monday+(index-2)*7,end=start+6;const counts={pendiente:0,en_curso:0,cerrada:0};for(const {task:t} of rows)if(day(t.inicio)<=end&&day(t.fin)>=start)counts[t.estado]++;return {start,end,counts,total:Object.values(counts).reduce((a,b)=>a+b,0)};});
    const maxWeek=Math.max(1,...weeks.map(w=>w.total));
    const weekly=total?legend(Object.entries(states))+`<div class="chart-week-scroll"><div class="chart-weeks">${weeks.map(w=>{const iso=new Date(w.start*86400000).toISOString().slice(0,10),isCurrent=w.start===monday;return `<div class="chart-week ${isCurrent?'current-week':''}"><strong>${w.total}</strong><div class="chart-week-track"><div class="chart-week-stack" style="height:${w.total/maxWeek*100}%" role="img" aria-label="Semana del ${date(iso)}: ${w.counts.pendiente} pendientes, ${w.counts.en_curso} en curso, ${w.counts.cerrada} cerrados">${Object.keys(states).map(key=>`<span style="height:${w.total?w.counts[key]/w.total*100:0}%;background:${colors[key]}" title="Semana del ${date(iso)} · ${states[key]}: ${w.counts[key]}"></span>`).join('')}</div></div><span>${date(iso).slice(0,5)}</span><small>${isCurrent?'Esta semana':iso.slice(0,4)}</small></div>`;}).join('')}</div></div>`:emptyChart();
    $('report-charts').innerHTML=
      panel('Distribución por estado','Proporción de pendientes, en curso y cerrados.',donut(stateEntries,total,'registros'))+
      panel('Situación de los plazos','Distingue atrasos abiertos y cierres fuera de plazo.',donut(situationEntries,total,'registros'))+
      panel(groupByProject?'Carga por responsable del proyecto':'Carga por responsable de la tarea',groupByProject?'Incluye principal y corresponsables. Cada registro aparece para cada responsable; las barras no se suman como proyectos únicos.':'Registros filtrados, agrupados por quien ejecuta cada tarea. Los proyectos no tienen responsable de tarea.',ownerBars)+
      panel('Avance estimado vs. real por proyecto','Promedios ponderados por duración de los registros filtrados. Escala de 0 a 100 %.',projectBars)+
      panel('Carga planificada por semana','Dos semanas anteriores, la actual y cinco futuras. Una tarea se cuenta en cada semana que abarca; las columnas no se suman como tareas únicas.',weekly,true);
  }
  function render(){
    if(!today)return;
    const rows=filtered();
    const invalid=$('report-from').value&&$('report-to').value&&$('report-from').value>$('report-to').value;
    $('report-summary').textContent=invalid?'El rango de fechas no es válido: Desde debe ser anterior o igual a Hasta.':`${rows.length} registros · Fechas sobre el período planificado, con coincidencia por superposición · Semanas de lunes a domingo. ${$('report-level').value==='all'?'Incluye resúmenes y subtareas; los conteos corresponden a filas.':'Los conteos corresponden al nivel seleccionado.'}`;
    $('report-summary').classList.toggle('form-error',Boolean(invalid));
    ProjectSummary.update(rows.map(r=>r.task.id),today);
    renderCharts(rows);
    $('report-rows').innerHTML=rows.map(({task:t,root,path})=>`<tr><td>${esc(root.nombre)}</td><td><button type="button" class="link-row" data-report-edit="${t.id}">${esc(t.nombre)}</button><small class="report-path">${esc(path)}</small></td><td>${esc(ownersApi.text(root))}</td><td>${t.parent_id?esc(t.responsable):'—'}</td><td>${states[t.estado]}</td><td class="${t.situacion==='atrasada'?'late':''}">${situations[t.situacion]||'—'}</td><td>${date(t.inicio)}</td><td>${date(t.fin)}</td><td>${date(t.inicio_real)}</td><td>${date(t.fin_real)}</td><td>${pct(t.estimado)}</td><td>${pct(t.avance)}</td><td>${Number(t.horas).toLocaleString('es-AR')}</td><td class="description-cell">${esc(t.descripcion)}</td><td class="last-comment-cell">${t.ultimo_comentario?`<button type="button" class="comment-preview" data-report-detail="${t.ultimo_comentario.tarea_id}"><small>${esc(new Date(t.ultimo_comentario.created_at.replace(' ','T')+'Z').toLocaleString('es-AR',{timeZone:'America/Argentina/Buenos_Aires'}))} · ${esc(t.ultimo_comentario.usuario)} · ${esc(t.ultimo_comentario.tarea_nombre)}</small><span>${esc(t.ultimo_comentario.texto)}</span></button>`:'—'}</td></tr>`).join('')||'<tr><td colspan="15" class="empty-row">Sin resultados con estos filtros.</td></tr>';
    for(const key of Object.keys(labels)){const label=$('report-multis').querySelector(`[data-summary="${key}"]`);if(label)label.textContent=selectionLabel(key);}
  }
  function switchTab(name){activeTab=name;for(const tab of ['indicators','grid']){const on=tab===activeTab;$(`report-${tab}`).hidden=!on;$(`report-tab-${tab}`).setAttribute('aria-selected',String(on));$(`report-tab-${tab}`).tabIndex=on?0:-1;}}
  function init(actions){
    ProjectSummary.init();
    callbacks=actions;$('report-refresh').onclick=()=>callbacks.refresh();
    $('report-multis').onchange=event=>{const key=event.target.dataset.reportFilter;if(!key)return;const chosen=[...$('report-multis').querySelectorAll(`[data-report-filter="${key}"]:checked`)].map(e=>e.value);selected[key]=chosen.length===options[key].length?null:new Set(chosen);render();};
    $('report-multis').onclick=event=>{const button=event.target.closest('[data-all],[data-none]');if(!button)return;const key=button.dataset.all||button.dataset.none;selected[key]=button.dataset.all?null:new Set();renderOptions();render();};
    for(const id of ['report-level','report-from','report-to','report-owner-group','report-active-projects-only'])$(id).onchange=render;
    $('report-search').oninput=render;
    $('report-clear').onclick=()=>{for(const key of Object.keys(selected))selected[key]=null;$('report-from').value='';$('report-to').value='';$('report-search').value='';$('report-level').value='leaves';$('report-owner-group').value='task';$('report-active-projects-only').checked=false;renderOptions();render();};
    $('report-upcoming').onclick=()=>{const n=day(today),monday=n-(new Date(n*86400000).getUTCDay()+6)%7;$('report-from').value=new Date(monday*86400000).toISOString().slice(0,10);$('report-to').value='';selected.states=new Set(['pendiente','en_curso']);selected.periods=new Set(['current','next','future']);renderOptions();render();};
    const reportTabs=['indicators','grid'];
    for(const name of reportTabs){$(`report-tab-${name}`).onclick=()=>switchTab(name);$(`report-tab-${name}`).onkeydown=event=>{if(['ArrowLeft','ArrowRight','Home','End'].includes(event.key)){event.preventDefault();const next=event.key==='Home'?reportTabs[0]:event.key==='End'?reportTabs.at(-1):reportTabs[(reportTabs.indexOf(name)+(event.key==='ArrowRight'?1:reportTabs.length-1))%reportTabs.length];switchTab(next);$(`report-tab-${next}`).focus();}};}
    $('report-rows').onclick=event=>{const edit=event.target.closest('[data-report-edit]'),detail=event.target.closest('[data-report-detail]');if(edit)callbacks.edit(tasks.find(t=>t.id===Number(edit.dataset.reportEdit)));if(detail)callbacks.detail(Number(detail.dataset.reportDetail)).catch(e=>{$('report-summary').textContent=e.message;});};
  }
  return {init,update(next,date){tasks=next;today=date;ProjectSummary.invalidate();rebuildRecords();renderOptions();render();}};
})();
