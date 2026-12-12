"""Publish a repository's drafts and private staged media as one batch."""
import sqlite3
from contextlib import contextmanager

import pytest

from backend.db import connect
from backend.schemas import RepositoryIngestRequest
from backend.services import repository_ingest
from backend.services.import_drafts import ImportDraftRepository
from backend.services.repository_ingest import ingest_repository_to_drafts
from test_import_archive_media import image_bytes


@pytest.mark.parametrize("failure", ["second_insert", "commit"])
def test_repository_db_failure_leaves_no_partial_batch(tmp_path, failure):
    source, library = tmp_path / "source", tmp_path / "library"
    source.mkdir()
    sections = ["# Examples"]
    for color in ["red", "blue", "green"]:
        (source / f"{color}.png").write_bytes(image_bytes(color))
        sections.append(f"## {color}\n![image]({color}.png)\n```text\nPaint {color}\n```")
    (source / "cards.md").write_text("\n\n".join(sections), encoding="utf-8")
    request = RepositoryIngestRequest(path=str(source))
    repo = ImportDraftRepository(library)
    existing = library / "import-staging" / "kept.png"
    existing.parent.mkdir(exist_ok=True)
    existing.write_bytes(image_bytes("red"))
    with connect(library) as db:
        if failure == "second_insert":
            db.execute("""CREATE TRIGGER fail_batch BEFORE INSERT ON import_drafts WHEN NEW.title='blue'
                        BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")
        else:
            db.execute("""CREATE TABLE blocker(id TEXT REFERENCES import_drafts(id)
                        DEFERRABLE INITIALLY DEFERRED)""")
            db.execute("""CREATE TRIGGER fail_batch AFTER INSERT ON import_drafts
                        BEGIN INSERT INTO blocker VALUES ('missing'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        ingest_repository_to_drafts(request, library)
    assert repo.list_drafts().total == 0
    assert list(existing.parent.iterdir()) == [existing]
    assert existing.read_bytes() == image_bytes("red")
    with connect(library) as db:
        db.execute("DROP TRIGGER fail_batch")
    batch = ingest_repository_to_drafts(request, library)
    assert repo.list_drafts().total == batch.draft_count == 3
    assert len(list(existing.parent.rglob("*.png"))) == 4
    for draft in batch.drafts:
        assert (library / draft.media[0].staged_path).read_bytes() == image_bytes(draft.title)


@pytest.mark.parametrize("fault", ["lost_acknowledgement", "new_file", "changed_bytes"])
def test_repository_cleanup_never_removes_a_claimed_or_changed_batch(tmp_path, monkeypatch, fault):
    source, library = tmp_path / "source", tmp_path / "library"
    source.mkdir()
    (source / "card.png").write_bytes(image_bytes("blue"))
    (source / "card.md").write_text("# Card\n![image](card.png)\n```text\nExample\n```", encoding="utf-8")
    repo = ImportDraftRepository(library)

    @contextmanager
    def uncertain_commit(path):
        with connect(path) as db:
            def commit():
                if fault == "lost_acknowledgement":
                    type(db).commit(db)
                else:
                    directory = next((library / "import-staging").iterdir())
                    if fault == "new_file":
                        (directory / "unrelated.png").write_bytes(image_bytes("green"))
                    else:
                        next(directory.iterdir()).write_bytes(image_bytes("blue")[::-1])
                raise sqlite3.OperationalError("interrupted")

            db.commit = commit
            yield db

    monkeypatch.setattr(repository_ingest, "connect", uncertain_commit)
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        ingest_repository_to_drafts(RepositoryIngestRequest(path=str(source)), library)
    if fault == "lost_acknowledgement":
        draft, = repo.list_drafts().drafts
        assert (library / draft.media[0].staged_path).read_bytes() == image_bytes("blue")
    elif fault == "changed_bytes":
        assert repo.list_drafts().total == 0
        preserved, = (library / "import-staging").rglob("*.png")
        assert preserved.read_bytes() == image_bytes("blue")[::-1]
    else:
        assert repo.list_drafts().total == 0
        preserved, = (library / "import-staging").rglob("unrelated.png")
        assert preserved.read_bytes() == image_bytes("green")
