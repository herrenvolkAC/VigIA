/* Identidades de cuenta y compatibilidad con responsables históricos sin cuenta. */
window.ProjectOwners={
  isActive(t){return !['cerrada','cerrado','cancelada','cancelado'].includes(String(t?.estado||'').trim().toLowerCase());},
  list(t){if(!t)return [];return (t.responsables_proyecto||[{username:t.responsable_usuario,nombre:t.responsable,principal:true},...(t.corresponsables||[])]).map(u=>({...u,key:u.username?'user:'+u.username:'legacy:'+u.nombre}));},
  text(t){return this.list(t).map(u=>u.nombre).join(' · ');},
  options(roots){const all=new Map();for(const t of roots)for(const u of this.list(t))all.set(u.key,{...u,label:u.username?`${u.nombre} (${u.username})`:u.nombre});return [...all.values()].sort((a,b)=>a.label.localeCompare(b.label,'es'));}
};
window.createProjectTeamEditor=(api,state)=>{
  const $=id=>document.getElementById(id),esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  let users=[],selected=new Set(),loading=null,error='';
  function render(){
    const primary=$('project-primary-user').value,search=$('project-co-search').value.toLocaleLowerCase('es');
    $('project-co-count').textContent=selected.size;
    $('project-co-options').innerHTML=users.filter(u=>u.username!==primary&&(!search||`${u.nombre} ${u.username}`.toLocaleLowerCase('es').includes(search))).map(u=>`<label><input type="checkbox" aria-label="${esc(u.nombre)} (${esc(u.username)})" value="${esc(u.username)}" ${selected.has(u.username)?'checked':''} ${!u.active&&!selected.has(u.username)?'disabled':''}><span>${esc(u.nombre)} <small>${esc(u.username)}${u.active?'':' · inactivo'}</small></span></label>`).join('')||'<p class="plan-note">Sin usuarios disponibles.</p>';
    $('project-team-note').textContent=error||'Los corresponsables participan del seguimiento. Cada subtarea mantiene su responsable puntual.';
  }
  async function load(){
    if(loading)return loading;
    loading=api('/usuarios').then(d=>{users=d.usuarios;error='';}).catch(()=>{error='No se pudo cargar el listado de usuarios. Se conservan las asignaciones actuales; usá Actualizar datos para reintentar.';loading=null;});return loading;
  }
  function open(task){
    selected=new Set((task?.corresponsables||[]).map(u=>u.username));
    const known=new Set(users.map(u=>u.username));
    for(const u of task?.corresponsables||[])if(!known.has(u.username)){users.push({...u,active:0});known.add(u.username);}
    if(task?.responsable_usuario&&!known.has(task.responsable_usuario))users.push({username:task.responsable_usuario,nombre:task.responsable,active:0});
    const primary=task?.responsable_usuario||(!task?state.username:'');
    $('project-primary-user').innerHTML='<option value="">Conservar nombre sin cuenta vinculada</option>'+users.map(u=>`<option value="${esc(u.username)}" ${!u.active&&u.username!==primary?'disabled':''}>${esc(u.nombre)} (${esc(u.username)})${u.active?'':' · inactivo'}</option>`).join('');
    $('project-primary-user').value=primary||'';
    if($('project-primary-user').value&&!$('task-parent').value)$('task-owner').value=users.find(u=>u.username===primary)?.nombre||$('task-owner').value;
    $('project-co-search').value='';$('project-co-picker').open=false;render();
  }
  function context(child){$('project-team-editor').hidden=child;$('task-owner').readOnly=!child&&Boolean($('project-primary-user').value);}
  $('project-primary-user').onchange=()=>{const id=$('project-primary-user').value;if(id){$('task-owner').value=users.find(u=>u.username===id).nombre;selected.delete(id);}context(Boolean($('task-parent').value));render();};
  $('project-co-options').onchange=e=>{if(e.target.type!=='checkbox')return;e.target.checked?selected.add(e.target.value):selected.delete(e.target.value);render();};
  $('project-co-search').oninput=render;
  return {load,open,context,payload(child){return child?{responsable_usuario:null,corresponsables:[]}:{responsable_usuario:$('project-primary-user').value||null,corresponsables:[...selected]};}};
};
