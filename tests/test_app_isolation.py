"""Collection must be safe even when the shell points at a pre-upgrade library."""

import os
from pathlib import Path
import subprocess
import sys

from backend import db


def test_import_and_collection_leave_inherited_library_untouched(tmp_path, monkeypatch):
    library = tmp_path / "older"
    with monkeypatch.context() as patch:
        patch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:-1])
        db.init_db(library)
    original = db.get_db_path(library).read_bytes()
    env = dict(os.environ, IMAGE_PROMPT_LIBRARY_PATH=str(library), PYTHONDONTWRITEBYTECODE="1")
    for key in ("AUTH", "GROK_AUTH", "CONFIG", "CAPTURE_CLIENTS", "CAPTURE_ORGANIZER_CONFIG", "OPENAI_COMPATIBLE_CONFIG"):
        env[f"IMAGE_PROMPT_LIBRARY_{key}_PATH"] = str(tmp_path / f"{key}.json")

    def run(*args):
        subprocess.run([sys.executable, *args], check=True, env=env, cwd=Path(__file__).resolve().parents[1])

    run("-c", "from backend.main import create_app")
    assert db.get_db_path(library).read_bytes() == original
    run("-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "tests/test_api_connection_drafts.py")
    assert db.get_db_path(library).read_bytes() == original

    # Uvicorn's actual lookup must still initialize the selected library once.
    run("-c", "from uvicorn.importer import import_from_string as load; "
        "app = load('backend.main:app'); assert app is load('backend.main:app')")
    with db.connect(library) as conn:
        assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == len(db.MIGRATIONS)
