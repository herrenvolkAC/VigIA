"""Run: python -m unittest scripts.test_rendimiento_produccion_oracle"""
import asyncio
import os
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from routers import rendimiento_produccion_oracle as oracle
from routers import rendimiento_online as router
from routers import productividad_analisis as productive_db


class OracleProductionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        oracle._cache.clear()
        self.env = patch.dict(os.environ, {"VIGIA_APP_ENV": "desa"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_one_month_validation(self):
        for start, end in [("2026-09-01", "2026-09-30"), ("2024-02-01", "2024-02-29"), ("2026-12-15", "2027-01-14"), ("2026-11-04", "2026-11-04")]:
            oracle.validate_range(start, end)
        for start, end in [("2026-09-01", "2026-10-01"), ("2026-09-02", "2026-09-01"), ("2026-02-30", "2026-03-01"), ("2026-9-01", "2026-09-30"), ("", "")]:
            with self.assertRaises(HTTPException):
                oracle.validate_range(start, end)

    async def test_production_environment_queries_oracle(self):
        with patch.dict(os.environ, {"VIGIA_APP_ENV": "production"}), patch.object(oracle, "_query_productive_db_sql", return_value=[]) as query:
            result = await router.get_produccion_oracle("2026-09-01", "2026-09-30", "CLARK_SPC")
            self.assertEqual(result["source"], "oracle_direct")
            self.assertEqual(result["dias_consultados"][0], "2026-09-01")
            self.assertEqual(result["detalle"], [])
            query.assert_called_once()

    async def test_invalid_requests_do_not_reach_oracle(self):
        with patch.object(oracle, "_query_productive_db_sql") as query:
            for end, operation in [("2026-10-01", "PICKING"), ("2026-09-30", "arbitrary SQL")]:
                with self.assertRaises(HTTPException):
                    await oracle.query_production("2026-09-01", end, operation)
            query.assert_not_called()

    def test_explicit_jdbc_dispatch_preserves_sql(self):
        with patch.dict(os.environ, {"PRODUCTIVE_DB_USE_JDBC": "1", "PRODUCTIVE_DB_LOCAL_ONLY": "0"}), patch.object(productive_db, "_query_productive_db_via_jdbc", return_value=[]) as jdbc:
            sql = oracle.production_sql("CLARK_SPC")
            productive_db._query_productive_db_sql(sql, fecha_desde="2026-09-01", fecha_hasta="2026-09-30", raw_sql=True, timeout_seconds=90)
            self.assertEqual(jdbc.call_args.args[0], sql)
            self.assertTrue(jdbc.call_args.kwargs["raw_sql"])
            self.assertEqual(jdbc.call_args.kwargs["timeout_seconds"], 90)

    async def test_aggregation_response_and_cache_by_operation(self):
        rows = [{"FECHA": 20260901, "DIVISION_ID": 6, "SECTOR": "LB", "CANTIDAD": 83, "ETAPAS": 83}]
        with patch.object(oracle, "_query_productive_db_sql", return_value=rows) as query:
            first = await router.get_produccion_oracle("2026-09-01", "2026-09-30", "CLARK_SPC")
            self.assertEqual(first["detalle"], [{"fecha": "2026-09-01", "division": "NOA", "sector": "LB", "cantidad": 83.0, "etapas": 83}])
            self.assertNotIn("dias_cargados", first)
            self.assertEqual(len(first["dias_consultados"]), 30)
            self.assertFalse(first["cache_hit"])
            self.assertNotIn("rows", first)
            second = await router.get_produccion_oracle("2026-09-01", "2026-09-30", "CLARK_SPC")
            self.assertTrue(second["cache_hit"])
            query.assert_called_once()
            self.assertTrue(query.call_args.kwargs["raw_sql"])
            self.assertEqual(query.call_args.kwargs["timeout_seconds"], 90)
            self.assertIn("RF-09", query.call_args.args[0])
            self.assertNotIn("PV_ETAPA_DET", query.call_args.args[0])
            await oracle.query_production("2026-09-01", "2026-09-30", "PICKING")
            self.assertEqual(query.call_count, 2)
            # No se filtran etapas sin tiempo: esta consulta mide volumen.
            self.assertNotIn("FYHFIN", query.call_args.args[0])

    async def test_failed_query_has_no_local_fallback_or_success_cache(self):
        with patch.object(oracle, "_query_productive_db_sql", side_effect=TimeoutError):
            with self.assertRaises(HTTPException) as error:
                await oracle.query_production("2026-09-01", "2026-09-30", "PICKING")
            self.assertEqual(error.exception.status_code, 503)
            self.assertEqual(oracle._cache, {})

    async def test_concurrent_request_is_rejected(self):
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def delayed(*args, **kwargs):
            entered.set()
            await finish.wait()
            return []

        with patch.object(oracle.asyncio, "to_thread", side_effect=delayed):
            task = asyncio.create_task(oracle.query_production("2026-09-01", "2026-09-30", "PICKING"))
            await entered.wait()
            try:
                with self.assertRaises(HTTPException) as error:
                    await oracle.query_production("2026-09-01", "2026-09-30", "CLARK_SPC")
                self.assertEqual(error.exception.status_code, 429)
            finally:
                finish.set()
                await task
