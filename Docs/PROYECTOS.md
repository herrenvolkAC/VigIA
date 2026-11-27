# Proyectos

Módulo integrado en `/proyectos`, con acceso desde el selector y estilo compartido con Horas Extras.

## Accesos

En **Dispositivos → Accesos**, elegir usuario y habilitar **Proyectos**. Usa el permiso central `proyectos`; los administradores conservan el acceso habitual. Todos los usuarios habilitados pueden consultar y editar el plan compartido completo, incluidos responsables y estructura. No hay permisos individuales por proyecto en esta versión.

La pantalla y todos los endpoints `/api/proyectos` requieren sesión válida, dispositivo aprobado y permiso del módulo. La API repite la comprobación para evitar depender únicamente del middleware.

## Reglas

- Cada proyecto es una tarea sin madre. Sus tareas pueden anidarse y moverse mediante el campo «Tarea madre»; se impiden ciclos.
- Nombre, responsable e inicio/fin planificados son obligatorios en las tareas finales. La descripción es obligatoria para proyectos raíz y tareas con hijas, tanto al crear como al editar; no se aceptan sólo espacios. Para convertir una hoja en madre, completar antes su descripción. Los registros existentes no se borran ni se completan con texto inventado.
- Comentarios propios por tarea: texto, usuario autenticado y fecha/hora del servidor en UTC (mostrada en hora argentina). Son registros sucesivos, independientes de las horas y del avance; agregar comentarios no invalida las ediciones simultáneas de la tarea. Se registran también en el historial. El detalle muestra hasta 500 comentarios de esa tarea, de más reciente a más antiguo.
- La grilla termina con Descripción (editable con doble clic, Ctrl+Enter para guardar) y Último comentario (fecha, usuario y texto; clic para abrir el registro de origen). En las madres muestra el más reciente entre sus comentarios y los de toda su rama, con el nombre de la subtarea de origen.
- Días corridos. Avance estimado lineal: 0 % al inicio y 100 % al fin, limitado a ese rango. Una tarea de un solo día llega al 100 % estimado ese mismo día. Se usa la fecha de Argentina (UTC−3).
- El avance real se carga manualmente de 0 a 100 en las hojas. Llegar a 100 cierra la tarea; elegir Cerrada también fija 100.
- Las madres consolidan las fechas mínima/máxima y los avances de sus hojas. Se pondera por duración `fin − inicio`, con mínimo de un día. Cada hoja pesa una sola vez, independientemente de la profundidad.
- Cerrar una madre cierra todos sus descendientes, previa confirmación en pantalla y con historial por tarea. Si se baja el avance de una hoja, los resúmenes se reabren automáticamente.
- El estado de las madres es derivado: pendiente si el avance es 0, en curso entre 0 y 100, cerrada al 100. Para reabrir una madre se modifica alguna de sus hojas.
- Agregar una subtarea convierte la tarea en resumen; sus fechas y avances pasan a depender de sus hijas. Agregar una hoja pendiente a un proyecto cerrado lo reabre.
- Horas opcionales por tarea, fecha, cantidad (hasta 24 por carga), comentario y usuario. Se acumulan hacia arriba y no afectan el avance. No se implementó edición/eliminación de cargas en esta versión.
- Historial con usuario, fecha UTC y valores anteriores/nuevos. El detalle de una madre incluye cambios y horas de sus descendientes, hasta 500 registros recientes por sección.
- Control de concurrencia por tarea (`version`): creaciones independientes y ediciones de tareas distintas no se bloquean. El cambio de una hoja incrementa la versión de sus ancestros para impedir cerrar una madre desde una foto anterior a cambios en sus descendientes. Si hay conflicto sobre esa tarea, se conserva el borrador en pantalla. Los clientes antiguos sin `version` conservan el control global solamente para editar; crear y cargar horas no se bloquea por revisión global.
- Inicio/fin reales opcionales y editables en hojas. No admiten fechas futuras ni fin anterior al inicio. Cargar avance o elegir En curso propone inicio real de hoy si falta. Cerrar o llegar al 100 propone fin real de hoy si falta; informar fin real cierra al 100. Reabrir elimina el fin real, conservando el inicio.
- Las madres calculan el menor inicio real conocido salvo que el usuario informe un inicio real manual (editable desde grilla o formulario, incluso para proyectos históricos). El inicio manual se conserva al agregar subtareas y modificar avances. Borrar ese campo en una madre restaura el cálculo desde sus hijas. El fin real se consolida únicamente cuando todas sus hijas están cerradas y tienen fin real. La migración deja en blanco las fechas reales históricas desconocidas.
- Atrasada: tarea abierta vencida respecto del fin planificado, por debajo del avance esperado según las fechas planificadas, o sin iniciar después del inicio planificado. Cerrada fuera de plazo: fin real posterior al planificado. El indicador se calcula al consultar y se refresca automáticamente al cambiar el día cuando no hay una edición abierta.
- + Subtarea abre una línea de carga debajo de la madre, sin modal. Permite completar nombre, responsable, inicio/fin planificados y reales, avance real, estado y descripción antes de guardar. Guardar crea la tarea; Cancelar/Escape descarta sólo el borrador. El inicio propuesto es el fin de la última hermana creada; la primera usa el inicio de la madre.
- Doble clic o Enter sobre una celda editable permite modificar nombre, responsable, fechas planificadas/reales, avance y estado. Enter o ✓ guarda; Escape o × cancela. Los resúmenes derivados no admiten edición manual. Detalle abre el formulario completo.
- Calendario mensual: clics alternados para inicio y fin. Cada nuevo inicio reinicia el rango; se puede navegar entre meses sin perder la selección.
- Filtro por usuario responsable (texto del responsable), combinado con proyecto y búsqueda. Conserva los ancestros para mostrar el contexto jerárquico.
- Pestañas Tabla jerárquica y Gantt con filtros y expansión compartidos. Escala Días / Semanas / Meses; abre en semanas, de lunes a domingo. El cambio de escala sólo modifica la vista, conservando fechas y avances. Barras del período estimado, relleno del avance real, marca del avance estimado, línea de hoy y línea inferior de fechas reales. Clic en barra para editar, sin arrastre de fechas ni dependencias.
- Pestaña Reportes con subtabs Indicadores y Grilla. Filtros propios multiselección por proyecto, responsable, estado, situación y semanas (anteriores, actual, próxima y posteriores), además de nivel, fechas y búsqueda. Varias opciones de un filtro se combinan con OR; los distintos filtros se combinan con AND. Todos / Ninguno por cada filtro; una selección vacía no devuelve registros.
- Reportes usa la superposición con el período planificado, incluidas fechas límite. Semanas de lunes a domingo. “Semana actual y futuras” consulta tareas pendientes/en curso que intersectan desde el lunes actual en adelante, respetando los otros filtros elegidos. Limpiar filtros restablece todos y el nivel Tareas finales.
- Indicadores visuales: dona por estado, dona por situación de plazos, barras apiladas por responsable, comparación de avance estimado y real por proyecto y carga planificada por semana. Reemplazan las tarjetas y la tabla numérica de Indicadores; la Grilla conserva sus columnas y funcionamiento. Todos usan los filtros propios del reporte.
- La comparación por proyecto pondera los registros filtrados por su duración planificada, con mínimo de un día. Por defecto se usan sólo tareas finales para evitar doble conteo de resúmenes. En Todos los niveles se incluyen explícitamente las filas filtradas y sus resúmenes.
- La carga semanal muestra las dos semanas anteriores, la actual y cinco futuras. Cada registro aparece en toda semana con superposición de su período planificado; sus columnas no deben sumarse como tareas únicas. Colores consistentes, leyendas, valores y descripciones accesibles; sin datos se muestra un estado vacío, no porcentajes inventados.
- La grilla de Reportes permite abrir el detalle de la tarea y los comentarios de origen. Actualizar datos mantiene los filtros del reporte.
- Sin dependencias ni eliminación de tareas en esta versión.

