import sqlite3
from pathlib import Path
from .config import resolve_library_path

MIGRATIONS = ["001_initial.sql", "002_image_roles.sql", "003_image_role_check.sql", "004_prompt_provenance.sql", "005_cluster_names.sql", "006_import_drafts.sql", "007_generation_jobs.sql", "008_generation_job_cancelled_at.sql", "009_generation_sets.sql", "010_generation_jobs_source_created.sql", "011_image_generation_provenance.sql", "012_capture_requests.sql", "013_capture_organizer.sql", "014_agent_workspaces.sql", "015_generation_reaccept.sql", "016_gallery_title_jobs.sql", "017_library_trash.sql", "018_agent_frozen_sources.sql", "019_agent_editing_tasks.sql", "020_generation_submissions.sql", "021_agent_request_marker.sql", "022_agent_request_snapshot.sql"]
# Generation, Agent and capture workers write concurrently with request handlers.
# Wait for a short writer instead of failing a paid result with "database is locked".
BUSY_TIMEOUT_SECONDS = 15

def get_db_path(library_path=None) -> Path:
    return resolve_library_path(library_path) / "db.sqlite"

class _ClosingConnection(sqlite3.Connection):
    """Keep the DB-API connection interface and close the outer transaction scope.

    sqlite3's context manager commits/rolls back, but does not close. Raw users
    still own close(); contextlib.closing() and explicit transactions stay valid.
    Nested scopes retain SQLite's transaction semantics, not savepoint semantics.
    """

    def __enter__(self):
        result = super().__enter__()
        self._scope_depth = getattr(self, "_scope_depth", 0) + 1
        return result

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self._scope_depth -= 1
            if self._scope_depth == 0:
                self.close()


def connect(library_path=None) -> sqlite3.Connection:
    conn = sqlite3.connect(get_db_path(library_path), timeout=BUSY_TIMEOUT_SECONDS,
                           factory=_ClosingConnection)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
    except BaseException:
        conn.close()
        raise
    return conn

def init_db(library_path=None) -> Path:
    library = resolve_library_path(library_path)
    db_path = library / "db.sqlite"
    with connect(library) as conn:
        # WAL is persistent in the database file. Readers no longer block the
        # single writer, and backups already use the SQLite online backup API.
        # If another connection prevents the switch, the next startup retries.
        if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                pass
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
        done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        for migration in MIGRATIONS:
            if migration not in done:
                sql = (Path(__file__).parent / "migrations" / migration).read_text(encoding="utf-8")
                migration_literal = conn.execute("SELECT quote(?)", (migration,)).fetchone()[0]
                # Keep the migration and its ledger row in the same explicit
                # transaction. sqlite quote() makes the controlled filename a
                # safe SQL literal without maintaining a custom script parser.
                try:
                    conn.executescript(
                        "BEGIN;\n"
                        f"{sql}\n"
                        "INSERT INTO schema_migrations(version, applied_at) VALUES ("
                        f"{migration_literal}, datetime('now'));\n"
                        "COMMIT;"
                    )
                except Exception:
                    conn.rollback()
                    raise
        conn.commit()
    return db_path
