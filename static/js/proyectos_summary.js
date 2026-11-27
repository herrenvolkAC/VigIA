window.ProjectSummary=(()=>{
  const $=id=>document.getElementById(id);
  let ids=[],today='',key='',sequence=0,timer,plainText='';
  function selectSummary(){const selection=window.getSelection(),range=document.createRange();range.selectNodeContents($('team-text'));selection.removeAllRanges();selection.addRange(range);$('team-text').focus();}
  function dates(){
    if(!today)return;
    const period=$('team-period').value,custom=period==='custom';
    $('team-from').disabled=$('team-to').disabled=!custom;
    if(custom)return;
    const d=new Date(today+'T12:00:00Z');
    d.setUTCDate(d.getUTCDate()-(period==='week'?(d.getUTCDay()+6)%7:Number(period)-1));
    $('team-from').value=d.toISOString().slice(0,10);$('team-to').value=today;
  }
  function refresh(){
    if(!today)return;
    const payload={tareas:ids,desde:$('team-from').value,hasta:$('team-to').value,agrupar:$('team-group').value};
    const next=JSON.stringify(payload);if(next===key)return;key=next;
    const version=++sequence;clearTimeout(timer);$('team-copy').disabled=true;$('team-text').replaceChildren();plainText='';
    if(!payload.desde||!payload.hasta||payload.desde>payload.hasta){$('team-status').textContent='Revisá las fechas del período de novedades.';return;}
    $('team-status').textContent='Preparando resumen…';
    timer=setTimeout(async()=>{
      try{
        const response=await fetch('/api/proyectos/resumen',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
        const data=await response.json();
        if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:'No se pudo generar el resumen. Revisá el período (máximo un año).');
        if(version!==sequence)return;
        plainText=data.texto;
        if(data.html)$('team-text').innerHTML=data.html;else $('team-text').textContent=data.texto;
        $('team-copy').disabled=false;
        $('team-status').textContent=`${data.registros} registros considerados · Resumen breve. El detalle completo sigue en la grilla y el historial.`;
      }catch(e){if(version===sequence)$('team-status').textContent=e.message;}
    },180);
  }
  function init(){
    $('team-period').onchange=()=>{dates();refresh();};
    for(const id of ['team-from','team-to','team-group'])$(id).onchange=refresh;
    $('team-copy').onclick=async()=>{
      const text=$('team-text');let copied=false,rich=false;
      try{
        if(window.isSecureContext&&navigator.clipboard?.write&&window.ClipboardItem){
          await navigator.clipboard.write([new ClipboardItem({'text/html':new Blob([text.innerHTML],{type:'text/html'}),'text/plain':new Blob([plainText],{type:'text/plain'})})]);copied=true;rich=true;
        }
      }catch{/* La selección permite copiar con formato también en HTTP. */}
      if(!copied){try{selectSummary();copied=document.execCommand('copy');rich=copied;}catch{}}
      if(!copied&&window.isSecureContext&&navigator.clipboard?.writeText){try{await navigator.clipboard.writeText(plainText);copied=true;}catch{}}
      if(copied)$('team-status').textContent=rich?'Resumen copiado con formato. El aspecto al pegar depende de la aplicación de destino.':'Resumen copiado como texto.';
      else{selectSummary();$('team-status').textContent='Seleccioné el resumen: presioná Ctrl+C para copiarlo.';}
    };
  }
  return {init,invalidate(){key='';},update(next,date){ids=next;if(today!==date){today=date;dates();}refresh();}};
})();
