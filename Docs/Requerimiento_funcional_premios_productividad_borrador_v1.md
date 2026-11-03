# Solicitud de cambio o nueva funcionalidad
# Nuevo régimen de liquidación de premios de productividad

**Versión:** 0.1 — Primer borrador funcional  
**Fecha:** 27/10/2026  
**Estado:** En elaboración. Sujeto a revisión de Ingeniería, Operación e IT.  
**Solicitante y responsables de revisión/aprobación:** A completar.

## Índice

1. Introducción y objetivo
2. Situación actual y motivo del cambio
3. Alcance y relación entre módulos
4. Datos de entrada y trazabilidad
5. Nómina diaria y asignación de turno
6. Clasificación de funciones y funciones atadas
7. Ausencias y nómina computable
8. Target, producción y premio grupal
9. Escala y premio individual
10. Polivalencia y proporcional individual
11. Errores y excesos de TNC
12. Administración de parámetros
13. Consulta, recálculo y cierre de períodos
14. Ejemplos de aplicación
15. Efectos y beneficios esperados
16. Definiciones pendientes
17. Validación y aprobaciones

## 1. Introducción y objetivo

Se solicita implementar un nuevo régimen de liquidación de premios de productividad que reemplace completamente al método vigente. El sistema deberá determinar los premios correspondientes a cada empleado y jornada, aplicar las reglas de negocio definidas y permitir explicar el resultado desde la información operativa y de personal utilizada.

El requerimiento define necesidades funcionales, reglas de cálculo, controles y resultados esperados. La identificación de fuentes, interfaces, tablas, arquitectura y mecanismos técnicos de implementación corresponde a IT.

La solución deberá permitir administrar sus parámetros, corregir novedades que afecten períodos abiertos, recalcular los resultados y cerrar períodos de liquidación.

## 2. Situación actual y motivo del cambio

El régimen actual de premios se basa en un cálculo individual e incorpora conversiones, datos equivalentes, proporcionales y mediciones de metros recorridos, entre otros elementos. La combinación de estos criterios dificulta relacionar de manera directa la actividad realizada con el importe obtenido.

Esta complejidad dificulta explicar el premio a cada empleado y realizar un seguimiento de su producción y del resultado de liquidación. Se requiere un método con reglas explícitas, mediciones comprensibles y un detalle que permita identificar qué actividad se computó, qué condiciones se aplicaron y cómo se determinó el importe.

El sistema actual obtiene y conserva actividad del WMS. Esta capacidad constituye un antecedente que IT podrá evaluar para su reutilización, a fin de respaldar los cálculos y las consultas del nuevo régimen.

La implementación solicitada a IT deberá liquidar el método definitivo aprobado. Los umbrales, importes y demás parámetros iniciales deberán ser confirmados por los responsables del negocio.

El cambio busca disponer de un método consistente, administrable y explicable que contemple premios grupales, individuales, atados y de polivalencia, con reglas explícitas para nómina, asistencia, turnos y cierre de liquidación.

## 3. Alcance y relación entre módulos

El flujo funcional solicitado comprende:

**Obtención y conservación de datos → determinación de nómina diaria y turno efectivo → clasificación de asistencia y funciones → detección de polivalencia → determinación de target y producción computable → cálculo de premios → validación de pendientes → cierre del período.**

La administración de parámetros, las consultas y la trazabilidad deberán acompañar todo el proceso. Las correcciones y recálculos aplicarán únicamente a fechas abiertas.

| Módulo | Responsabilidad funcional | Resultado principal |
|---|---|---|
| Datos de entrada | Disponer de actividad, personal y novedades suficientes para el cálculo | Base diaria consultable y respaldada |
| Nómina y asistencia | Determinar pertenencia, turno efectivo y exclusiones | Nómina diaria y registros pendientes |
| Cálculo grupal | Determinar target, producción y cumplimiento | Habilitación del premio grupal |
| Cálculo individual | Determinar nivel y pago por función medible | Premio individual diario |
| Polivalencia | Detectar cambios habilitantes y proporcionar el individual | Pago único y detalle por función |
| Funciones atadas | Aplicar el cumplimiento de un grupo medible asociado | Premio atado |
| Administración | Mantener reglas y parámetros con vigencia | Configuración reproducible |
| Liquidación | Consultar, recalcular y cerrar rangos de fechas | Período liquidado y bloqueado |