## Instalación

Reiniciar VigIA para registrar las rutas y crear las tablas automáticamente. El arranque agrega automáticamente las columnas `version`, `inicio_real` y `fin_real` y la tabla de comentarios a la base existente, conservando sus datos. Respaldar la base antes de actualizar producción y desplegar juntos backend y archivos estáticos; reiniciar y recargar los navegadores. No requiere paquetes adicionales. Base SQLite independiente `proyectos.db`, respetando `VIGIA_DB_DIR`; override opcional `VIGIA_PROYECTOS_DB_PATH` (archivo o carpeta). Incluida en el respaldo central existente cuando esté habilitado.

Pruebas aisladas: `python -m pytest scripts/test_proyectos.py -q`. Sintaxis del cliente: `node --check static/js/proyectos.js`.

## Actualización de vistas y reportes

Para publicar las escalas del Gantt, el alta completa y Reportes, copiar juntos `static/proyectos.html`, `static/css/proyectos.css`, `static/js/proyectos.js` y el nuevo `static/js/proyectos_reports.js`. Recargar los navegadores. Esta actualización de vistas no agrega tablas ni modifica el esquema; utiliza la API de Proyectos existente. Las dependencias entre tareas/proyectos continúan pendientes de confirmación.

La edición del inicio real en tareas madre agrega automáticamente la columna `inicio_real_manual` (predeterminada en 0). Desplegar juntos `routers/proyectos.py`, `static/js/proyectos.js` y `static/proyectos.html`, reiniciar VigIA y recargar el navegador. No se modifican en lote las fechas históricas existentes.

