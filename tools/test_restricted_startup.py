"""Mocked startup checks; not a PostgreSQL integration test."""
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
TMP = tempfile.TemporaryDirectory(prefix="vtn-startup-test-")
for key in ("VTN_DATABASE_URL", "SUPABASE_DB_URL", "DATABASE_URL"):
    os.environ[key] = ""
os.environ["VTN_ENV"] = "local"
os.environ["VTN_DATABASE_REQUIRED"] = "0"
os.environ["VTN_DB_PATH"] = str(Path(TMP.name) / "records.db")
os.environ["VTN_RECORDS_DIR"] = str(Path(TMP.name) / "records")

import server
import lab_api

def check_managed(module, init, tables):
    conn = MagicMock()
    with (patch.object(module, "bootstrap_problem", return_value=None),
          patch.object(module, "postgres_schema_is_managed", return_value=True),
          patch.object(module, "_connect", return_value=conn)):
        init()
    assert conn.execute.call_args_list == [call(f"SELECT 1 FROM {table} LIMIT 0") for table in tables]
    conn.executescript.assert_not_called()
    conn.close.assert_called_once()

def check_refused(module, init):
    with (patch.object(module, "bootstrap_problem", return_value="unsafe"),
          patch.object(module, "_connect") as connect):
        try:
            init()
        except RuntimeError as exc:
            assert str(exc) == "unsafe"
        else:
            raise AssertionError("unsafe bootstrap was accepted")
        connect.assert_not_called()

def check_missing(module, init):
    conn = MagicMock()
    conn.execute.side_effect = RuntimeError("missing schema")
    with (patch.object(module, "bootstrap_problem", return_value=None),
          patch.object(module, "postgres_schema_is_managed", return_value=True),
          patch.object(module, "_connect", return_value=conn)):
        try:
            init()
        except RuntimeError as exc:
            assert str(exc) == "missing schema"
        else:
            raise AssertionError("missing schema was accepted")
    conn.close.assert_called_once()

import storage
with (patch.object(storage, "DATABASE_URL", "postgresql://example.invalid/db"),
      patch.object(storage, "STAGING", True),
      patch.object(storage, "POSTGRES_BOOTSTRAP", True)):
    assert storage.bootstrap_problem()
with (patch.object(storage, "DATABASE_URL", "postgresql://example.invalid/db"),
      patch.object(storage, "STAGING", True),
      patch.object(storage, "POSTGRES_BOOTSTRAP", False)):
    assert storage.bootstrap_problem() is None
    assert storage.postgres_schema_is_managed()

check_managed(server, server._init_storage, server.RLS_TABLES)
check_managed(lab_api, lab_api._init, ("card_selections", "metadata_reviews", "questions"))
for module, init in ((server, server._init_storage), (lab_api, lab_api._init)):
    check_refused(module, init)
    check_missing(module, init)
TMP.cleanup()
print("PASS: mocked managed startup, refusal and missing-schema checks")
