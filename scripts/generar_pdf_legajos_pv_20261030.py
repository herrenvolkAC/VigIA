import json,collections
from pathlib import Path
from decimal import Decimal
from xml.sax.saxutils import escape
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4,landscape
from reportlab.lib import colors
from reportlab.platypus import Table,TableStyle,Paragraph
from reportlab.lib.styles import ParagraphStyle
P=Path('outputs/informe_legajos_pv_20261030');O=Path('output/pdf');O.mkdir(parents=True,exist_ok=True)
h=json.loads((P/'dias.json').read_text(encoding='utf8'));d=json.loads((P/'detalle.json').read_text(encoding='utf8'))
by=collections.defaultdict(list)
for x in d:by[x['ID_PV_DIA_LABORAL']].append(x)
for x in h:x['det']=by[x['ID']];x['leg']=str(x['LEGAJO']).strip();x['fecha']=str(x['FECHA'])
legs=['86039','89963','103999','109203','121583'];months=sorted({x['fecha'][:6] for x in h});names=['Enero','Febrero','Marzo','Abril','Mayo','Junio','Julio','Agosto','Septiembre','Octubre','Noviembre','Diciembre']
def cat(x):return 'C' if x['OPERACION']=='CLARK' else 'O' if str(x['OPERACION']).startswith('OTRAS TAREAS') else 'R'
def val(x):return Decimal(str(x or 0))
def total(z,c=None):return sum((val(r['A_PAGAR_TOTAL']) for x in z for r in x['det'] if c is None or cat(r)==c),Decimal(0))
def money(v):return '-' if v is None else f'{(0 if abs(Decimal(str(v))) < Decimal(".005") else v):,.2f}'.replace(',','X').replace('.',',').replace('X','.')
def cab(z):return sum((val(x['PREMIO']) for x in z),Decimal(0))
def lvl(x,c):
 r=[r for r in x['det'] if cat(r)==c]
 if not r:return '-'
 return ' / '.join(dict.fromkeys(('s/d' if q['OBJETIVO_NIVEL_ALCANZADO'] is None else str(q['OBJETIVO_NIVEL_ALCANZADO']))+(' (S)' if q['ACCEDE_AL_PREMIO']=='SI' else ' (N)' if q['ACCEDE_AL_PREMIO']=='NO' else ' (?)') for q in r))
W,H=landscape(A4);M=30;navy=colors.HexColor('#16324d');gray=colors.HexColor('#eef2f5');page=0
out=O/'informe_premios_legajos_abril_octubre_2026_imprimible.pdf';c=canvas.Canvas(str(out),pagesize=(W,H));c.setTitle('Niveles de premio por legajo - abril a octubre de 2026');c.setAuthor('Informe PV Oracle')
style=ParagraphStyle('body',fontName='Helvetica',fontSize=9,leading=12,textColor=navy)
small=ParagraphStyle('small',parent=style,fontSize=8,leading=10)
def para(text,y,width=None,sty=style):
 p=Paragraph(text,sty);w,hh=p.wrap(width or W-2*M,H);p.drawOn(c,M,y-hh);return y-hh-10
def start(title,sub):
 global page
 page+=1;c.setFillColor(navy);c.rect(0,H-83,W,83,fill=1,stroke=0);c.setFillColor(colors.white);c.setFont('Helvetica',9);c.drawString(M,H-23,'PREMIOS HISTORICOS | ORACLE PV_* | SISTEMA ACTUAL');c.setFont('Helvetica-Bold',19);c.drawString(M,H-49,title);c.setFont('Helvetica',9);c.drawString(M,H-68,sub)
def end():
 c.setStrokeColor(colors.HexColor('#cbd3db'));c.line(M,29,W-M,29);c.setFillColor(navy);c.setFont('Helvetica',8);c.drawString(M,17,'Consulta: 30/10/2026 | Sin cache | Ultima fecha disponible: 29/10/2026');c.drawRightString(W-M,17,f'Pagina {page}');c.showPage()