## Responsables de proyecto y tarea

El responsable del proyecto es el de su tarea raíz; cada tarea con padre conserva su responsable de ejecución. La API expone `proyecto_id`, `responsable_proyecto` y `responsable_tarea` como datos derivados; un proyecto raíz no inventa un ejecutor y devuelve `responsable_tarea=null`. No se agregan columnas ni se duplican asignaciones. Cambiar el líder del proyecto o mover una rama actualiza el contexto sin modificar responsables de sus tareas.

La grilla y Reportes muestran ambas columnas. Los filtros de responsable del proyecto y responsable de la tarea son independientes y se combinan. Elegir un responsable de tarea excluye las filas raíz (que no representan una tarea asignada); sus ancestros se conservan como contexto en la tabla jerárquica. En Indicadores, “Agrupar carga por” permite elegir el responsable del proyecto o de la tarea y actualiza el título del gráfico. Siempre se cuentan los registros filtrados, no una cantidad de proyectos implícita. El formulario etiqueta el responsable según se edite un proyecto o una tarea; en tareas muestra al responsable del proyecto como referencia.

Publicación: actualizar `routers/proyectos.py`, `static/proyectos.html`, `static/js/proyectos.js`, `static/js/proyectos_reports.js` y `static/css/proyectos.css`; reiniciar y recargar los navegadores. No hay migración de datos para esta distinción.

## Vínculo a Microsoft Planner

Campo opcional `planner_url` en el formulario de alta/edición. Guardar preferentemente el vínculo directo a la tarea de Planner que representa el proyecto de VigIA: un enlace sólo al tablero abre el plan, pero no identifica por sí mismo la tarea destino. Se admiten vínculos HTTPS de `planner.cloud.microsoft`, `tasks.office.com` y `planner.microsoft.com`, sin credenciales ni puertos alternativos.

La grilla muestra Abrir Planner en otra pestaña. Una subtarea sin vínculo propio usa el del proyecto raíz (`planner_url_proyecto`, derivado); puede tener su vínculo propio si luego se requiere una correspondencia más detallada. El vínculo se registra en el historial y se conserva si un cliente anterior edita otros campos sin enviarlo. Guardarlo no ejecuta sincronizaciones ni cambia Planner.

Desplegar `routers/proyectos.py`, `static/proyectos.html`, `static/js/proyectos.js` y `static/css/proyectos.css`, reiniciar VigIA y recargar los navegadores. El arranque agrega `planner_url TEXT NOT NULL DEFAULT ''` a `tareas`, conservando los datos. No reemplazar la base productiva por la local. Prueba de UI realizada sobre base temporal aislada.

### Vínculos copiados desde una tarea Premium

El formato `/ui/web/v1/premiumplan/{plan}/org/{org}/task/{tarea}?tid={tenant}` permite identificar automáticamente el plan compartido y la tarea concreta. El usuario usa Copiar vínculo a la tarea y lo pega en VigIA; no necesita ver ni copiar GUIDs por separado. El formulario confirma el ID reconocido y advierte cuando sólo se pegó el vínculo general al plan.

La API devuelve `planner_target` con `plan_id`, `task_id` y `tenant_id`, derivados del vínculo propio guardado. Los identificadores GUID se normalizan a minúsculas. El ID de tarea no se hereda de la madre: usar su enlace para navegar no vincula todas las subtareas al mismo registro de Planner. Guardar un vínculo no ejecuta ninguna sincronización. Esta extracción no necesita una nueva migración si ya existe `planner_url`.

Publicación del reconocimiento automático: `routers/proyectos.py`, `static/js/proyectos.js` y `static/proyectos.html`; reiniciar y recargar navegadores.

