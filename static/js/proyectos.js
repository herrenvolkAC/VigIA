(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const state = {tasks:[], revision:0, collapsed:new Set(), initialized:false, view:'table', busy:false, detailId:null, editRevision:0, detailRevision:0, editVersion:null, inline:null, draft:null};
  const owners=window.ProjectOwners;
  const names = {pendiente:'Pendiente',en_curso:'En curso',cerrada:'Cerrada'};
  const pct = n => `${Number(n).toLocaleString('es-AR',{maximumFractionDigits:1})} %`;
  const number = n => Number(n).toLocaleString('es-AR',{maximumFractionDigits:2});
  const dateLabel = s => s ? s.split('-').reverse().join('/') : '—';
  const dateTime=value=>new Date(value.replace(' ','T')+'Z').toLocaleString('es-AR',{timeZone:'America/Argentina/Buenos_Aires'});
  const needsDescription=(task,parentId=task?.parent_id)=>!parentId||Boolean(task?.children.length);
  function latestComment(task){const comment=task.ultimo_comentario;return comment?`<button type="button" class="comment-preview" data-action="detail" data-id="${comment.tarea_id}" title="Ver los comentarios de la tarea de origen"><small>${esc(dateTime(comment.created_at))} · ${esc(comment.usuario)}${comment.tarea_id!==task.id?` · ${esc(comment.tarea_nombre)}`:''}</small><span>${esc(comment.texto)}</span></button>`:'<span class="plan-note">Sin comentarios</span>';}
  function message(t, error=false){$('message').textContent=t;$('message').classList.toggle('error',error);}
  async function api(path='', options={}) {
    const r = await fetch(`/api/proyectos${path}`,{credentials:'same-origin',headers:{'Content-Type':'application/json'},...options});
    if(r.status===401){location.replace('/login?next=/proyectos');throw new Error('Sesión vencida.');}
    const d = await r.json().catch(()=>({}));
    if(!r.ok) throw new Error(typeof d.detail==='string' ? d.detail : Array.isArray(d.detail)?d.detail.map(e=>e.msg.replace('Value error, ','')).join(' · '):'No se pudo guardar.');
    return d;
  }
  const projectTeam=window.createProjectTeamEditor(api,state);
  function flattened(){
    const children = new Map();
    for(const t of state.tasks){const key=t.parent_id || null;if(!children.has(key))children.set(key,[]);children.get(key).push(t);}
    const result=[], stack=(children.get(null)||[]).slice().reverse().map(t=>({t,depth:0,root:t.id}));
    while(stack.length){const row=stack.pop();result.push(row);for(const t of (children.get(row.t.id)||[]).slice().reverse())stack.push({t,depth:row.depth+1,root:row.root});}
    return result;
  }
  function safePlannerUrl(value){try{const url=new URL(value);return url.protocol==='https:'&&['planner.cloud.microsoft','tasks.office.com','planner.microsoft.com'].includes(url.hostname)&&!url.username&&!url.password&&(!url.port||url.port==='443')?url.href:'';}catch{return '';}}
  function plannerLink(task){const url=safePlannerUrl(task.planner_url||task.planner_url_proyecto||'');return url?`<a class="ghost-btn planner-open" href="${esc(url)}" target="_blank" rel="noopener noreferrer" title="${task.planner_url?'Abrir vínculo de esta tarea en Planner':'Abrir vínculo del proyecto en Planner'}">Abrir Planner</a>`:'';}
  function plannerTarget(value){
    const result={plan_id:null,task_id:null};
    try{const url=new URL(value),parts=url.pathname.split('/').filter(Boolean).map(decodeURIComponent),lower=parts.map(p=>p.toLowerCase());
      const guid=/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
      if(lower.includes('premiumplan')){const plan=parts[lower.indexOf('premiumplan')+1];if(guid.test(plan))result.plan_id=plan.toLowerCase();const task=lower.includes('task')?parts[lower.indexOf('task')+1]:[...url.searchParams].find(([key])=>key.toLowerCase()==='taskid')?.[1];if(task&&guid.test(task))result.task_id=task.toLowerCase();}
    }catch{}return result;
  }
  function updatePlannerLink(){
    const input=$('task-planner-url'),raw=input.value.trim(),url=safePlannerUrl(raw);input.setCustomValidity(raw&&!url?'Ingresá un vínculo HTTPS válido de Microsoft Planner.':'');
    const link=$('task-planner-open');link.hidden=!url;if(url)link.href=url;else link.removeAttribute('href');
    const target=plannerTarget(url);
    $('task-planner-hint').textContent=!raw?'Usá “Copiar vínculo a la tarea” en Planner y pegalo aquí. VigIA identifica el plan y la tarea automáticamente.':!url?'El vínculo debe pertenecer a Microsoft Planner.':target.task_id?`Tarea reconocida automáticamente · ID: ${target.task_id}`:'Este enlace abre el plan, pero no identifica una tarea. Usá “Copiar vínculo a la tarea” para asociarla.';
    $('task-planner-hint').title=target.plan_id?`Plan de Planner: ${target.plan_id}`:'';
  }
  $('task-planner-url').oninput=updatePlannerLink;
  function editCell(task,field,html,cls=''){
    const derived=task.children.length&&['inicio','fin','fin_real','avance'].includes(field);
    return `<td class="${cls} ${derived?'derived':'editable'}" ${derived?'title="Calculado desde subtareas"':`data-field="${field}" tabindex="0" title="Doble clic o Enter para editar"`}>${html}</td>`;
  }
  function taskPayload(task){return {revision:state.revision,version:task.version,parent_id:task.parent_id,nombre:task.nombre,responsable:task.responsable,responsable_usuario:task.responsable_usuario||null,corresponsables:(task.corresponsables||[]).map(u=>u.username),inicio:task.inicio,fin:task.fin,inicio_real:task.inicio_real||null,fin_real:task.fin_real||null,avance:task.avance,estado:task.estado,descripcion:task.descripcion||'',planner_url:task.planner_url||''};}
  function render(){
    if(state.inline||state.draft){message('Guardá o cancelá la edición de la línea antes de cambiar los filtros.',true);return;}
    const roots=state.tasks.filter(t=>!t.parent_id), selected=$('project-filter').value;
    $('project-filter').innerHTML='<option value="">Todos</option>'+roots.map(t=>`<option value="${t.id}">${esc(t.nombre)}</option>`).join('');
    $('project-filter').value=selected;
    const owner=$('owner-filter').value;
    $('owner-filter').innerHTML='<option value="">Todos</option>'+[...new Set(state.tasks.filter(t=>t.parent_id).map(t=>t.responsable))].sort((a,b)=>a.localeCompare(b,'es')).map(name=>`<option value="${esc(name)}">${esc(name)}</option>`).join('');
    $('owner-filter').value=owner;
    const projectOwner=$('project-owner-filter').value;
    $('project-owner-filter').innerHTML='<option value="">Todos</option>'+owners.options(roots).map(u=>`<option value="${esc(u.key)}">${esc(u.label)}</option>`).join('');
    $('project-owner-filter').value=projectOwner;
    const activeOnly=$('active-projects-only').checked;
    const allowedProjects=new Set(roots.filter(t=>!activeOnly||owners.isActive(t)).map(t=>t.id));
    const flat=flattened().filter(r=>allowedProjects.has(r.root));
    const included=new Set(flat.map(r=>r.t.id));
    const leaves=state.tasks.filter(t=>included.has(t.id)&&!t.children.length);
    $('k-projects').textContent=allowedProjects.size;$('k-tasks').textContent=leaves.length;
    $('k-late').textContent=leaves.filter(t=>t.situacion==='atrasada').length;
    $('k-closed').textContent=leaves.filter(t=>t.avance===100).length;
    const search=$('search').value.trim().toLocaleLowerCase('es'), visible=new Set();
    const byId=new Map(state.tasks.map(t=>[t.id,t]));
    const filtering=Boolean(search||owner||projectOwner);
    if(filtering)for(const {t,root} of flat){if(selected&&String(root)!==selected)continue;if((!owner||(t.parent_id&&t.responsable===owner))&&(!projectOwner||owners.list(byId.get(root)).some(u=>u.key===projectOwner))&&`${t.nombre} ${t.responsable} ${owners.text(byId.get(root))}`.toLocaleLowerCase('es').includes(search)){let cur=t;while(cur){visible.add(cur.id);cur=byId.get(cur.parent_id);}}}
    // Abrir coincidencias solo al cambiar el filtro; luego respetar los controles del árbol.
    const treeFilterKey=JSON.stringify([selected,search,owner,projectOwner,activeOnly]);
    if(state.treeFilterKey!==treeFilterKey){
      if(filtering)for(const id of visible)state.collapsed.delete(id);
      state.treeFilterKey=treeFilterKey;
    }
    let hiddenDepth=null;
    const displayRows=flat.filter(({t,depth,root})=>{
      if(selected&&String(root)!==selected)return false;
      if(filtering&&!visible.has(t.id))return false;
      if(hiddenDepth!==null&&depth>hiddenDepth)return false;
      hiddenDepth=null;if(state.collapsed.has(t.id))hiddenDepth=depth;return true;
    });
    $('tasks').innerHTML=displayRows.map(({t,depth})=>{
      const delta=t.avance-t.estimado, diff=Math.abs(delta)<0.05?0:delta;
      return `<tr data-task-id="${t.id}" class="${t.children.length?'summary-row':''}">
        <td class="task-name editable" data-field="nombre" tabindex="0" title="Doble clic para editar"><div class="task-title" style="padding-left:${depth*22}px">${t.children.length?`<button class="tree-toggle" data-action="toggle" data-id="${t.id}" aria-label="${state.collapsed.has(t.id)?'Expandir':'Contraer'} ${esc(t.nombre)}" aria-expanded="${!state.collapsed.has(t.id)}">${state.collapsed.has(t.id)?'▸':'▾'}</button>`:'<span class="tree-spacer"></span>'}<span class="task-label">${esc(t.nombre)}</span></div></td>
        ${t.parent_id?`<td title="Asignado en la tarea principal del proyecto">${esc(owners.text(t))}</td>`:editCell(t,'responsable',esc(owners.text(t)))}${t.parent_id?editCell(t,'responsable',esc(t.responsable)):'<td class="plan-note">—</td>'}${editCell(t,'inicio',dateLabel(t.inicio),'mono')}${editCell(t,'fin',dateLabel(t.fin),'mono')}
        ${editCell(t,'inicio_real',dateLabel(t.inicio_real),'mono')}${editCell(t,'fin_real',dateLabel(t.fin_real),'mono')}
        <td class="progress-cell estimated">${pct(t.estimado)}<progress max="100" value="${t.estimado}" aria-label="Avance estimado"></progress></td>${editCell(t,'avance',`${pct(t.avance)}<progress max="100" value="${t.avance}" aria-label="Avance real"></progress>`,'progress-cell')}
        <td class="${diff<0?'late':diff>0?'ahead':''}">${diff>0?'+':''}${number(diff)} pp</td>${editCell(t,'estado',`<span class="state ${t.estado==='cerrada'?'ok':t.situacion==='atrasada'?'bad':'info'}">${t.situacion==='atrasada'?'Atrasada':names[t.estado]}</span>${t.situacion==='cerrada_fuera_plazo'?'<small class="late">Fuera de plazo</small>':''}`)}<td class="mono">${number(t.horas)} h</td>
        <td><div class="task-actions">${plannerLink(t)}<button class="ghost-btn" data-action="edit" data-id="${t.id}">Detalle</button><button class="ghost-btn" data-action="add" data-id="${t.id}">+ Subtarea</button><button class="ghost-btn" data-action="detail" data-id="${t.id}">Comentarios / Horas</button>${t.parent_id?`<button class="ghost-btn" data-action="delete" data-id="${t.id}" aria-label="Eliminar subtarea ${esc(t.nombre)}">Eliminar</button>`:''}</div></td>${editCell(t,'descripcion',`<span class="grid-description" title="${esc(t.descripcion||'')}">${esc(t.descripcion)||'—'}</span>`,'description-cell')}<td class="last-comment-cell">${latestComment(t)}</td></tr>`;
    }).join('')||'<tr><td colspan="15" class="empty-row">Sin tareas para mostrar con estos filtros.</td></tr>';
    state.displayRows=displayRows;state.filtering=filtering;
    renderGantt(displayRows,filtering);
    ProjectReports.update(state.tasks,state.today);
  }
  const dayNumber=value=>{const [y,m,d]=value.split('-').map(Number);return Date.UTC(y,m-1,d)/86400000;};
  function renderGantt(rows,filtering){
    if(!rows.length){$('gantt').innerHTML='<p class="empty-row">Sin tareas para mostrar con estos filtros.</p>';return;}
    let first=Infinity,last=-Infinity;
    for(const {t} of rows){first=Math.min(first,dayNumber(t.inicio));last=Math.max(last,dayNumber(t.fin),t.fin_real?dayNumber(t.fin_real):t.inicio_real?dayNumber(state.today):dayNumber(t.fin));if(t.inicio_real)first=Math.min(first,dayNumber(t.inicio_real));}
    const scale=$('gantt-scale').value;
    if(scale==='week'){first-=((new Date(first*86400000).getUTCDay()+6)%7);last+=6-((new Date(last*86400000).getUTCDay()+6)%7);}
    if(scale==='month'){const a=new Date(first*86400000),b=new Date(last*86400000);first=Date.UTC(a.getUTCFullYear(),a.getUTCMonth(),1)/86400000;last=Date.UTC(b.getUTCFullYear(),b.getUTCMonth()+1,0)/86400000;}
    const days=last-first+1,width=Math.min(12000,Math.max(800,days*(scale==='day'?30:scale==='week'?15:4))),step=scale==='week'?7:1;
    const position=day=>(day-first)/days*100;
    let ticks='';const boundaries=[];
    for(let day=first;day<=last;){
      const date=new Date(day*86400000),iso=date.toISOString().slice(0,10);
      const end=scale==='month'?Date.UTC(date.getUTCFullYear(),date.getUTCMonth()+1,1)/86400000:day+step;
      const label=scale==='month'?date.toLocaleDateString('es-AR',{month:'short',year:'numeric',timeZone:'UTC'}):scale==='week'?`Sem. ${dateLabel(iso).slice(0,5)}`:dateLabel(iso).slice(0,5);
      boundaries.push(position(day));
      ticks+=`<span class="gantt-tick gantt-period" style="left:${position(day)}%;width:${(end-day)/days*100}%" title="${esc(label)}">${esc(label)}${scale==='month'?'':`<small>${iso.slice(0,4)}</small>`}</span>`;
      day=end;
    }
    const today=dayNumber(state.today),todayLine=today>=first&&today<=last?`<span class="gantt-today" style="left:${position(today+0.5)}%" title="Hoy · ${dateLabel(state.today)}"></span>`:'';
    const gridSize=(scale==='month'?30:step)/days*100;
    const gridImage=`linear-gradient(to right,${boundaries.flatMap(x=>[`transparent ${x}%`,`var(--rule) ${x}%`,`var(--rule) calc(${x}% + 1px)`,`transparent calc(${x}% + 1px)`]).join(',')})`;
    $('gantt').innerHTML=`<div class="gantt-chart" style="--timeline-width:${width}px;--grid-size:${gridSize}%;--gantt-grid:${gridImage}"><div class="gantt-row gantt-axis"><div class="gantt-name">Tarea / Responsables</div><div class="gantt-track">${ticks}${todayLine}</div></div>`+rows.map(({t,depth})=>{
      const left=position(dayNumber(t.inicio)),barWidth=(dayNumber(t.fin)-dayNumber(t.inicio)+1)/days*100;
      const label=`${t.nombre} · Proyecto: ${owners.text(t)} · Tarea: ${t.responsable_tarea||'—'} · Plan: ${dateLabel(t.inicio)} a ${dateLabel(t.fin)} · Fechas reales: ${dateLabel(t.inicio_real)} a ${dateLabel(t.fin_real)} · Real ${pct(t.avance)} · Estimado ${pct(t.estimado)}`;
      const realBar=t.inicio_real?`<span class="gantt-actual-period" style="left:${position(dayNumber(t.inicio_real))}%;width:${Math.max(1,dayNumber(t.fin_real||state.today)-dayNumber(t.inicio_real)+1)/days*100}%" title="Fechas reales: ${dateLabel(t.inicio_real)} a ${dateLabel(t.fin_real)||'en curso'}"></span>`:'';
      return `<div class="gantt-row ${t.children.length?'gantt-summary':''}"><div class="gantt-name" style="padding-left:${8+Math.min(depth,8)*15}px">${t.children.length?`<button type="button" class="tree-toggle" data-action="toggle" data-id="${t.id}" aria-label="Expandir o contraer ${esc(t.nombre)}" aria-expanded="${!state.collapsed.has(t.id)}">${state.collapsed.has(t.id)?'▸':'▾'}</button>`:'<span class="tree-spacer"></span>'}<button class="link-row" type="button" data-action="edit" data-id="${t.id}" title="${esc(label)}">${esc(t.nombre)}<small>Proyecto: ${esc(owners.text(t))}${t.parent_id?` · Tarea: ${esc(t.responsable)}`:''}</small></button></div><div class="gantt-track">${todayLine}${realBar}<button type="button" class="gantt-bar" data-action="edit" data-id="${t.id}" style="left:${left}%;width:${barWidth}%" title="${esc(label)}" aria-label="${esc(label)}"><span class="gantt-real" style="width:${t.avance}%"></span><span class="gantt-expected" style="left:${t.estimado}%"></span><span class="gantt-percent">${pct(t.avance)}</span></button></div></div>`;
    }).join('')+'</div>';
  }
  async function load(){if(state.inline||state.draft){message('Guardá o cancelá la edición de la línea antes de actualizar.',true);return;}const d=await api();await projectTeam.load();state.tasks=d.tareas;if(!state.initialized){state.collapsed=new Set(state.tasks.filter(t=>t.children.length).map(t=>t.id));state.initialized=true;}state.revision=d.revision;state.today=d.hoy;state.userName=d.nombre_usuario||d.usuario;state.username=d.usuario;$('user-label').textContent=d.usuario;$('plan-date').textContent=`Al ${dateLabel(d.hoy)} · Días corridos`;render();message('Plan actualizado. Todos los integrantes habilitados pueden editar.');}
  const calendar={year:0,month:0,mode:'start'};
  function calendarDate(year,month,day){return `${String(year).padStart(4,'0')}-${String(month+1).padStart(2,'0')}-${String(day).padStart(2,'0')}`;}
  function showCalendarMonth(value){const [year,month]=value.split('-').map(Number);calendar.year=year;calendar.month=month-1;renderCalendar();}
  function renderCalendar(){
    const start=$('task-start').value,end=$('task-end').value,locked=$('task-start').disabled;
    const first=new Date(calendar.year,calendar.month,1,12),count=new Date(calendar.year,calendar.month+1,0,12).getDate();
    $('calendar-month').textContent=first.toLocaleDateString('es-AR',{month:'long',year:'numeric'});
    $('calendar-start').textContent=`Inicio · ${dateLabel(start)}`;$('calendar-end').textContent=`Fin · ${dateLabel(end)}`;
    for(const mode of ['start','end']){$(`calendar-${mode}`).classList.toggle('active',calendar.mode===mode);$(`calendar-${mode}`).setAttribute('aria-current',String(calendar.mode===mode));}
    let html='<span></span>'.repeat((first.getDay()+6)%7);
    for(let day=1;day<=count;day++){
      const value=calendarDate(calendar.year,calendar.month,day),isStart=value===start,isEnd=value===end,inRange=value>=start&&value<=end;
      html+=`<button type="button" data-date="${value}" class="calendar-day ${inRange?'in-range':''} ${isStart?'range-start':''} ${isEnd?'range-end':''} ${value===state.today?'today':''}" ${locked?'disabled':''} aria-label="${dateLabel(value)}${isStart?' · Inicio':''}${isEnd?' · Fin':''}" aria-pressed="${inRange}">${day}</button>`;
    }
    $('calendar-days').innerHTML=html;
    $('calendar-hint').textContent=locked?'Fechas calculadas desde las subtareas.':`${calendar.mode==='start'?'Primer clic: inicio.':'Segundo clic: fin.'} Luego se repite la secuencia. Podés cambiar de mes.`;
  }
  function moveCalendar(delta){calendar.month+=delta;if(calendar.month<0){calendar.month=11;calendar.year--;}else if(calendar.month>11){calendar.month=0;calendar.year++;}renderCalendar();}
  $('calendar-prev').onclick=()=>moveCalendar(-1);$('calendar-next').onclick=()=>moveCalendar(1);
  $('calendar-days').onclick=ev=>{
    const button=ev.target.closest('button[data-date]');if(!button||$('task-start').disabled)return;
    const value=button.dataset.date;
    if(calendar.mode==='start'){$('task-start').value=value;$('task-end').value=value;calendar.mode='end';}
    else{$('task-end').value=value;if($('task-start').value>value)$('task-start').value=value;calendar.mode='start';}
    renderCalendar();
  };
  for(const mode of ['start','end'])$(`task-${mode}`).onchange=()=>{const value=$(`task-${mode}`).value;if(value)showCalendarMonth(value);};
  function openEditor(task=null,parentId=null){
    if(state.inline||state.draft){message('Guardá o cancelá la edición de la línea actual.',true);return;}
    state.editRevision=state.revision;state.editVersion=task?.version??null;
    $('task-form').reset();$('task-planner-url').value=task?.planner_url||'';updatePlannerLink();$('editor-error').textContent='';$('task-id').value=task?.id||'';
    $('editor-title').textContent=task?'Editar tarea':parentId?'Nueva subtarea':'Nuevo proyecto';
    const excluded=new Set(task?[task.id]:[]);
    for(const {t} of flattened())if(excluded.has(t.parent_id))excluded.add(t.id);
    $('task-parent').innerHTML='<option value="">Sin madre · Proyecto</option>'+flattened().filter(({t})=>!excluded.has(t.id)).map(({t,depth})=>`<option value="${t.id}">${esc('· '.repeat(depth)+t.nombre)}</option>`).join('');
    $('task-parent').value=task?.parent_id||parentId||'';
    const parent=state.tasks.find(t=>t.id===parentId);
    $('task-name').value=task?.nombre||'';$('task-owner').value=task?.responsable||parent?.responsable||state.userName||'';
    const previousSibling=!task&&parentId?state.tasks.filter(t=>t.parent_id===parentId).reduce((last,t)=>!last||t.id>last.id?t:last,null):null;
    $('task-start').value=task?.inicio||previousSibling?.fin||parent?.inicio||state.today;
    $('task-end').value=task?.fin||parent?.fin||state.today;
    $('task-real-start').value=task?.inicio_real||'';$('task-real-end').value=task?.fin_real||'';
    $('task-real-start').max=state.today;$('task-real-end').max=state.today;
    $('task-progress').value=task?.avance??0;$('task-status').value=task?.estado||'pendiente';$('task-description').value=task?.descripcion||'';
    const summary=Boolean(task?.children.length);$('parent-note').hidden=!(summary || (parent && !parent.children.length));
    $('parent-note').textContent=summary?'Las fechas planificadas, el fin real y el avance se calculan desde las subtareas. Podés indicar un inicio real manual; vacío vuelve al cálculo automático. Cerrar esta tarea llevará sus subtareas al 100 %.':'Al agregar la primera subtarea, la tarea madre pasa a resumir las fechas y el avance de sus hijas.';
    for(const id of ['task-start','task-end','task-progress','task-real-end'])$(id).disabled=summary;
    $('task-real-start').disabled=false;
    $('task-real-start').title=summary?'Editable para cargas históricas. Dejar vacío para calcular desde las subtareas.':'Fecha de inicio real, editable.';
    calendar.mode='start';showCalendarMonth($('task-start').value);
    projectTeam.open(task);updateDescriptionRequirement();updateOwnerContext();
    $('editor').showModal();$('task-name').focus();
  }
  function updateOwnerContext(){
    const parentId=Number($('task-parent').value)||null;
    $('task-owner-label').textContent=parentId?'Responsable de la tarea':'Responsable principal del proyecto';
    projectTeam.context(Boolean(parentId));
    $('task-project-owner-note').hidden=!parentId;
    let root=state.tasks.find(t=>t.id===parentId);const seen=new Set();
    while(root?.parent_id&&!seen.has(root.id)){seen.add(root.id);root=state.tasks.find(t=>t.id===root.parent_id);}
    $('task-project-owner-note').textContent=parentId?`Responsable del proyecto: ${owners.text(root)||'—'} (se modifica en la tarea principal).`:'';
  }
  function updateDescriptionRequirement(){
    const task=state.tasks.find(t=>t.id===Number($('task-id').value));
    const required=needsDescription(task,Number($('task-parent').value)||null);
    $('task-description').required=required;$('description-label').textContent=required?'Descripción · obligatoria':'Descripción';
    $('task-description').setCustomValidity(required&&!$('task-description').value.trim()?'Completá la descripción de la tarea madre.':'');
  }
  $('task-parent').onchange=()=>{updateDescriptionRequirement();updateOwnerContext();};$('task-description').oninput=updateDescriptionRequirement;
  $('task-progress').oninput=()=>{if(Number($('task-progress').value)<100)$('task-real-end').value='';$('task-status').value=Number($('task-progress').value)===100?'cerrada':Number($('task-progress').value)>0?'en_curso':'pendiente';};
  $('task-status').onchange=()=>{if(!$('task-progress').disabled){if($('task-status').value==='cerrada')$('task-progress').value=100;else{if(Number($('task-progress').value)===100)$('task-progress').value=0;$('task-real-end').value='';}}};
  async function mutate(button, action, errorId){if(state.busy)return;state.busy=true;button.disabled=true;$(errorId).textContent='';try{await action();}catch(e){$(errorId).textContent=e.message;}finally{state.busy=false;button.disabled=false;}}
  $('task-form').onsubmit=ev=>{ev.preventDefault();mutate(ev.submitter,async()=>{
    const id=Number($('task-id').value)||null;
    const data={revision:state.editRevision,version:state.editVersion,parent_id:Number($('task-parent').value)||null,nombre:$('task-name').value,responsable:$('task-owner').value,inicio:$('task-start').value,fin:$('task-end').value,inicio_real:$('task-real-start').value||null,fin_real:$('task-real-end').value||null,avance:Number($('task-progress').value),estado:$('task-status').value,descripcion:$('task-description').value,planner_url:$('task-planner-url').value.trim()};
    Object.assign(data,projectTeam.payload(Boolean(data.parent_id)));
    const task=state.tasks.find(t=>t.id===id);
    if(task?.children.length&&data.estado==='cerrada'&&task.avance<100&&!confirm('Cerrar esta tarea llevará todas sus subtareas al 100 %. ¿Continuar?'))return;
    await api(id?`/${id}`:'',{method:id?'PUT':'POST',body:JSON.stringify(data)});$('editor').close();await load();
  },'editor-error');};
  function historyText(row){
    const before=JSON.parse(row.antes||'{}'),after=JSON.parse(row.despues||'{}');
    if(row.accion==='eliminar')return `Subtarea eliminada: ${before.nombre||row.nombre}. Sus registros se conservan en el historial.`;
    const labels={nombre:'Nombre',responsable:'Responsable',inicio:'Inicio planificado',fin:'Fin planificado',inicio_real:'Inicio real',fin_real:'Fin real',avance:'Avance real',estado:'Estado',parent_id:'Tarea madre',descripcion:'Descripción',planner_url:'Vínculo a Planner',responsable_usuario:'Cuenta del responsable principal',corresponsables:'Corresponsables',fecha:'Fecha',cantidad:'Horas',comentario:'Comentario',texto:'Comentario'};
    const display=(k,v)=>k==='corresponsables'?(v||[]).map(u=>`${u.nombre} (${u.username})`).join(', ')||'—':v??'—';
    return Object.keys(after).filter(k=>labels[k]&&JSON.stringify(before[k])!==JSON.stringify(after[k])).map(k=>`${labels[k]}: ${display(k,before[k])} → ${display(k,after[k])}`).join('\n')||'Sin cambios de campos.';
  }
  async function openDetail(id){
    const d=await api(`/${id}/detalle`);if(state.detailId!==id){$('comment-form').reset();$('comment-text').setCustomValidity('');}state.detailId=id;state.detailRevision=state.revision;
    $('detail-title').textContent=state.tasks.find(t=>t.id===id)?.nombre||'Detalle';$('comment-error').textContent='';$('hours-date').value=state.today;$('hours-error').textContent='';
    $('hours-list').innerHTML=d.horas.map(h=>`<div class="trace-entry"><small>${dateLabel(h.fecha)} · ${esc(h.usuario)} · ${esc(h.nombre)}</small><strong>${number(h.cantidad)} h</strong> ${esc(h.comentario)}</div>`).join('')||'<p class="plan-note">Sin horas registradas.</p>';
    $('comments-list').innerHTML=(d.comentarios||[]).map(c=>`<div class="trace-entry comment-entry"><small>${esc(dateTime(c.created_at))} · ${esc(c.usuario)}</small><div>${esc(c.texto)}</div></div>`).join('')||'<p class="plan-note">Sin comentarios registrados.</p>';
    const actions={eliminar:'Eliminación de subtarea',recalcular_tras_eliminar:'Recálculo tras eliminar última subtarea',agregar_comentario:'Comentario agregado',crear:'Creación',editar:'Edición',cerrar_desde_madre:'Cierre desde tarea madre',cargar_horas:'Carga de horas'};
    $('history-list').innerHTML=d.historial.map(h=>`<div class="trace-entry"><small>${esc(h.created_at)} UTC · ${esc(h.usuario)} · ${esc(h.nombre)}</small><strong>${actions[h.accion]||esc(h.accion)}</strong><pre>${esc(historyText(h))}</pre></div>`).join('')||'<p class="plan-note">Sin cambios registrados.</p>';
    if(!$('detail').open)$('detail').showModal();
  }
  $('comment-text').oninput=()=>{$('comment-text').setCustomValidity($('comment-text').value.trim()?'':'Escribí un comentario.');};
  $('comment-form').onsubmit=ev=>{ev.preventDefault();mutate(ev.submitter,async()=>{const id=state.detailId;await api(`/${id}/comentarios`,{method:'POST',body:JSON.stringify({texto:$('comment-text').value})});$('comment-form').reset();$('comment-text').setCustomValidity('');await load();await openDetail(id);},'comment-error');};
  $('hours-form').onsubmit=ev=>{ev.preventDefault();mutate(ev.submitter,async()=>{await api(`/${state.detailId}/horas`,{method:'POST',body:JSON.stringify({revision:state.detailRevision,fecha:$('hours-date').value,cantidad:Number($('hours-amount').value),comentario:$('hours-comment').value})});$('hours-form').reset();await load();await openDetail(state.detailId);},'hours-error');};
  function clearLineEdit(){
    if(state.inline){state.inline.cell.innerHTML=state.inline.html;state.inline=null;}
    if(state.draft){state.draft.row.remove();state.draft=null;}
  }
  function beginInline(cell){
    if(!cell||state.busy)return;
    if(state.inline?.cell===cell)return;
    if(state.inline||state.draft){message('Guardá o cancelá la edición de la línea actual.',true);return;}
    const task=state.tasks.find(t=>t.id===Number(cell.closest('[data-task-id]')?.dataset.taskId));if(!task)return;
    const field=cell.dataset.field,html=cell.innerHTML,value=task[field]??'';
    if(field==='responsable'&&!task.parent_id){openEditor(task);return;}
    state.inline={cell,html,task:structuredClone(task),field};
    const type=field==='avance'?'number':['inicio','fin','inicio_real','fin_real'].includes(field)?'date':'text';
    const input=field==='descripcion'?`<textarea class="inline-value" maxlength="5000" rows="4" ${needsDescription(task)?'required':''}>${esc(value)}</textarea>`:field==='estado'?`<select class="inline-value">${Object.entries(names).map(([v,n])=>`<option value="${v}" ${v===value?'selected':''}>${n}</option>`).join('')}</select>`:`<input class="inline-value" type="${type}" value="${esc(value)}" ${field==='avance'?'min="0" max="100" step="0.1"':type==='text'?`maxlength="${field==='nombre'?240:120}" autocomplete="off"`:field.endsWith('_real')?`max="${state.today}"`:''}>`;
    cell.innerHTML=`<div class="inline-editor">${input}<button type="button" data-inline="save" aria-label="Guardar cambio">✓</button><button type="button" data-inline="cancel" aria-label="Cancelar cambio">×</button></div>`;
    const control=cell.querySelector('.inline-value');control.focus();if(type==='text')control.select();
    control.onkeydown=ev=>{if(ev.key==='Enter'&&(field!=='descripcion'||ev.ctrlKey||ev.metaKey)){ev.preventDefault();saveInline();}else if(ev.key==='Escape'){ev.preventDefault();clearLineEdit();}};
  }
  async function saveInline(){
    if(!state.inline||state.busy)return;
    const {cell,task,field}=state.inline,control=cell.querySelector('.inline-value');
    if(field==='descripcion')control.setCustomValidity(needsDescription(task)&&!control.value.trim()?'La descripción de la tarea madre es obligatoria.':'');
    if(!control.reportValidity())return;
    const value=field==='avance'?Number(control.value):field.endsWith('_real')?(control.value||null):control.value;
    const data=taskPayload(task);data[field]=value;
    if(field==='avance'){data.estado=value===100?'cerrada':value>0?'en_curso':'pendiente';if(value<100)data.fin_real=null;}
    if(field==='estado'){if(value==='cerrada')data.avance=100;else{if(data.avance===100)data.avance=0;data.fin_real=null;}}
    if(field==='fin_real'&&value){data.avance=100;data.estado='cerrada';}
    if(task.children.length&&data.estado==='cerrada'&&task.avance<100&&!confirm('Cerrar esta tarea llevará todas sus subtareas al 100 %. ¿Continuar?'))return;
    state.busy=true;cell.querySelectorAll('input,select,button').forEach(el=>el.disabled=true);
    try{await api(`/${task.id}`,{method:'PUT',body:JSON.stringify(data)});state.inline=null;await load();}
    catch(e){message(e.message,true);cell.querySelectorAll('input,select,button').forEach(el=>el.disabled=false);}
    finally{state.busy=false;}
  }
  function quickAdd(parent){
    if(state.busy)return;
    if(state.inline||state.draft){message('Guardá o cancelá la edición de la línea actual.',true);return;}
    if(!parent.descripcion?.trim()){message('Completá la descripción de la tarea madre antes de agregar subtareas.',true);beginInline($('tasks').querySelector(`[data-task-id="${parent.id}"] [data-field="descripcion"]`));return;}
    state.collapsed.delete(parent.id);render();
    const parentRow=$('tasks').querySelector(`[data-task-id="${parent.id}"]`);if(!parentRow)return;
    const previous=state.tasks.filter(t=>t.parent_id===parent.id).reduce((last,t)=>!last||t.id>last.id?t:last,null);
    const start=previous?.fin||parent.inicio;
    const row=document.createElement('tr');row.className='draft-row';
    const inp=(field,type,value,extra='')=>`<input data-draft-field="${field}" type="${type}" value="${esc(value)}" ${extra}>`;
    row.innerHTML=`<td>${inp('nombre','text','','required maxlength="240" autocomplete="off" placeholder="Nombre de la nueva subtarea"')}</td><td>${esc(owners.text(parent))}</td><td>${inp('responsable','text',parent.responsable||state.userName,'required maxlength="120"')}</td><td>${inp('inicio','date',start,'required')}</td><td>${inp('fin','date',parent.fin>=start?parent.fin:start,'required')}</td><td>${inp('inicio_real','date','',`max="${state.today}"`)}</td><td>${inp('fin_real','date','',`max="${state.today}"`)}</td><td>Automático</td><td>${inp('avance','number','0','min="0" max="100" step="0.1" required')}</td><td>Automático</td><td><select data-draft-field="estado">${Object.entries(names).map(([v,n])=>`<option value="${v}">${n}</option>`).join('')}</select></td><td>0 h</td><td><div class="task-actions"><button type="button" class="primary-btn" data-draft="save">Guardar</button><button type="button" class="ghost-btn" data-draft="cancel">Cancelar</button></div></td><td>${inp('descripcion','text','','maxlength="5000" placeholder="Descripción opcional"')}</td><td>—</td>`;
    // La línea aparece justo debajo de su madre; al guardar ocupa su orden definitivo.
    parentRow.after(row);state.draft={row,parent:structuredClone(parent)};
    row.querySelector('input').focus();row.scrollIntoView({block:'nearest'});
    row.onchange=ev=>{
      const field=ev.target.dataset.draftField,get=name=>row.querySelector(`[data-draft-field="${name}"]`);
      if(field==='avance'){const n=Number(get('avance').value);get('estado').value=n===100?'cerrada':n>0?'en_curso':'pendiente';if(n<100)get('fin_real').value='';}
      if(field==='estado'){if(get('estado').value==='cerrada')get('avance').value=100;else{if(Number(get('avance').value)===100)get('avance').value=0;get('fin_real').value='';}}
      if(field==='fin_real'&&get('fin_real').value){get('avance').value=100;get('estado').value='cerrada';}
    };
    row.onkeydown=ev=>{if(ev.key==='Enter'){ev.preventDefault();saveDraft();}else if(ev.key==='Escape'){ev.preventDefault();clearLineEdit();}};
  }
  async function saveDraft(){
    if(!state.draft||state.busy)return;
    const {row,parent}=state.draft,inputs=[...row.querySelectorAll('[data-draft-field]')];
    if(inputs.some(input=>!input.reportValidity()))return;
    const data={revision:state.revision,parent_id:parent.id,avance:0,estado:'pendiente'};
    inputs.forEach(input=>{const field=input.dataset.draftField;data[field]=field==='avance'?Number(input.value):field.endsWith('_real')?(input.value||null):input.value;});
    state.busy=true;row.querySelectorAll('input,select,button').forEach(el=>el.disabled=true);
    try{await api('',{method:'POST',body:JSON.stringify(data)});state.draft=null;await load();}
    catch(e){message(e.message,true);row.querySelectorAll('input,select,button').forEach(el=>el.disabled=false);}
    finally{state.busy=false;}
  }
  $('tasks').ondblclick=ev=>{if(!ev.target.closest('button,input,select,textarea'))beginInline(ev.target.closest('td[data-field]'));};
  $('tasks').onkeydown=ev=>{if(ev.key==='Enter'&&ev.target.matches('td[data-field]')){ev.preventDefault();beginInline(ev.target);}};
  async function deleteSubtask(task){
    if(!task?.parent_id)return;
    const branch=[task.id];
    for(const id of branch)for(const child of state.tasks)if(child.parent_id===id)branch.push(child.id);
    const extra=branch.length>1?` También se eliminarán sus ${branch.length-1} subtareas, aunque estén ocultas por filtros o contraídas.`:'';
    if(!window.confirm(`¿Eliminar la subtarea "${task.nombre}"?${extra} Se recalculará el proyecto. Sus comentarios, horas e historial se conservarán como registro de la eliminación.`))return;
    state.busy=true;
    try{
      const result=await api(`/${task.id}`,{method:'DELETE',body:JSON.stringify({version:task.version,incluir_subtareas:branch.length>1})});
      await load();message(`Se eliminaron ${result.eliminadas} ${result.eliminadas===1?'subtarea':'subtareas'}.`);
    }catch(e){message(e.message,true);}finally{state.busy=false;}
  }
  function taskClick(ev){const inline=ev.target.closest('[data-inline]');if(inline){inline.dataset.inline==='save'?saveInline():clearLineEdit();return;}const draft=ev.target.closest('[data-draft]');if(draft){draft.dataset.draft==='save'?saveDraft():clearLineEdit();return;}const b=ev.target.closest('[data-action]');if(!b)return;if(state.busy)return;if(state.inline||state.draft){message('Guardá o cancelá la edición de la línea actual.',true);return;}const id=Number(b.dataset.id),task=state.tasks.find(t=>t.id===id);if(b.dataset.action==='toggle'){state.collapsed.has(id)?state.collapsed.delete(id):state.collapsed.add(id);render();}else if(b.dataset.action==='edit')openEditor(task);else if(b.dataset.action==='add')quickAdd(task);else if(b.dataset.action==='delete')deleteSubtask(task);else openDetail(id).catch(e=>message(e.message,true));}
  $('tasks').onclick=taskClick;$('gantt').onclick=taskClick;
  ProjectReports.init({edit:openEditor,detail:openDetail,refresh:()=>load().catch(e=>message(e.message,true))});
  $('gantt-scale').onchange=()=>renderGantt(state.displayRows||[],state.filtering);
  const views=['table','gantt','reports'];
  function setView(view){
    state.view=view;$('project-controls-panel').hidden=view==='reports';$('global-summary').hidden=view==='reports';
    for(const name of views){const selected=view===name;$(`${name}-view`).hidden=!selected;$(`tab-${name}`).setAttribute('aria-selected',String(selected));$(`tab-${name}`).tabIndex=selected?0:-1;}
  }
  for(const view of views){$(`tab-${view}`).onclick=()=>setView(view);$(`tab-${view}`).onkeydown=ev=>{if(['ArrowLeft','ArrowRight','Home','End'].includes(ev.key)){ev.preventDefault();const target=ev.key==='Home'?views[0]:ev.key==='End'?views[views.length-1]:views[(views.indexOf(view)+(ev.key==='ArrowRight'?1:views.length-1))%views.length];setView(target);$(`tab-${target}`).focus();}};}
  document.querySelectorAll('[data-close]').forEach(b=>b.onclick=()=>$(b.dataset.close).close());
  $('new-project').onclick=()=>openEditor();$('refresh').onclick=()=>load().catch(e=>message(e.message,true));$('search').oninput=render;$('project-filter').onchange=render;$('owner-filter').onchange=render;$('project-owner-filter').onchange=render;$('active-projects-only').onchange=render;
  $('expand').onclick=()=>{state.collapsed.clear();render();};$('collapse').onclick=()=>{state.collapsed=new Set(state.tasks.filter(t=>t.children.length).map(t=>t.id));render();};
  setInterval(()=>{
    const today=new Date(Date.now()-3*60*60*1000).toISOString().slice(0,10);
    if(state.today&&today!==state.today&&!state.busy&&!state.inline&&!state.draft&&!$('editor').open&&!$('detail').open)load().catch(e=>message(e.message,true));
  },60000);
  $('logout').onclick=async()=>{await fetch('/api/auth/logout',{method:'POST',credentials:'same-origin'});location.href='/login';};
  load().catch(e=>message(e.message,true));
})();