## 4. Datos de entrada y trazabilidad

### Objetivo

Contar con la información necesaria para calcular y explicar cada premio sin prescribir su origen técnico.

### Información requerida

- Identificación del empleado y clasificación estándar del legajero: división, función madre y turno madre, con la vigencia correspondiente.
- Actividad operativa registrada en el WMS: empleado, jornada, función u operación realizada, división, horario, tiempo efectivo y unidades de producción.
- Presencia y novedades de ausencia por jornada, con su tipo o motivo.
- Identificación de horas extras y actividad correspondiente, para excluirlas del régimen.
- Condiciones de la jornada y esquema horario del empleado, incluido el horario de inicio, necesarios para determinar el multiplicador de unidades contables aplicable.
- Parámetros vigentes de funciones, mediciones, umbrales, importes, márgenes de ausentismo, asociaciones y almacenes.
- Información de errores y TNC necesaria para aplicar las penalizaciones, una vez definidas sus reglas.

### Reglas y salidas

El sistema deberá conservar el detalle de la actividad operativa utilizada, permitiendo consultar la producción computada por empleado y jornada y respaldar el cálculo. No se contempla un proceso de edición de actividad operativa; las correcciones funcionales relevadas corresponden principalmente a nómina, motivos de ausencia y otras novedades de liquidación.

Deberá poder distinguirse la información recibida, las decisiones administrativas, los parámetros aplicados y los resultados calculados. Los faltantes o inconsistencias que impidan resolver un cálculo deberán quedar visibles como pendientes.

Las unidades contables y actividades reconocidas se definen a continuación. Se deberá evitar que una misma actividad se compute más de una vez en una misma medición, distinguiendo las contribuciones de fases diferentes que correspondan.

### Criterios de medición por función

| Función medible | Unidad contable | Actividad reconocida |
|---|---|---|
| Armado | Caja preparada | Preparación de cajas |
| Recepción | Etiqueta ingresada al CD | Ingreso de etiquetas al Centro de Distribución |
| Clark | Etiqueta operada | Operación de etiquetas en tareas de autoelevadores |
| Control | PLU controlado | Control de PLUs |
| Carga | Etiqueta acarreada o cargada | Acarreo de etiquetas desde y hacia jaula y carga de etiquetas en el camión |

Los umbrales y las escalas de cada función deberán expresarse en su unidad contable correspondiente. Estas definiciones funcionales no prescriben registros, campos ni mecanismos de extracción técnicos.

En Carga deberán distinguirse las contribuciones por acarreo desde y hacia jaula y por carga en el camión, conservando el detalle de la actividad y del empleado que la realizó. Se reconocerá una unidad a cada empleado que opere la etiqueta. Si una persona realiza el acarreo y otra la carga en el camión, cada una recibirá una unidad por esa etiqueta.

Si el mismo legajo opera la misma etiqueta en ambas fases o registra varias intervenciones sobre ella, se computará una sola unidad para ese legajo. Aunque Operación informa que la ejecución de ambas fases por una misma persona no es habitual, el sistema deberá contemplar esta situación para evitar el doble cómputo. El alcance temporal de esta regla ante una eventual reoperación de la etiqueta en distintas jornadas deberá definirse.

Para completar cada medición se deberán acordar las condiciones que hacen válida una actividad, su atribución al empleado y jornada y el tratamiento de repeticiones, anulaciones y tareas incompletas. En particular, deberá precisarse cuándo una etiqueta o un PLU intervenido más de una vez representa una nueva unidad computable.

### Multiplicador de unidades contables

El sistema deberá permitir administrar factores multiplicadores sobre las unidades contables según las condiciones de trabajo de la jornada, tales como fines de semana, feriados y tratamientos diferenciados según el esquema horario y el horario de inicio.