### Resumen del equipo
En Reportes > Indicadores se genera un texto coloquial con los filtros vigentes, agrupado por responsable del proyecto o de la tarea. Incluye situación actual, avances, pendientes, próximos cierres planificados, alertas de atraso y hasta dos comentarios del período por responsable. El período de novedades es independiente del filtro de fechas planificadas: semana actual, últimos 7/30 días o personalizado (hasta un año). Usa horario argentino; no atribuye trabajo a personas por el solo hecho de ser responsables. Consolida los niveles seleccionados sin duplicar ancestros y descendientes. El botón Copiar resumen incluye alternativa para HTTP sin Clipboard API.

Endpoint autenticado de solo lectura: POST /api/proyectos/resumen (tareas, desde, hasta, agrupar). No requiere tablas nuevas ni servicios externos. Para publicar esta mejora, actualizar routers/proyectos.py, utils/proyectos_resumen.py, static/proyectos.html, static/js/proyectos_summary.js, static/js/proyectos_reports.js y static/css/proyectos.css; reiniciar backend y recargar navegador. No reemplazar proyectos.db.

### Responsables compartidos de proyectos
El proyecto conserva un responsable principal y permite seleccionar hasta 30 corresponsables desde las cuentas activas de VigIA. Las subtareas mantienen un único responsable de ejecución. Los nombres históricos se conservan, y el editor permite vincular expresamente el principal con una cuenta; no se realizan emparejamientos ambiguos por nombre.

Persistencia en proyectos.db: columna tareas.responsable_usuario (username estable de la cuenta, opcional para registros históricos) y tabla proyecto_corresponsables(tarea_id, username, nombre). La base de autenticación se consulta mediante auth_db; no se altera. El nombre se conserva como instantánea para mantener trazabilidad. Inicialización idempotente del esquema, historial antes/después y control de versiones de tarea. Clientes antiguos que omiten los campos nuevos conservan las asignaciones. Un cambio de nombre principal desde un cliente antiguo desvincula una cuenta anterior para evitar asociaciones incorrectas.

GET /api/proyectos/usuarios requiere el permiso del módulo y devuelve solamente username, nombre y active de cuentas activas. El backend valida las cuentas; impide añadir inactivas o desconocidas, duplicar el principal entre corresponsables y asignar corresponsables en subtareas. Asignaciones existentes de usuarios inactivos pueden conservarse o retirarse.

Tabla, Gantt, búsqueda, filtros principales y multiselección de Reportes contemplan a todos los responsables. Los filtros identifican las cuentas por username; los registros históricos sin cuenta mantienen una identidad por nombre. Indicadores generales cuentan cada fila una vez; carga por responsable de proyecto muestra la misma fila para cada participante y lo aclara en su leyenda. El resumen agrupa al equipo conjunto: «Ana y Bruno están al frente de…». Doble clic en responsables de la fila del proyecto abre el editor completo.

Publicación: actualizar routers/proyectos.py, utils/proyectos_resumen.py, static/proyectos.html, static/js/proyectos_owners.js (nuevo), static/js/proyectos.js, static/js/proyectos_reports.js y static/css/proyectos.css. Reiniciar backend para migrar el esquema automáticamente sobre la base existente; recargar el navegador. No reemplazar proyectos.db ni vigia_auth.db. El ajuste fue desarrollado y probado con bases temporales, sin modificar asignaciones en producción.

### Filtro de proyectos activos
Check «Solo proyectos activos» en los controles compartidos de Tabla/Gantt y otro independiente en Reportes. Desmarcado inicialmente para conservar la vista completa. Evalúa el estado del proyecto raíz, excluyendo cerrado/cancelado (variantes de género); conserva todas las subtareas de un proyecto activo, incluidas las que ya finalizaron. Los KPI principales consideran los proyectos admitidos por este check. En Reportes afecta grilla, gráficos y resumen; Limpiar filtros lo desmarca. No agrega un estado Cancelado al modelo actual. Cambio de frontend: HTML, CSS, proyectos.js, proyectos_reports.js y proyectos_owners.js, con versiones de caché actualizadas. Verificado con base temporal: exclusión de proyecto cerrado y su rama, conservación de etapa cerrada dentro de proyecto activo, Gantt, Reportes y limpieza.

