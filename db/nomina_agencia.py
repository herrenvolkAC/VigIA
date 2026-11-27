from db.paths import ROOT_DIR, resolve_db_path

NOMINA_DB_PATH = resolve_db_path("VIGIA_NOMINA_AGENCIA_DB_PATH", "nomina_agencia.db", ROOT_DIR).resolve()
OPERATIVE_DB_PATH = resolve_db_path("VIGIA_OPERATIVA_DB_PATH", "vigia.db", ROOT_DIR).resolve()
if NOMINA_DB_PATH == OPERATIVE_DB_PATH:
    raise RuntimeError("La base de Nómina de Agencia debe ser independiente de vigia.db.")
