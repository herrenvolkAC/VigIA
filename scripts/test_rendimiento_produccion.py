"""Run: python -m unittest scripts.test_rendimiento_produccion"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite
from fastapi import HTTPException

from db import rendimiento_historico as db
from routers import rendimiento_online as router


class ProductionTests(unittest.IsolatedAsyncioTestCase):
    async def test_range_validation_and_leap_year(self):
        with patch.object(router, 'get_production', new_callable=AsyncMock) as query:
            await router.get_produccion('2024-02-01', '2024-02-29')
            query.assert_awaited_once_with(fecha_desde='2024-02-01', fecha_hasta='2024-02-29')
            await router.get_produccion('2026-09-01', '2026-10-31')
            await router.get_produccion('2026-12-15', '2027-02-14')
            await router.get_produccion('2026-09-01', '2026-09-01')
            for start, end in [('2026-09-01', '2026-11-01'), ('2026-09-02', '2026-09-01'), ('2026-02-30', '2026-03-01'), ('invalid', ''), ('2026-9-01', '2026-09-30')]:
                with self.assertRaises(HTTPException):
                    await router.get_produccion(start, end)

    async def test_totals_exclude_failed_runs_and_report_missing_days(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(db, 'REND_HIST_DB_PATH', Path(directory) / 'test.db'):
                await db.init_rendimiento_historico_db()
                async with aiosqlite.connect(db.REND_HIST_DB_PATH) as conn:
                    for day, status in [('2026-09-01', 'success'), ('2026-09-02', 'success'), ('2026-09-03', 'error')]:
                        await conn.execute('''INSERT INTO rend_hist_runs
                            (operacion, dia_logistico, fecha_desde, fecha_hasta, status, started_at)
                            VALUES ('PICKING', ?, ?, ?, ?, ?)''', (day, day, day, status, day))
                    await conn.executemany('''INSERT INTO rend_hist_legajo_sector
                        (run_id, operacion, dia_logistico, division, sector, legajo, bultos)
                        VALUES (?, 'PICKING', ?, ?, ?, ?, ?)''', [
                            (1, '2026-09-01', 'NOA', 'TV', '1', 10),
                            (1, '2026-09-01', 'NOA', 'TV', '2', 20),
                            (1, '2026-09-01', 'NOA', 'AM', '1', 50),
                            (3, '2026-09-03', 'NOA', 'TV', '1', 999),
                        ])
                    await conn.commit()
                result = await db.get_production(fecha_desde='2026-09-01', fecha_hasta='2026-09-30')
                tv = [row for row in result['detalle'] if row['sector'] == 'TV']
                self.assertEqual(sum(row['bultos'] for row in tv), 30)
                self.assertEqual(sum(row['bultos'] for row in result['detalle']), 80)
                self.assertEqual(result['dias_cargados'], ['2026-09-01', '2026-09-02'])
                self.assertEqual(len(result['dias_faltantes']), 28)
                empty = await db.get_production(fecha_desde='2026-10-01', fecha_hasta='2026-10-31')
                self.assertEqual(empty['detalle'], [])
                self.assertEqual(len(empty['dias_faltantes']), 31)