La condición de domingo o feriado, por sí sola, no determinará el factor: podrán existir tratamientos distintos para jornadas iniciadas en diferentes horarios. Por ejemplo, una jornada que comienza un domingo a las 10:00 podrá tener un tratamiento diferente de otra que comienza ese domingo a las 22:00, según la configuración vigente.

**Unidades computables = unidades reales reconocidas × multiplicador aplicable.**

El multiplicador se aplicará a las unidades reconocidas conforme a las reglas de cada medición, respetando las exclusiones de actividad definidas para cada cálculo. Las unidades resultantes se utilizarán para evaluar el cumplimiento grupal y el nivel individual. El factor no modificará los umbrales, la cantidad de niveles ni los importes de premios configurados.

Por ejemplo, 800 cajas reales reconocidas con factor 1,25 resultan en 1.000 cajas computables. Estas unidades se compararán con los umbrales existentes. Cuando exista polivalencia, se mantendrán las reglas de proporcional individual por tiempo y la exclusión de la persona y sus unidades del cálculo grupal. Las horas extras continuarán excluidas.

La administración deberá permitir mantener las condiciones de aplicación y sus factores, con vigencia e historial. La consulta deberá distinguir unidades reales, condición aplicada, factor utilizado y unidades computables resultantes, permitiendo explicar el reconocimiento adicional sin perder la referencia de la producción real.

## 5. Nómina diaria y asignación de turno

### Objetivo

Determinar los empleados correspondientes a cada grupo y jornada y asignar su actividad al turno efectivo.

### Definición del grupo

Los grupos se identificarán por **división, función y turno efectivo**. No se utilizará el concepto de sector como dimensión funcional del régimen.

Se conservarán la división, función y turno madre del legajo como referencia. Los turnos tienen horarios fijos. La asignación para el cálculo deberá responder al turno en el que se realiza efectivamente la actividad habitual.

Si un empleado cuyo turno madre es Mañana realiza su actividad completa en Tarde, participará en el cálculo del turno Tarde, tanto por su pertenencia a la nómina computable como por su producción, sujeto a las restantes reglas del régimen.

Las horas extras y su producción quedan fuera del premio. Cuando no pueda determinarse el turno efectivo, el registro deberá quedar pendiente para resolución de un administrador. No se establece una asignación automática al turno madre como salida de esa excepción.

### Pantalla de validación de legajos

Se deberá disponer de una pantalla que permita consultar todos los legajos y visualizar:

- División, función y turno madre.
- Clasificación de la función: medible, atada o excluida.
- Medición asociada al grupo madre, o grupo medible asociado cuando corresponda a una función atada.
- Turno efectivo por jornada y su estado de resolución.
- Faltantes de asociación y demás pendientes que requieran intervención.

Las resoluciones administrativas deberán conservar responsable, fecha, criterio aplicado y jornadas afectadas.

## 6. Clasificación de funciones y funciones atadas

| Clasificación | Regla de premio |
|---|---|
| Medible | Puede cobrar individual más grupal, o individual proporcional más polivalencia, según corresponda |
| Atada | Cobra únicamente premio atado; no cobra individual, grupal propio ni polivalencia |
| Excluida | No cobra premios |

### Funciones medibles

Son las funciones con medición directa de producción. El target se compone exclusivamente de su nómina directa. No se incorporarán legajos de funciones atadas para incrementar su objetivo.

### Funciones atadas

Cada función atada deberá asociarse a un grupo medible específico identificado por división, función y turno efectivo.

Si el grupo medible asociado alcanza su target, cada empleado efectivamente presente de la función atada cobrará su **premio atado**. El importe se administrará por división y función madre según la clasificación estándar del legajero, y podrá diferir del premio grupal de la función medible asociada.

Las nóminas se mantienen separadas. La asociación transmite el resultado de cumplimiento para habilitar el pago; no mezcla nóminas ni producción.

### Funciones excluidas

Sus empleados no participan del pago de premios. La clasificación de una tarea como no medible o atada no impide que un empleado de función madre medible genere polivalencia al realizarla, conforme al apartado 10.

## 7. Ausencias y nómina computable

### Objetivo