def table(data,widths,y,fs=8.5,rowh=None):
 t=Table(data,colWidths=widths,rowHeights=rowh,repeatRows=1)
 t.setStyle(TableStyle([('FONTNAME',(0,0),(-1,-1),'Helvetica'),('FONTNAME',(0,0),(-1,0),'Helvetica-Bold'),('FONTSIZE',(0,0),(-1,-1),fs),('BACKGROUND',(0,0),(-1,0),navy),('TEXTCOLOR',(0,0),(-1,0),colors.white),('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,gray]),('GRID',(0,0),(-1,-1),.25,colors.HexColor('#d7dfe7')),('VALIGN',(0,0),(-1,-1),'MIDDLE'),('LEFTPADDING',(0,0),(-1,-1),5),('RIGHTPADDING',(0,0),(-1,-1),5),('TOPPADDING',(0,0),(-1,-1),4),('BOTTOMPADDING',(0,0),(-1,-1),4)]))
 tw,th=t.wrap(W,H);assert y-th>38,(page,y,th);t.drawOn(c,M,y-th);return y-th-12
start('Niveles de premio y liquidacion historica','Legajos 86039, 89963, 103999, 109203 y 121583 | 01/04/2026 al 30/10/2026')
y=H-100
y=para('Informe para impresion. Expone por dia el nivel registrado en <b>Clark</b> y en <b>Otras tareas</b>, junto con los importes del detalle y el premio total de cabecera. Octubre es parcial: no hay jornadas del 30/10 en la extraccion.',y)
y=para(f'<b>Cobertura:</b> {len(h):,} jornadas y {len(d):,} registros DET1. <b>Premio de cabecera:</b> $ {money(cab(h))}. <b>Suma del detalle:</b> $ {money(total(h))}.',y)
rows=[['Legajo','Jornadas','Dias Clark','Dias Otras','Cabecera $','Clark $','Otras tareas $','Resto $']]
for l in legs:
 z=[x for x in h if x['leg']==l];rows.append([l,str(len(z)),str(sum(any(cat(r)=='C' for r in x['det']) for x in z)),str(sum(any(cat(r)=='O' for r in x['det']) for x in z)),money(cab(z)),money(total(z,'C')),money(total(z,'O')),money(total(z,'R'))])
y=table(rows,[55,58,65,65,110,110,110,108.89],y,9)
y=para('<b>Control:</b> 120 jornadas presentan una diferencia cabecera - detalle mayor a $0,01. Se muestran en el detalle diario; no se distribuyen ni se ajustan. Los importes son registros del sistema de productividad y no acreditan pago en recibo de sueldo.',y)
y=para('<b>Como leer los niveles:</b> (S) = ACCEDE_AL_PREMIO: SI; (N) = NO. El codigo 0 es un nivel registrado; el guion indica que no existe detalle de esa categoria. Los codigos 301, 302 y 303 se mantienen literalmente. Un dia puede tener mas de un nivel y actividad tanto en Clark como en Otras tareas.',y)
y=para('<b>Organizacion:</b> una pagina por legajo y mes, ordenada por fecha. Las paginas 2 a 8 corresponden al legajo 86039; 9 a 15 al 89963; 16 a 22 al 103999; 23 a 29 al 109203; y 30 a 36 al 121583. La pagina 37 documenta fuentes y controles.',y)
end()
widths=[31,99,104,78,78,78,85,81,47.89]
for l in legs:
 for m in months:
  z=sorted([x for x in h if x['leg']==l and x['fecha'].startswith(m)],key=lambda x:x['fecha']);mn=names[int(m[4:])-1]
  start(f'Legajo {l} | {mn} 2026','Niveles diarios de premio e importes liquidados | Importes en pesos argentinos')
  y=H-96;y=para(f'<b>Mes:</b> {len(z)} jornadas. Cabecera: $ {money(cab(z))}. Clark: $ {money(total(z,"C"))}. Otras tareas: $ {money(total(z,"O"))}.',y,sty=small)
  data=[['Dia','Nivel Clark','Nivel Otras tareas','Clark $','Otras $','Resto $','Cabecera $','Diferencia $','Control']]
  for x in z:
   delta=None if x['PREMIO'] is None else val(x['PREMIO'])-total([x]);bad=abs(delta or 0)>Decimal('.01');state=x['ESTADO']!='NORMALIZADO'
   data.append([x['fecha'][6:],Paragraph(escape(lvl(x,'C')),small),Paragraph(escape(lvl(x,'O')),small),money(total([x],'C')),money(total([x],'O')),money(total([x],'R')),money(x['PREMIO']),money(delta),('D' if bad else '')+(' E' if state else '')])
  data.append(['TOTAL','','',money(total(z,'C')),money(total(z,'O')),money(total(z,'R')),money(cab(z)),money(cab(z)-total(z)),''])
  # Fixed compact height leaves room for all 31 dates and footnotes.
  t=Table(data,colWidths=widths,rowHeights=[22]+[11]*(len(data)-2)+[20]);t.setStyle(TableStyle([('FONTNAME',(0,0),(-1,-1),'Helvetica'),('FONTSIZE',(0,0),(-1,-1),8),('FONTNAME',(0,0),(-1,0),'Helvetica-Bold'),('BACKGROUND',(0,0),(-1,0),navy),('TEXTCOLOR',(0,0),(-1,0),colors.white),('BACKGROUND',(0,-1),(-1,-1),gray),('FONTNAME',(0,-1),(-1,-1),'Helvetica-Bold'),('ROWBACKGROUNDS',(0,1),(-1,-2),[colors.white,gray]),('LINEBELOW',(0,0),(-1,-1),.2,colors.HexColor('#d7dfe7')),('ALIGN',(3,1),(7,-1),'RIGHT'),('VALIGN',(0,0),(-1,-1),'MIDDLE'),('LEFTPADDING',(0,0),(-1,-1),4),('RIGHTPADDING',(0,0),(-1,-1),4),('TOPPADDING',(0,0),(-1,-1),0),('BOTTOMPADDING',(0,0),(-1,-1),0)]));tw,th=t.wrap(W,H);assert y-th>65;t.drawOn(c,M,y-th);y-=th+7
  para('(S): acceso SI; (N): acceso NO. D: diferencia mayor a $0,01. E: estado Oracle distinto de NORMALIZADO.<br/>Resto: picking, recepcion, tiempos no productivos y otras operaciones fuera de las dos categorias. Diferencia = cabecera - suma DET1.',y,sty=small)
  end()
start('Fuentes, definiciones y controles','Alcance del informe | Liquidacion registrada, sin simulacion ni recalculo')
y=H-102
for text in [
'<b>Origen:</b> consultas SELECT directas a Oracle ejecutadas el 30/10/2026. Periodo solicitado: 01/04/2026 a 30/10/2026 inclusive. Cobertura devuelta: 01/04/2026 a 29/10/2026. No se consultaron caches locales. Se reutilizo la extraccion directa realizada para este informe.',
'<b>Tablas:</b> PV_DIA_LABORAL (fecha, legajo, estado y PREMIO); PV_LIQUIDAC_DIA_DET1 (grupo, nivel, acceso e importe); PV_GRUPO_DE_FUNCIONES_CAB (descripcion de operacion). PV_LIQUIDAC_DIA_DET2 se extrajo como respaldo separado y no se unio al detalle para evitar multiplicar pagos.',
'<b>Nivel historico:</b> OBJETIVO_NIVEL_ALCANZADO de DET1. Se muestran todos los codigos distintos de cada categoria y dia, junto con ACCEDE_AL_PREMIO. Los codigos son categorias: no se calcula un maximo numerico ni se transforma 301 en nivel 3 o 1. PV_ESCALA_DE_PREMIOS confirma la existencia de los codigos 301, 302 y 303 en Clark; sus escalas no se usaron para recalcular el pasado.',
'<b>Clasificacion:</b> Clark = descripcion CLARK. Otras tareas = descripciones que comienzan con OTRAS TAREAS (autoelevador, general, clas guia y operario). Resto = las demas descripciones. Se preservan las variantes originales en la extraccion. Si hay varios grupos productivos dentro de una categoria, se conservan sus niveles distintos sin atribuir un unico nivel al dia.',
'<b>Importes:</b> Clark, Otras y Resto suman A_PAGAR_TOTAL de DET1 por jornada. Cabecera muestra PREMIO de PV_DIA_LABORAL. La diferencia conserva el saldo entre ambos; no se infieren multiplicadores ni se asigna a ninguna operacion. Importes sumados con precision decimal original y redondeados a dos decimales al presentar.',
'<b>Controles:</b> 1.060 IDs de jornada unicos; 2.745 IDs DET1 unicos; todos los registros DET1 referencian una jornada extraida. Cada legajo tiene 212 jornadas. Hay 120 jornadas con diferencias mayores a $0,01 y 124 con estado distinto de NORMALIZADO. El estado no determina por si solo si existe una liquidacion definitiva.',
'<b>Limites:</b> la ausencia de detalle de una categoria no significa nivel 0 ni ausencia laboral. Las jornadas sin liquidacion y los registros con importe cero se conservan. El informe describe lo registrado en productividad; no certifica pagos bancarios o de recibo de sueldo.',
'<b>Respaldo:</b> el HTML interactivo conserva el detalle por operacion, IDs, tiempos, produccion y acceso. La carpeta de extraccion contiene los JSON originales, CSV DET1, consultas SQL y validacion. Este PDF presenta el resumen diario solicitado en un formato fijo para impresion.'
]:y=para(text,y)
end();c.save();print(out.resolve());print('paginas',page)
