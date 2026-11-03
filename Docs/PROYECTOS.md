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