Determinar el efecto de cada tipo de ausencia sobre el objetivo grupal, separándolo del derecho a cobrar.

Se partirá de toda la nómina del grupo correspondiente a la jornada. Se descontarán los legajos con tipos de ausencia cuya marca **“Incluir en objetivo grupal”** esté configurada en **No**. También se excluirán los legajos que generen polivalencia en esa jornada.

Deberá existir una pantalla de administración de tipos de ausencia que permita consultar y mantener dicha marca, con vigencia e historial.

**Quien no está presente no cobra premio, aunque la ausencia sea permitida.** La marca de inclusión en objetivo no habilita el pago.

Una ausencia con marca Sí mantiene al empleado en la base del target, pero no le otorga derecho a cobrar. Una ausencia con marca No lo excluye de esa base y tampoco habilita cobro.

## 8. Target, producción y premio grupal

### Entradas

Nómina computable diaria del grupo, umbral de la función, margen de ausentismo y producción válida de la nómina directa.

### Target diario

**Target grupal = umbral de la función × cantidad de legajos computables × (1 − margen de ausentismo).**

El umbral y el porcentaje de margen deberán ser administrables. La granularidad final de sus configuraciones se deberá confirmar; el grupo de cálculo permanece identificado por división, función y turno efectivo.

### Producción computable

Se sumarán las unidades contables de la nómina directa del grupo, excluyendo:

- Actividad realizada en horas extras.
- Todas las unidades de los empleados que hayan generado polivalencia durante esa jornada.

Sobre las unidades reales reconocidas y habilitadas para el cálculo se aplicarán los multiplicadores correspondientes a las condiciones de cada jornada y esquema horario. La suma de las unidades computables resultantes será la producción utilizada para validar el cumplimiento del target.

Un empleado con polivalencia sale tanto de la cantidad de legajos utilizada para el target como de la producción contra la que se valida su cumplimiento.

### Habilitación e importe

El cumplimiento es binario:

- **Producción computable mayor o igual al target:** cada participante efectivamente presente y habilitado cobra el premio grupal fijo configurado.
- **Producción computable menor al target:** no se paga premio grupal.

Superar el target en mayor proporción no incrementa el premio grupal. El premio individual es independiente de este resultado.

### Salidas

Por jornada y grupo se deberá mostrar la nómina base, exclusiones y motivos, cantidad computable, umbral, margen, target resultante, producción, resultado de cumplimiento, importe aplicable y beneficiarios.

## 9. Escala y premio individual

### Objetivo

Remunerar el nivel de producción alcanzado por cada empleado de función medible, independientemente del cumplimiento grupal.

La escala será administrable por división y función medible. Su configuración inicial contemplará cinco niveles, pero deberá permitir agregar, modificar o quitar niveles, editando umbrales e importes con sus respectivas vigencias.

Se pagará únicamente el importe del **nivel más alto alcanzado**. Los niveles no son acumulativos.

Los umbrales y los importes se expresan sobre una jornada de referencia de **8 horas**.

La producción evaluada para determinar el nivel individual será la resultante de aplicar el multiplicador correspondiente a las unidades reales reconocidas. Los umbrales e importes permanecerán según la escala vigente, con el ajuste por tiempo únicamente en los casos de polivalencia.

### Sin polivalencia

Se evaluará la producción contra la escala completa de 8 horas y se pagará el importe completo del nivel alcanzado. No se proporcionará el umbral o el importe por el tiempo efectivo cuando no exista polivalencia. La actividad en horas extras queda excluida.

### Con polivalencia

Se aplicará el proporcional desarrollado en el apartado 10, por cada función medible realizada.

### Composición

Sin polivalencia, podrá corresponder solo individual, solo grupal, ambos o ninguno. No alcanzar el target grupal no impide cobrar el nivel individual alcanzado.

## 10. Polivalencia y proporcional individual

### Empleados alcanzados

La polivalencia aplica únicamente a empleados cuya función madre es medible. Las nóminas de funciones atadas o excluidas no cobran polivalencia.

### Condiciones habilitantes

