# Producción con Oracle directo

Fecha: 04/11/2026.

En `rendimiento-online.html`, la solapa Producción consulta directamente Oracle en todos los ambientes, incluido el productivo. Se eliminó el selector de origen después de validar la prueba en DESA. El selector de operación conserva Picking y Clark · Surtido P.C. Las otras solapas conservan sus fuentes existentes.

## Uso

1. Actualizar el servidor, reiniciar el servicio con el código actualizado y recargar la página.
2. Entrar en Producción y elegir Picking o Clark · Surtido P.C, inicio y fin.
3. Pulsar Consultar. La pantalla informa duración, fecha de consulta y reutilización del resultado.
4. Los filtros de división y sector se aplican sobre la misma respuesta, sin nuevas consultas a Oracle.

## KPIs de producción

Desde el 12/11/2026, la respuesta cargada alimenta dos vistas dentro de Producción: **KPIs de producción** y **Detalle diario**. Cambiar de vista, división o sector no realiza consultas adicionales.

Los KPIs muestran total, promedio por día con producción, mayor producción diaria con su fecha y cantidad de días con producción. El promedio divide el total por los días cuyo total es mayor que cero. Si hay empate en el máximo se informa la primera fecha y la cantidad de días empatados. Sin producción, promedio y máximo muestran un guion.

Los gráficos muestran volumen diario, acumulado desde el inicio del rango y participación de cada sector (distinguido por división) sobre el total filtrado. Los días consultados sin movimientos conservan el valor cero. Las unidades corresponden a la operación seleccionada. Se conserva el detalle diario para consultar los valores exactos.

El rango admite como máximo un mes calendario desde el inicio, con ambas fechas incluidas: por ejemplo, 01/09–30/09 o 15/12–14/01. La consulta es manual, sin refresco automático.

## Fuente y límites

- `PV_DIA_LABORAL.FECHA` determina el día operativo.
- Se suma `PRODUCCION_REAL` de `PV_ETAPA_CAB` y `PV_ETAPA_CAB_HIST`, agrupando en Oracle por día, división y sector.
- Ante coincidencia de ID de etapa y día laboral entre ambos orígenes, se prioriza CAB para evitar duplicación.
- Picking toma las funciones del grupo Picking, como el histórico existente; Clark · Surtido P.C toma únicamente `RF-09`.
- No se excluyen etapas por falta de duración. Esta consulta mide volumen, no productividad por hora.
- Se omiten los cruces con detalles y RRHH; las divisiones se normalizan con el mapeo de sectores existente y, como alternativa, el ID de división.
- La unidad de Clark se muestra como “unidades registradas” hasta validar su equivalencia operativa; no se suma con bultos de Picking.
- Un resultado exitoso sin movimientos para un día se presenta en cero. Si falla Oracle se informa un error; no se reemplaza con datos locales.
- Caché de cinco minutos por rango y operación, con hasta 24 entradas por proceso. Una consulta nueva simultánea recibe 429 mientras hay otra en curso. En varios workers, el control y la caché son independientes.
- Límite de ejecución: 90 segundos. No se crean tablas ni índices en Oracle ni se recarga la base histórica local.

## Mediciones reales

Período: 01/09/2026–30/09/2026. Consulta con todos los sectores, sin cargar el detalle de movimientos en el navegador.

| Operación | Tiempo de Oracle y transporte | Filas agregadas | Producción LB | Etapas LB |
|---|---:|---:|---:|---:|
| Clark · Surtido P.C | 41,170 s | 611 | 2.042 unidades registradas | 2.055 |
| Picking | 48,758 s | 921 | 0 bultos | 5 |

La repetición de cada consulta usó la caché y no volvió a Oracle. La prueba inicial de un día de Clark tardó 4,050 s y devolvió 83 unidades registradas para LB.

La versión inicial mensual de Picking agotó 90 segundos. La consulta final usa los índices existentes por día laboral, agrupa cada origen antes de combinarlo y evita ordenar todo el detalle mensual para deduplicar.

Estas mediciones son de duración de respuesta en consultas individuales, no una medición de CPU, disco o concurrencia del servidor Oracle. Tras la validación de uso por el usuario, se habilitó Oracle directo para el ambiente productivo manteniendo el máximo mensual, la caché y el límite de ejecución.

Verificación posterior a la habilitación: con `VIGIA_APP_ENV=production`, el endpoint respondió HTTP 200 para Clark del 01/09/2026, con 83 unidades registradas de LB, en 3,342 s.

Resultados finales resumidos en `outputs/prueba_produccion_oracle_desa.json`.

## Verificación

```powershell
.\venv\Scripts\python.exe -m unittest scripts.test_rendimiento_produccion scripts.test_rendimiento_produccion_oracle
node scripts/test_rendimiento_produccion_oracle.cjs
node scripts/test_rendimiento_produccion_kpis.cjs
```

Las verificaciones cubren fechas y máximo mensual, disponibilidad en ambiente productivo, caché separada por operación, bloqueo de concurrencia, error sin fallback local, selección explícita del SQL JDBC, normalización de LB y controles de la pantalla sin selector de origen.
