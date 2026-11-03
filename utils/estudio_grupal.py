"""Cálculo puro del premio grupal, separado de las fuentes y de la interfaz."""
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

DIVISIONES_DESCRIPCION = {
    '1': 'SECOS',
    '2': 'REFRIGERADOS',
    '4': 'REFRIGERADOS',
    '6': 'NOA',
}


def texto(value):
    return str(value or '').strip()


def division_label(value):
    codigo = texto(value)
    descripcion = DIVISIONES_DESCRIPCION.get(codigo, '')
    return f'{codigo} · {descripcion}' if descripcion else codigo


def division_codigos(value):
    raw_items = value if isinstance(value, (list, tuple, set)) else str(value or '').replace('|', ',').replace(';', ',').split(',')
    return {texto(item) for item in raw_items if texto(item)}


def jornada_pv_no_computable(row):
    estado = texto(row.get('ESTADO')).upper()
    situacion = texto(row.get('SITUACION')).upper()
    entrada_teorica = texto(row.get('ENTRADA_TEORICA'))
    salida_teorica = texto(row.get('SALIDA_TEORICA'))
    fichada_ingreso = texto(row.get('FICHADA_INGRESO'))
    fichada_egreso = texto(row.get('FICHADA_EGRESO'))
    ficho_ingreso = texto(row.get('FICHO_INGRESO')).upper()
    ficho_egreso = texto(row.get('FICHO_EGRESO')).upper()
    visible_desde_piso = texto(row.get('VISIBLE_DESDE_PISO')).upper()
    try:
        horas_trabajadas = Decimal(str(row.get('HORAS_TRABAJADAS') or 0))
    except Exception:
        horas_trabajadas = Decimal(0)
    sin_horario = entrada_teorica in {'', '------'} and salida_teorica in {'', '------'}
    sin_fichadas = fichada_ingreso in {'', '------'} and fichada_egreso in {'', '------'}
    no_ficho = ficho_ingreso in {'', 'NO', '0', 'N'} and ficho_egreso in {'', 'NO', '0', 'N'}
    no_visible = visible_desde_piso in {'', '0', 'NO', 'N'}
    return (estado == 'INCONSISTENTE' or situacion == 'INCONSISTENCIA') and sin_horario and sin_fichadas and no_ficho and horas_trabajadas == 0 and no_visible


def importe(value):
    return float(Decimal(str(value)).quantize(Decimal('.01'), rounding=ROUND_HALF_UP))


def inferir_turnos(jornadas):
    """Moda por días distintos. Empate: uso más reciente y luego código menor."""
    usos = defaultdict(lambda: defaultdict(set))
    for row in jornadas:
        legajo, turno, fecha = texto(row.get('LEGAJO')), texto(row.get('TURNO')), texto(row.get('FECHA'))
        if legajo and turno and fecha:
            usos[legajo][turno].add(fecha)
    resultado = {}
    for legajo, opciones in usos.items():
        cantidad = max(len(fechas) for fechas in opciones.values())
        candidatos = [turno for turno, fechas in opciones.items() if len(fechas) == cantidad]
        ultima = max(max(opciones[t]) for t in candidatos)
        finalistas = [t for t in candidatos if max(opciones[t]) == ultima]
        elegido = min(finalistas, key=lambda t: (0, int(t)) if t.isdigit() else (1, t))
        resultado[legajo] = dict(turno_probable=elegido, dias_turno=cantidad,
            total_dias=len(set().union(*opciones.values())),
            distribucion={t: len(fechas) for t, fechas in sorted(opciones.items())},
            criterio='mayoria' if len(candidatos) == 1 else 'empate_uso_reciente')
    return resultado