Se habilita por un cambio de función o un cambio de almacén. No se exige un tiempo mínimo en la nueva tarea. Un cambio desde una función medible a una tarea no medible o atada también habilita el pago.

Se pagará **una sola vez por empleado y jornada**, aunque existan varios cambios de función o almacén.

### Almacenes

| Almacén | Divisiones integrantes |
|---|---|
| Secos | Secos y NOA |
| Refri | Refrigerados y Congelados |

Esta agrupación se utilizará exclusivamente para detectar polivalencia. No consolida grupos, nóminas, targets ni producción grupal.

Cambiar de división dentro del mismo almacén, manteniendo la función, no habilita polivalencia. La relación entre divisiones y almacenes deberá ser administrable.

### Importe y efecto grupal

El importe se configurará por división y función madre, independientemente del premio grupal. La operación podrá fijar importes iguales o distintos.

El empleado con polivalencia no cobra premio grupal y se excluye, junto con todas sus unidades contables de la jornada, del cálculo grupal. La pertenencia y el efecto de su actividad sobre eventuales grupos de destino deberán explicitarse antes de la implementación, sin asumir su incorporación automática.

### Proporcional del individual

Se utilizará el tiempo de actividad efectiva registrado en el WMS para cada función, excluyendo horas extras. El divisor será siempre 8 horas, no la suma de horas efectivas registradas.

Para cada función medible realizada:

1. **Proporción de jornada = horas efectivas en la función / 8.**
2. **Umbral proporcional de cada nivel = umbral de 8 horas × proporción.**
3. Determinar el nivel más alto alcanzado con la producción de esa función.
4. **Premio individual proporcional = importe del nivel alcanzado × proporción.**

El premio individual diario será la suma de los proporcionales de las funciones medibles realizadas. El tiempo en tareas no medibles o atadas no genera premio individual.

**Pago diario con polivalencia = suma de individuales proporcionales + un único importe de polivalencia**, sujeto a presencia y a las penalizaciones que se definan.

La atribución de unidades y tiempos cuando se realiza la misma función en distintas divisiones deberá precisarse, especialmente si existen escalas diferentes.

## 11. Errores y excesos de TNC

La regla general definida es: **quien incurra en un error o exceso de TNC penalizable no cobra ningún premio que le corresponda**.

Quedan pendientes de definición la clasificación de errores penalizables, los criterios para determinar excesos de TNC, el alcance temporal de la pérdida del premio y el procedimiento de validación o resolución de estos casos.

No se deberán inferir porcentajes de descuento, tolerancias ni penalizaciones parciales. Una vez definidas, las reglas y los parámetros deberán contar con administración y trazabilidad, y los pendientes que afecten el cálculo impedirán cerrar el período.

## 12. Administración de parámetros

Cada conjunto de reglas y valores deberá contar con su propia administración funcional. Podrán organizarse en pantallas relacionadas, manteniendo identificables sus responsabilidades.

| Administración | Contenido mínimo |
|---|---|
| Clasificación de funciones | Medible, atada o excluida por la clasificación aplicable del legajero |
| Operaciones medibles | Asociación de funciones a mediciones y definición de unidades computables |
| Multiplicadores de producción | Condiciones de jornada y esquema horario, horario de inicio y factores aplicables, con vigencias e historial |
| Funciones atadas | Grupo medible asociado e importe propio por división y función madre |
| Turnos | Horarios fijos y gestión de excepciones de asignación |
| Ausencias | Tipos y marca “Incluir en objetivo grupal” |
| Cálculo grupal | Umbrales, margen de ausentismo e importes fijos |
| Escalas individuales | Niveles, umbrales e importes por división y función medible |
| Polivalencia | Importe por división y función madre y agrupación de divisiones en almacenes |
| Errores y TNC | Clasificaciones y reglas, pendientes de definición |

Los parámetros deberán conservar fecha de vigencia e historial de cambios, identificando al responsable de la modificación. La administración deberá permitir revisar asociaciones faltantes o inconsistentes.

