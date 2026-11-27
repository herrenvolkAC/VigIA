"""Importar la planilla de agencia en la base independiente de Nómina."""

import argparse
import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

from dotenv import load_dotenv
from openpyxl import load_workbook

load_dotenv(override=True)

from db.nomina_agencia import NOMINA_DB_PATH


def text(value):
    return str(value).strip() if value is not None else ""


def iso_date(value):
    return value.isoformat()[:10] if isinstance(value, date) else None


def import_workbook(path: Path):
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        headers = next(workbook["ACTIVOS"].iter_rows(min_row=2, max_row=2, max_col=23, values_only=True))
        expected = {0: "LEGAJO AGENCIA", 2: "NOMBRE DEL EMPLEADO O CANDIDATO", 5: "RAZÓN SOCIAL", 8: "FECHA DE INGRESO", 12: "6 MESES", 13: "EFECT", 14: "BAJA"}
        if any(text(headers[index]).upper() != label for index, label in expected.items()):
            raise ValueError("Los encabezados de ACTIVOS no coinciden con el formato esperado.")

        source_rows = []
        roster = []
        for sheet, start, columns in (("ACTIVOS", 1, 76), ("SEGUIMIENTO", 1, 31), ("DOTACION", 1, 11)):
            for number, values in enumerate(workbook[sheet].iter_rows(min_row=start, max_col=columns, values_only=True), start):
                if all(value is None for value in values):
                    continue
                source_rows.append((sheet, number, json.dumps(values, default=str, ensure_ascii=False)))
                if sheet != "ACTIVOS" or number < 3 or not text(values[0]) or not text(values[2]):
                    continue

                badge, new_badge, name, _, _, employer, unit, description, start_date = values[:9]
                expiry, continuity, exit_value = values[12:15]
                continuity = text(continuity).capitalize()
                exit_date = iso_date(exit_value)
                status = "Baja" if exit_date or continuity == "Efectivizado" else "A verificar"
                agency = {"RANSTAND ARGENTINA SA": "Randstad"}.get(text(employer).upper(), text(employer))
                roster.append((
                    number, text(badge), text(new_badge), text(name), agency, text(employer),
                    text(unit), text(description), iso_date(start_date), iso_date(expiry),
                    status, continuity, exit_date,
                ))
    finally:
        workbook.close()

    if not roster:
        raise ValueError("La planilla no contiene filas identificables en ACTIVOS.")
    NOMINA_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(NOMINA_DB_PATH)) as db, db:
        tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if tables - {"origen", "nomina_importada", "vinculos_operativos", "historial_nomina"}:
            raise ValueError("La base de destino contiene tablas ajenas a Nómina de Agencia.")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS origen (
                hoja TEXT NOT NULL, fila INTEGER NOT NULL, celdas TEXT NOT NULL,
                PRIMARY KEY (hoja, fila)
            );
            CREATE TABLE IF NOT EXISTS nomina_importada (
                fila INTEGER PRIMARY KEY, legajo TEXT, legajo_logisu TEXT, nombre TEXT,
                agencia TEXT, razon_social TEXT, uo TEXT, descripcion_uo TEXT,
                ingreso TEXT, hito_seis_meses TEXT, estado TEXT, continuidad TEXT, baja TEXT
            );
        """)
        db.execute("DELETE FROM origen")
        db.execute("DELETE FROM nomina_importada")
        db.executemany("INSERT INTO origen VALUES (?, ?, ?)", source_rows)
        db.executemany("INSERT INTO nomina_importada VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", roster)
    print(f"{len(roster)} filas de nómina y {len(source_rows)} filas de origen importadas.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archivo", type=Path)
    import_workbook(parser.parse_args().archivo)