def calcular_grupal(personas, jornadas, produccion, parametros, operaciones, relaciones,
                    ausencias, desde, hasta, turnos_fijos, equivalencias_division=None):
    """Un resultado por sector/función/turno/día y un registro por legajo.

    El legajero y el turno fijo forman la nómina. PV determina asistencia;
    toda la producción del día se atribuye exclusivamente al turno madre.
    Ausencias y polivalencias se descuentan por unión, sin duplicar personas.
    La actividad WMS nunca se usa para inferir presencia.
    """
    dias = []
    cursor = datetime.strptime(desde, '%Y%m%d')
    while cursor <= datetime.strptime(hasta, '%Y%m%d'):
        dias.append(cursor.strftime('%Y%m%d'))
        cursor += timedelta(days=1)
    asistencia = defaultdict(list)
    for row in jornadas:
        legajo, fecha = texto(row['LEGAJO']), texto(row['FECHA'])
        asistencia[fecha, legajo].append(row)
    actividad = defaultdict(list)
    for row in produccion:
        # Toda la actividad del día se atribuye al turno madre del legajo.
        # No se filtra ni se agrupa por el turno de ejecución de la tarea.
        actividad[texto(row['fecha']), texto(row['legajo'])].append(row)
    nominas = defaultdict(list)
    for row in personas:
        if row.get('active'):
            nominas[texto(row['desc_sector_generico']), texto(row['desc_funcion'])].append(row)
    def alias(op):
        op = texto(op).upper()
        if op in {'CARGA CAMION', 'CARGA REFRIGERADOS'}:
            return 'CARGA'
        if op in {'GUARDAD', 'SURTIDO P.C', 'UBICAC.REAPRO', 'EXTRAC.REAPRO', 'EXTRAC.TRASP', 'EXTRAC. TRASP.'}:
            return 'CLARK'
        return op
    # Las relaciones actuales se acotan al perfil de legajero. Se conserva la
    # forma anterior de pares sólo para no romper escenarios históricos.
    reglas_por_perfil = None
    if isinstance(relaciones, dict):
        reglas_por_perfil = {tuple(str(item).strip().upper() for item in key):
                              {str(op).strip().upper() for op in value}
                              for key, value in relaciones.items()}
    else:
        relaciones = {(alias(a), alias(b)) for a, b in relaciones}
    equivalencias_por_operacion = {}
    for operacion_eq, grupos in (equivalencias_division or {}).items():
        equivalencias_por_operacion[texto(operacion_eq).upper()] = [
            division_codigos(divisiones) for divisiones in grupos.values()
        ] if isinstance(grupos, dict) else [division_codigos(grupos)]

    def division_equivalente(operacion_actual, divisiones_madre_actuales, division_real):
        real = texto(division_real)
        if not real:
            return False
        madres = division_codigos(divisiones_madre_actuales)
        if not madres:
            return False
        for grupo in equivalencias_por_operacion.get(texto(operacion_actual).upper(), []):
            if real in grupo and any(madre in grupo for madre in madres):
                return True
        return False

    def division_operativa(operacion_actual, desc_funcion, division_real):
        """Normaliza divisiones cuando la tarea WMS representa una operación
        del almacén madre aunque venga codificada con otra división.
        """
        operacion_norm = texto(operacion_actual).upper()
        funcion_norm = texto(desc_funcion).upper()
        if operacion_norm == 'RECEPCION' and funcion_norm in {
            'RECEPCION DE IMPORTADO NOA', 'REVISION NOA', 'REVISOR RECEPCION NOA',
            'DESCARGA CAMION NOA'
        }:
            return '6'
        return texto(division_real)
    columnas = {'PALET': 'palets', 'BULTO': 'cantidad', 'PLU': 'plus', 'HUECO': 'plus'}
    operaciones_sin_produccion = {
        'FICHADA ENTRADA', 'FIN DEL TURNO', 'MENU RADIOFRECUENCIA',
        'NECESIDADES FISIOLOGICAS', 'SIN DESC_FUNCION', '',
        # Soporte operativo: registra actividad WMS, pero no aporta unidad
        # computable ni debe transformar al legajo en polivalente.
        'CAMBIO ANDEN', 'CAMBIO ANDEN ENTRADA', 'SUPERVISION R',
        'BLOQ EXPEDI', 'CIERRE EXPED', 'CONS.PALLETS',
        # Tareas auxiliares: no son UC productiva para armado/carga grupal.
        # Si el legajo además tiene PICKIN u otra operación medible, esa
        # operación sigue computando normalmente.
        'ZUNCHADO PALLETS', 'TRASPASO ROTOS', 'ARMADO POLLOS'
    }
    nivel_1, nivel_2, nivel_3 = [], [], []
    for par in parametros:
        if not par.get('activo'):
            continue
        sector, funcion, turno = (texto(par[k]) for k in ('sector', 'funcion_legajero', 'turno'))
        operacion = texto(par.get('operacion_medible'))
        divisiones_madre = division_codigos(par.get('division_madre'))
        division_madre = ','.join(sorted(divisiones_madre, key=lambda item: (0, int(item)) if item.isdigit() else (1, item)))
        componentes = {texto(x.get('funcion_wms')).upper() for x in par.get('componentes', []) if texto(x.get('funcion_wms'))}
        componentes_polivalencia = {
            texto(x.get('funcion_wms')).upper()
            for x in par.get('polivalencia_componentes', par.get('componentes', []))
            if texto(x.get('funcion_wms'))
        }
        # Sin componentes se preserva el parámetro histórico de una operación.
        if not componentes and operacion:
            componentes = {operacion.upper()}
        unidades_componentes = {texto(x.get('unidad_medida')).upper() for x in par.get('componentes', [])
                               if texto(x.get('unidad_medida'))}
        unidad = next(iter(unidades_componentes)) if len(unidades_componentes) == 1 else operaciones.get(operacion, '')
        configurado = bool(componentes and unidad in columnas and par['uc_por_operario'] > 0)
        identidad = dict(sector=sector, funcion_legajero=funcion, turno=turno,
                         operacion=operacion, unidad_medida=unidad,
                         division_madre=division_madre,
                         grupo_productivo_id=par.get('grupo_productivo_id'),
                         grupo_productivo=par.get('grupo_productivo', ''))
        nomina = sorted((p for p in nominas[sector, funcion]
                         if texto(turnos_fijos.get(texto(p['legajo']))) == turno), key=lambda p: texto(p['legajo']))
        resumen = dict(identidad, nomina_total=len(nomina), dias=0, operarios_activos=0, sin_registro=0, uc_computables=0,
                       target=0, dias_cumplen=0, premio_grupal_total=0, dias_pendientes=0)
        for fecha in dias:
            people = []
            for person in nomina:
                legajo = texto(person['legajo'])
                ingreso = texto(person.get('fecha_ingreso')).replace('-', '')[:8]
                baja = texto(person.get('fecha_baja')).replace('-', '')[:8]
                vigente = not ((ingreso and fecha < ingreso) or (baja and fecha >= baja))
                records = asistencia[fecha, legajo]
                aplica_grupo = vigente
                # La pertenencia depende sólo del turno madre.
                # La vigencia afecta inclusión, no visibilidad.
                selected = records
                signatures = {(texto(r.get('AUSENTE')).upper(), texto(r.get('COD_AUSENTISMO')),
                               texto(r.get('DES_AUSENTISMO'))) for r in selected}
                jornadas_no_computables = [r for r in selected if jornada_pv_no_computable(r)]
                pv_no_computable = bool(selected) and len(jornadas_no_computables) == len(selected)
                confirmado = len(signatures) == 1 and not pv_no_computable
                flag, cod, descripcion = next(iter(signatures), ('', '', ''))
                ausente = flag in {'SI', 'SÍ', '1', 'S'}
                presente = flag in {'NO', '0', 'N'} and not cod and not descripcion
                confirmado = confirmado and (ausente or presente)
                permitida = ausente and bool(ausencias.get(cod, ausencias.get(descripcion, False)))
                acts = actividad[fecha, legajo]
                # Para polivalencia sólo cuentan actividades productivas. El
                # cache WMS también trae eventos administrativos del equipo o
                # de RF (fichadas, fin de turno, controles, menús) que no deben
                # convertir a todo el plantel en polivalente ni cambiarle la
                # división madre del día.
                acts_productivos = [
                    r for r in acts
                    if alias(texto(r.get('desc_funcion')).upper()) not in operaciones_sin_produccion
                    and (Decimal(str(r.get('produccion_real', 0) or 0)) > 0
                         if alias(texto(r.get('desc_funcion')).upper()) == 'CLARK'
                         else any(Decimal(str(r.get(columna, 0) or 0)) > 0 for columna in columnas.values()))
                ]
                presente_sin_actividad_productiva = confirmado and presente and not acts_productivos
                sin_pv_ni_actividad_productiva = not records and not acts_productivos
                ops = {alias(texto(r['desc_funcion']).upper()) for r in acts_productivos}
                # La operación madre viene del parámetro del grupo. Puede haber
                # polivalencia aun si ese día sólo trabajó en la otra operación.
                # PALETS OPERADOS combina Carga y Traslado para medir. La
                # regla de polivalencia conserva esa operación madre y se
                # aplica sólo a las operaciones B de este perfil.
                funciones_madre = {alias(item.upper()) for item in (componentes_polivalencia or componentes)}
                if operacion.upper():
                    funciones_madre.add(alias(operacion.upper()))
                if operacion.upper() == 'PALETS OPERADOS':
                    funciones_madre.update({'PALETS OPERADOS', 'CARGA', 'TRASLADO', 'CARGA REFRIGERADOS'})
                acts_madre_productivos = [
                    r for r in acts_productivos
                    if alias(texto(r.get('desc_funcion')).upper()) in funciones_madre
                ]
                cambios_funcion = []
                cambios_division = sorted({
                    division_operativa(operacion, r.get('desc_funcion'), r.get('division'))
                    for r in acts_madre_productivos
                    if divisiones_madre
                    and division_operativa(operacion, r.get('desc_funcion'), r.get('division'))
                    and division_operativa(operacion, r.get('desc_funcion'), r.get('division')) not in divisiones_madre
                    and not division_equivalente(operacion, divisiones_madre,
                                                division_operativa(operacion, r.get('desc_funcion'), r.get('division')))
                })
                if reglas_por_perfil is not None:
                    clave_regla = (sector.upper(), funcion.upper(), operacion.upper())
                    ops_configuradas = sorted(ops & reglas_por_perfil.get(clave_regla, set()))
                    polivalente = bool(ops_configuradas or cambios_funcion or cambios_division)
                else:
                    madres = ({'CARGA', 'TRASLADO', 'CARGA REFRIGERADOS'} if operacion.upper() == 'PALETS OPERADOS'
                              else {alias(item) for item in componentes})
                    ops_configuradas = sorted({b for a, b in relaciones if a in madres and b in ops and a != b})
                    polivalente = bool(ops_configuradas or cambios_funcion or cambios_division)
                motivos_polivalencia = []
                if ops_configuradas or cambios_funcion:
                    motivos_polivalencia.append('Cambio de función')
                if cambios_division:
                    motivos_polivalencia.append('Cambio de división')
                detalle_polivalencia = sorted(set(ops_configuradas + cambios_funcion +
                                                  [f'DIVISION {division_label(item)}' for item in cambios_division]))
                if operacion.upper() == 'CLARK':
                    producida = sum(Decimal(str(r.get('produccion_real', 0) or 0))
                                    for r in acts if texto(r['desc_funcion']).upper() in componentes)
                else:
                    producida = sum(Decimal(str(r.get(columnas.get(unidad, ''), 0) or 0))
                                    for r in acts if texto(r['desc_funcion']).upper() in componentes)
                computable = producida if aplica_grupo and confirmado and presente and not polivalente else Decimal(0)
                sin_registro = not records and not acts
                if pv_no_computable or presente_sin_actividad_productiva or sin_pv_ni_actividad_productiva:
                    aplica_grupo = False
                motivo = ('Fuera de vigencia' if not vigente else
                          'Jornada PV no computable' if pv_no_computable else
                          'Presente sin actividad productiva' if presente_sin_actividad_productiva else
                          'Sin PV ni actividad productiva' if sin_pv_ni_actividad_productiva else
                          'Sin asistencia ni actividad' if sin_registro else
                          'Asistencia sin confirmar' if not confirmado else
                          'Ausente permitido' if permitida else 'Polivalencia' if polivalente else
                          'Ausente no permitido: integra meta, no cobra' if ausente else 'Incluido')
                people.append(dict(identidad, fecha=fecha, legajo=legajo, nombre=person.get('nombre', ''),
                    turno_fijo=turno,
                    asistencia='Ausente' if confirmado and ausente else 'Presente' if confirmado else 'Sin registro' if not records else 'Sin confirmar',
                    tiene_actividad=bool(acts), sin_registro=sin_registro, vigente=vigente,
                    aplica_grupo=aplica_grupo, motivo_inclusion=motivo,
                    ausencia=descripcion or cod, cod_ausentismo=cod,
                    ausencia_permitida=permitida, es_polivalencia=polivalente,
                    polivalencia_motivos=motivos_polivalencia,
                    polivalencia_operaciones=detalle_polivalencia,
                    integra_meta=aplica_grupo and not permitida and not polivalente,
                    uc_brutas=float(producida), uc_computables=float(computable),
                    beneficiario=aplica_grupo and confirmado and presente and not polivalente, datos_completos=confirmado,
                    pendiente_calculo=aplica_grupo and not confirmado))
            base = sum(p['integra_meta'] for p in people)
            target_decimal = Decimal(base) * Decimal(str(par['uc_por_operario'])) * (1 - Decimal(str(par['factor_ausentismo'])) / 100)
            unidades_decimal = sum((Decimal(str(p['uc_computables'])) for p in people), Decimal(0))
            target, unidades = float(target_decimal), float(unidades_decimal)
            pending = sum(p['pendiente_calculo'] for p in people)
            evaluable = configurado and not pending and bool(people)
            cumple = evaluable and unidades_decimal > target_decimal
            pago = importe(par['premio_grupal']) if cumple else 0
            for person in people:
                person['cobra'] = cumple and person['beneficiario']
                person['premio_grupal'] = pago if person['cobra'] else 0
            estado = ('Falta operación medible u objetivo' if not configurado else
                      'Asistencia pendiente' if pending else
                      'Sin nómina activa' if not people else 'Supera la meta' if cumple else 'No supera la meta')
            day = dict(identidad, fecha=fecha, nomina_total=len(people),
                       activos=sum(p['aplica_grupo'] for p in people), operarios_activos=sum(p['aplica_grupo'] for p in people),
                       fuera_vigencia=sum(not p['vigente'] for p in people), sin_registro=sum(p['sin_registro'] for p in people),
                       presentes=sum(p['aplica_grupo'] and p['asistencia'] == 'Presente' for p in people),
                       ausentes_permitidos=sum(p['aplica_grupo'] and p['asistencia'] == 'Ausente' and p['ausencia_permitida'] for p in people),
                       ausentes_no_permitidos=sum(p['aplica_grupo'] and p['asistencia'] == 'Ausente' and not p['ausencia_permitida'] for p in people),
                       polivalentes=sum(p['aplica_grupo'] and p['es_polivalencia'] for p in people), nomina_computable=base,
                       operarios_promedio=sum(p['aplica_grupo'] and p['asistencia'] == 'Presente' and not p['es_polivalencia'] for p in people),
                       beneficiarios=sum(p['beneficiario'] for p in people), pendientes=pending,
                       objetivo_por_operario=par['uc_por_operario'], factor_ausentismo=par['factor_ausentismo'], target=target,
                       uc_computables=unidades, cumple=cumple, evaluable=evaluable,
                       parametro_configurado=configurado, estado=estado, premio_grupal=pago,
                       premio_grupal_total=importe(sum(Decimal(str(p['premio_grupal'])) for p in people)))
            nivel_2.append(day)
            nivel_3.extend(people)
            resumen['dias'] += 1
            resumen['operarios_activos'] += day['activos']
            resumen['sin_registro'] += day['sin_registro']
            resumen['uc_computables'] += unidades
            resumen['target'] += target
            resumen['dias_cumplen'] += int(cumple)
            resumen['dias_pendientes'] += int(not evaluable)
            resumen['premio_grupal_total'] += day['premio_grupal_total']
        resumen['premio_grupal_total'] = importe(resumen['premio_grupal_total'])
        resumen['cumplimiento'] = round(resumen['uc_computables'] / resumen['target'] * 100, 2) if resumen['target'] else 0
        nivel_1.append(resumen)
    grupos = {(texto(p['sector']), texto(p['funcion_legajero'])) for p in parametros if p.get('activo')}
    sin_turno = [dict(legajo=texto(p['legajo']), nombre=p.get('nombre', ''),
                     sector=texto(p['desc_sector_generico']), funcion_legajero=texto(p['desc_funcion']))
                 for p in personas if p.get('active') and not texto(turnos_fijos.get(texto(p['legajo'])))
                 and (texto(p['desc_sector_generico']), texto(p['desc_funcion'])) in grupos]
    return dict(nivel_1=nivel_1, nivel_2=nivel_2, nivel_3=nivel_3, total_filas=len(nivel_3), sin_turno=sin_turno)