Al modificar parámetros se deberá ofrecer la alternativa de aplicación retroactiva sobre fechas abiertas. Antes de confirmar el recálculo, se deberá poder revisar el impacto y las diferencias. Ningún cambio podrá alterar resultados de períodos liquidados.

## 13. Consulta, recálculo y cierre de períodos

### Consulta y explicación

El sistema deberá permitir consultar resultados por período, división, función, turno, empleado y jornada. Para cada importe deberá poder explicarse:

- Grupo y clasificación aplicados.
- Presencia, ausencia y efectos sobre el objetivo y el cobro.
- Actividad, tiempos y unidades computados o excluidos.
- Unidades reales reconocidas, condición y multiplicador aplicados y unidades computables resultantes.
- Target y cumplimiento del grupo asociado.
- Escala, nivel y proporciones individuales aplicadas.
- Motivo e importe de polivalencia o premio atado, cuando corresponda.
- Penalizaciones y pendientes, una vez definidas sus reglas.
- Total y parámetros vigentes utilizados.

### Recálculo

Se permitirá recalcular jornadas abiertas ante modificaciones de nómina, tipos o motivos de ausencia, resolución de turnos y otras novedades o parámetros que afecten el cálculo.

Deberá conservarse la trazabilidad entre el resultado anterior y el nuevo, identificando el motivo del cambio y las diferencias. El recálculo utilizará la actividad operativa conservada y los datos y parámetros que correspondan a las fechas afectadas.

### Selección y cierre

El operador podrá seleccionar libremente el rango de fechas. El sistema sugerirá el mes calendario vencido, con posibilidad de editar ambas fechas.

No se podrá cerrar un período con registros pendientes de resolución dentro del rango seleccionado. El sistema deberá mostrar el detalle que impide el cierre.

Una vez confirmado el cierre, ese rango quedará en estado **Liquidado** y no podrá recalcularse. Se deberán conservar sus resultados y la información necesaria para reproducir su explicación. No se contempla reapertura ni generación de ajustes sobre períodos cerrados en este alcance.

El comportamiento ante rangos que incluyan fechas ya liquidadas deberá resolverse sin permitir una nueva liquidación ni alteración de esas fechas.

## 14. Ejemplos de aplicación

Los importes y cantidades siguientes son ilustrativos y no constituyen valores aprobados.

### 14.1. Ausencias y target

Un grupo tiene 10 legajos. Dos tienen ausencias con “Incluir en objetivo grupal” = No. El umbral es 100 unidades y el margen de ausentismo es 10 %.

**Target = 100 × 8 × 0,90 = 720 unidades.**

Con 720 unidades computables se habilita el premio grupal fijo para los participantes presentes y habilitados. Los ausentes no cobran, independientemente de que su ausencia sea permitida.

### 14.2. Independencia del premio individual

Un grupo no alcanza el target. Un empleado de función medible, sin polivalencia, alcanza el nivel 2 de su escala individual.

No cobra grupal, pero cobra el importe completo del nivel 2. No suma los importes de los niveles anteriores.

### 14.3. Varias funciones y un solo pago de polivalencia

Un empleado de función madre medible realiza Armado, luego Clark y luego Carga durante la jornada habitual.

Cobra un único importe de polivalencia según su división y función madre. Su legajo y todas sus unidades quedan fuera del cálculo grupal. El individual se calcula por el tiempo efectivo de cada función medible, con divisor 8.

### 14.4. Proporcional de una función medible

Un empleado con polivalencia registra 3 horas efectivas en una función. Un nivel de su escala de 8 horas tiene umbral de 800 unidades e importe de $ 8.000.

- Proporción: 3 / 8 = 37,5 %.
- Umbral proporcional de ese nivel: 800 × 37,5 % = 300 unidades.
- Si ese es el nivel más alto alcanzado, pago por esa función: $ 8.000 × 37,5 % = $ 3.000.

Se repite el procedimiento para las restantes funciones medibles. Si otras 3 horas corresponden a una tarea atada o no medible, ese tiempo no genera individual ni cambia el divisor de 8.

### 14.5. Premio atado

Una función atada de Tarde está asociada a un grupo medible de una división y función determinadas de Tarde. El grupo alcanza su target.