### Resumen breve del equipo
Se reemplazó la narración extensa por un párrafo corto por responsable/equipo: hasta tres proyectos activos con porcentaje, cantidad de tareas por iniciar y un único comentario operativo de hasta 160 caracteres. Se excluyen los comentarios que comienzan con «Importación inicial desde Planner», para no presentar metadatos u observaciones históricas como novedades. Los proyectos cerrados sólo aparecen si hubo una transición explícita a cerrado en el historial del período; las altas importadas al 100 % no cuentan como cierres del período. Próximos cierres: hasta tres en los siguientes 30 días, más cantidad adicional; atrasos: hasta tres nombres con fecha vencida cuando corresponda. Se evita repetir el nombre del proyecto al presentar sus hitos. Filtros, período, copia y detalle completo se conservan. Archivos de publicación: utils/proyectos_resumen.py, static/proyectos.html y static/js/proyectos_summary.js; reiniciar backend y recargar navegador. Pruebas aisladas: 22 aprobadas, más verificación visual de resumen y copia.

El informe paginado fue retirado por preferencia de uso. Se mantiene el resumen breve en texto en Reportes > Indicadores, con período, filtros y Copiar resumen.

### Resumen narrativo con formato
Se mantiene el resumen breve y se mejora su redacción: responsabilidades, proyectos adicionales, pendientes, novedades e hitos en frases completas, sin duplicar puntos después de citas. Responsables y porcentajes en negrita, comentarios en cursiva y títulos de hitos/atrasos subrayados. El endpoint /api/proyectos/resumen conserva texto plano y agrega html, generado con escape de todos los datos del usuario; no interpreta HTML de nombres o comentarios. El frontend muestra un bloque de lectura seleccionable en lugar de textarea. Copiar resumen intenta incluir HTML y texto plano (ClipboardItem en contextos seguros), con selección/copia compatible con HTTP y alternativa Ctrl+C. La aplicación de destino determina qué estilos conserva.

Publicación: routers/proyectos.py, utils/proyectos_resumen.py, static/proyectos.html, static/js/proyectos_summary.js, static/css/proyectos.css. Reiniciar backend y recargar navegador; sin cambios de esquema. Verificación visual y pruebas de correspondencia entre texto/HTML, escape de contenido de usuario y las reglas anteriores de filtros y período.

### Nombres y atribución natural en el resumen
Los nombres de proyectos y tareas se muestran en negrita, sin comillas angulares añadidas. Los comentarios se presentan como «Sobre [tarea], [nombre visible] comentó el DD/MM a las HH:MM: ...», usando el nombre de la cuenta en VigIA; si una cuenta histórica no está disponible, se conserva su usuario sin inventar una identidad. Para comentarios de otro año se incluye el año en la fecha. Se conservan horario argentino, formato enriquecido y versión de texto plano. Actualizar routers/proyectos.py y utils/proyectos_resumen.py y reiniciar backend; no hay cambios de esquema.

El resumen del equipo se organiza por responsable en tres bloques: Ahora (hasta tres tareas en curso), Lo próximo (hasta tres tareas con inicio o cierre planificado en los próximos siete días) y actividad reciente (últimos siete días por defecto, con período personalizable). La actividad informa aumentos de avance, cierres registrados y el último comentario operativo. Las altas y los comentarios de importación no acreditan trabajo realizado. Los porcentajes actuales y los próximos plazos siempre reflejan la situación actual, aunque se consulte otro período de actividad. Se mantienen la grilla y los indicadores existentes.

### Eliminación de subtareas

La grilla ofrece Eliminar únicamente en tareas con madre. La confirmación informa si se quitará toda una rama, incluyendo descendientes ocultos por filtros. DELETE /api/proyectos/{id} requiere la versión de la tarea e incluir_subtareas=true para ramas; conserva los permisos del módulo y rechaza conflictos concurrentes. La eliminación es lógica (tareas.deleted_at), mantiene comentarios, horas e historial y deja de incluir los registros eliminados en tabla, Gantt, indicadores y resúmenes. El historial de la madre conserva el evento de eliminación. Al quitar la última subtarea, la madre vuelve a pendiente con avance cero, conservando su plazo y un inicio real manual si existía. No elimina ni modifica tareas en Planner. La columna se agrega automáticamente al inicializar el backend; publicar routers/proyectos.py, static/js/proyectos.js y static/proyectos.html y reiniciar el servicio.

El resumen agrupa las tareas de un mismo proyecto dentro de cada bloque (Ahora, Lo próximo y actividad reciente). El proyecto se nombra una vez y las subtareas se enumeran a continuación. Los cierres se consolidan en un conteo por proyecto y sólo cuentan tareas finales, evitando duplicar madres e hijas cerradas en la misma operación.
