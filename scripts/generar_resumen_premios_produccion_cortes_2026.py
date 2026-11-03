import json,collections
from pathlib import Path
from decimal import Decimal
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.platypus import Table,TableStyle
cuts=[('Marzo / Abril','20260320','20260419'),('Abril / Mayo','20260420','20260524'),('Mayo / Junio','20260525','20260621'),('Junio / Julio','20260622','20260719'),('Julio / Agosto','20260720','20260823'),('Agosto / Septiembre','20260824','20260920'),('Septiembre / Octubre','20260921','20261025')]
h=[];d=[];production=[]
for folder in ['informe_legajos_pv_20261030','informe_legajos_pv_marzo_complemento']:
 p=Path('outputs')/folder;h+=json.loads((p/'dias.json').read_text(encoding='utf8'));d+=json.loads((p/'detalle.json').read_text(encoding='utf8'))
for folder in ['informe_legajos_pv_20261030','informe_legajos_pv_marzo_complemento']:
 production+=json.loads((Path('outputs')/folder/'produccion.json').read_text(encoding='utf8'))
assert len({x['ID'] for x in production})==len(production)
assert len({x['ID'] for x in h})==len(h);assert len({x['ID'] for x in d})==len(d)
legs=['86039','89963','103999','109203','121583']
D=lambda x:Decimal(str(x or 0))
def money(v):return f'{v:,.2f}'.replace(',','X').replace('.',',').replace('X','.')
def cat(x):return 'Clark' if x['OPERACION']=='CLARK' else 'Otras tareas' if str(x['OPERACION']).startswith('OTRAS TAREAS') else 'Resto'
def date(s):return s[6:]+'/'+s[4:6]+'/'+s[:4]
out=Path('output/pdf/resumen_mensual_premios_produccion_por_cortes_2026.pdf');W,H=A4;M=32;navy=colors.HexColor('#243b53');gray=colors.HexColor('#f0f2f4');c=canvas.Canvas(str(out),pagesize=A4);c.setTitle('Resumen mensual de premios por periodos');summaries=[]
def table(data,widths,y,fs=9,align=True):
 t=Table(data,colWidths=widths);t.setStyle(TableStyle([('FONTNAME',(0,0),(-1,-1),'Helvetica'),('FONTNAME',(0,0),(-1,0),'Helvetica-Bold'),('FONTSIZE',(0,0),(-1,-1),fs),('BACKGROUND',(0,0),(-1,0),navy),('TEXTCOLOR',(0,0),(-1,0),colors.white),('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,gray]),('LINEBELOW',(0,0),(-1,-1),.3,colors.HexColor('#cbd2da')),('TOPPADDING',(0,0),(-1,-1),3),('BOTTOMPADDING',(0,0),(-1,-1),3),('LEFTPADDING',(0,0),(-1,-1),3),('RIGHTPADDING',(0,0),(-1,-1),3),('ALIGN',(1,1),(-1,-1),'RIGHT' if align else 'CENTER'),('VALIGN',(0,0),(-1,-1),'MIDDLE')]))
 tw,th=t.wrap(W,H);assert y-th>45;t.drawOn(c,M,y-th);return y-th
for idx,(name,a,b) in enumerate(cuts,1):
 hd=[x for x in h if a<=str(x['FECHA'])<=b];de=[x for x in d if a<=str(x['FECHA'])<=b]
 c.setFillColor(navy);c.setFont('Helvetica-Bold',21);c.drawString(M,H-49,'Resumen mensual de premios');c.setFont('Helvetica',13);c.drawString(M,H-73,f'{date(a)} al {date(b)}');c.setStrokeColor(navy);c.line(M,H-89,W-M,H-89)
 y=H-118;c.setFont('Helvetica-Bold',12);c.drawString(M,y,'Importes por legajo ($)');y-=15
 data=[['Legajo','Clark','Otras tareas','Resto','Total premio']];aggregate=[Decimal(0)]*4
 for l in legs:
  rd=[x for x in de if str(x['LEGAJO']).strip()==l];rh=[x for x in hd if str(x['LEGAJO']).strip()==l]
  amounts=[sum((D(x['A_PAGAR_TOTAL']) for x in rd if cat(x)==k),Decimal(0)) for k in ['Clark','Otras tareas','Resto']]+[sum((D(x['PREMIO']) for x in rh),Decimal(0))]
  data.append([l]+[money(v) for v in amounts]);aggregate=[u+v for u,v in zip(aggregate,amounts)]
  summaries.append({'periodo_desde':a,'periodo_hasta':b,'legajo':l,'clark':str(amounts[0]),'otras':str(amounts[1]),'resto':str(amounts[2]),'total':str(amounts[3])})
 data.append(['TOTAL']+[money(v) for v in aggregate]);y=table(data,[65,112,112,112,W-2*M-401],y)-24
 c.setFillColor(navy);c.setFont('Helvetica-Bold',12);c.drawString(M,y,'Produccion Clark');y-=15
 pr=[x for x in production if a<=str(x['FECHA'])<=b and x['ID_PV_GRUPO_DE_FUNCIONES']==2]
 data=[['Legajo','Real (pallets)','Equivalente (puntos)']]
 for l in legs:
  rr=[x for x in pr if str(x['LEGAJO']).strip()==l]
  data.append([l]+[money(sum((D(x[field]) for x in rr),Decimal(0))) if rr else '-' for field in ['PROD_REAL','TOTAL_DE_PUNTOS_EQUIVALENTES']])
 y=table(data,[65,(W-2*M-65)/2,(W-2*M-65)/2],y)-24
 for category in ['Clark','Otras tareas']:
  c.setFillColor(navy);c.setFont('Helvetica-Bold',12);c.drawString(M,y,f'{category} - dias por nivel de premio');y-=15
  rows=[x for x in de if cat(x)==category];levels=sorted({x['OBJETIVO_NIVEL_ALCANZADO'] for x in rows if x['OBJETIVO_NIVEL_ALCANZADO'] is not None},key=float)
  data=[['Legajo']+['Nivel '+str(v) for v in levels]]
  for l in legs:
   data.append([l]+[str(len({str(x['FECHA']) for x in rows if str(x['LEGAJO']).strip()==l and x['OBJETIVO_NIVEL_ALCANZADO']==v})) for v in levels])
  y=table(data,[65]+[(W-2*M-65)/max(1,len(levels))]*len(levels),y,fs=8.5,align=False)-24
 c.setFont('Helvetica',8);c.setFillColor(colors.HexColor('#536171'));c.drawString(M,y+13,'Un mismo dia puede registrar mas de un nivel.');c.drawRightString(W-M,24,f'{idx} / {len(cuts)}');c.showPage()
c.save();Path('outputs/resumen_mensual_cortes_validacion.json').write_text(json.dumps(summaries,indent=2),encoding='utf8');print(out.resolve())
import pypdfium2 as pdf
p=pdf.PdfDocument(str(out));assert len(p)==7
for i in range(7):
 text=p[i].get_textpage().get_text_range();assert all(l in text for l in legs)
 p[i].render(scale=1.3).to_pil().save(f'tmp/pdfs/corte_produccion_{i+1}.png')
print('7 paginas verificadas; 5 legajos por periodo')