Los presentes de la función atada cobran su importe propio configurado. No cobran individual ni polivalencia y no se agregan a la nómina del grupo medible.

### 14.6. Cambio de almacén

Un empleado de función madre medible realiza la misma función en Secos y NOA: no genera polivalencia por ese movimiento. Si realiza actividad en Refrigerados, existe cambio de almacén y genera un único premio de polivalencia.

### 14.7. Turno pendiente y cierre

Una jornada no permite determinar el turno efectivo. El registro queda pendiente de resolución administrativa. Mientras continúe pendiente, no podrá cerrarse ningún rango que incluya esa fecha y ese registro.

Resuelta la excepción y completadas las validaciones, podrá cerrarse el período. Después del cierre, no podrá recalcularse.

## 15. Efectos y beneficios esperados

- Reemplazo integral del régimen anterior por reglas explícitas y administrables.
- Explicación del premio desde la nómina, asistencia, actividad y parámetros utilizados.
- Separación entre funciones medibles, atadas y excluidas, sin mezcla de nóminas.
- Tratamiento uniforme de polivalencia, proporcional individual y horas extras.
- Corrección de períodos abiertos con diferencias trazables.
- Protección de las liquidaciones mediante cierre y bloqueo de recálculo.

La transición deberá incluir validación de resultados con ejemplos acordados que permitan verificar cada regla y reconstruir el importe obtenido. El proporcional individual por polivalencia deberá validarse con casos específicos de tiempos, funciones y niveles alcanzados.

## 16. Definiciones pendientes

Los siguientes puntos no se consideran resueltos por este borrador:

| Tema | Definición necesaria |
|---|---|
| Errores y TNC | Clasificación, criterios de exceso, alcance temporal, validación y administración de penalizaciones |
| Medición por operación | Completar condiciones de validez y atribución, repeticiones, anulaciones y tareas incompletas sobre las unidades ya definidas. Precisar conteo de PLUs controlados y etiquetas intervenidas varias veces. Para Carga, definir el alcance temporal de la unidad única por etiqueta y legajo ante reoperaciones en distintas jornadas |
| Parámetros grupales | Confirmar la granularidad de umbral, margen e importe, incluyendo posibles diferencias por turno |
| Polivalencia y destino | Precisar el efecto sobre los grupos de destino; no asumir incorporación automática de legajo o producción |
| Misma función en varias divisiones | Atribución de producción y tiempos y escala individual aplicable |
| Jornada y tiempo WMS | Regla funcional para intervalos, solapamientos, cruce de fecha y separación de horas extras; tratamiento de inconsistencias |
| Presencia efectiva | Tratamiento de jornadas parciales y novedades combinadas, sin alterar las reglas ya acordadas |
| Turnos | Horarios y criterio de resolución automática; facultades y registro de la resolución administrativa |
| Redondeos | Precisión de tiempos, unidades, targets proporcionales e importes |
| Multiplicadores | Condiciones y factores iniciales, tratamiento de coincidencias entre condiciones —por ejemplo, domingo y feriado— y regla para jornadas que atraviesen fechas o franjas horarias |
| Casos sin base | Tratamiento de nómina computable cero, escala faltante y asociaciones faltantes |
| Cierre | Permisos, confirmación del operador y tratamiento de rangos que contengan fechas previamente liquidadas |
| Resultado final | Formato de salida y circuito funcional posterior para efectivizar el pago |
| Valores iniciales | Nómina alcanzada, asociaciones, escalas, importes, umbrales y márgenes aprobados |

## 17. Validación y aprobaciones

Antes de la aprobación definitiva se deberán completar los pendientes y validar, como mínimo, los casos del apartado 14 y las situaciones de penalización que se definan.

Se deberán acordar los responsables de:

- Validar reglas de negocio y valores iniciales.
- Administrar parámetros, novedades y excepciones.
- Confirmar el cierre de períodos.
- Validar resultados y autorizar la puesta en vigencia.

**Aprobaciones:** a completar por las áreas responsables. Este borrador no constituye aprobación de valores económicos ni autorización de puesta en producción.
