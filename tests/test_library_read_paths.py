import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import repositories
from backend.db import connect
from backend.repositories import ItemRepository, StoredImageInput
from backend.routers.items import router
from backend.schemas import ItemBatchRequest, ItemCreate, PromptIn


def test_item_pages_bound_sqlite_limits_and_keep_count_only_requests(tmp_path):
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.state.library_path = tmp_path / "library"
    repo = ItemRepository(app.state.library_path)
    repo.create_item(ItemCreate(title="One"))
    client = TestClient(app)
    for params in ({"limit": -1}, {"offset": -1}, {"offset": 2**63}):
        assert client.get("/api/items", params=params).status_code == 422
    assert client.get("/api/items", params={"limit": 0}).json() == {
        "items": [], "total": 1, "limit": 0, "offset": 0,
    }
    assert client.get("/api/items", params={"limit": 1001, "offset": 2**63 - 1}).json() == {
        "items": [], "total": 1, "limit": 1000, "offset": 2**63 - 1,
    }


def test_item_choices_match_visible_library_order_without_prompt_or_media(tmp_path):
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.state.library_path = tmp_path / "library"
    repo = ItemRepository(app.state.library_path)
    items = [repo.create_item(ItemCreate(title=name, prompts=[PromptIn(text="Private")]))
             for name in ("One", "Two", "Three", "Archive", "Trash")]
    repo.batch_items(ItemBatchRequest(action="archive", item_ids=[items[3].id]))
    repo.delete_item(items[4].id)
    with connect(app.state.library_path) as conn:
        conn.execute("UPDATE items SET updated_at='2026-01-01'")
    client = TestClient(app)
    expected = [{"id": row["id"], "title": row["title"]} for row in client.get("/api/items").json()["items"]]
    assert len(expected) == 3
    for offset in (0, 2, 4):
        page = client.get("/api/item-choices", params={"limit": 2, "offset": offset})
        assert page.status_code == 200
        data = page.json()
        assert data["items"] == expected[offset:offset + 2] and data["total"] == 3
        assert set(data) == {"items", "total", "previous", "through"}
        if offset:
            assert data["previous"] == through
        through = data["through"]
    first = client.get("/api/item-choices?limit=2").json()
    repo.set_archived(expected[0]["id"])
    repo.set_archived(items[3].id, False)
    last = client.get("/api/item-choices?limit=2&offset=2").json()
    assert last["total"] == first["total"] and last["items"] == expected[2:]
    assert last["previous"] != first["through"]
    for params in ({"limit": 0}, {"limit": 1001}, {"offset": -1}, {"offset": 2**63}):
        assert client.get("/api/item-choices", params=params).status_code == 422


def test_batch_flags_skip_full_edits_and_keep_order_errors_and_search(tmp_path, monkeypatch):
    repo = ItemRepository(tmp_path / "library")
    a, b, deleted = [repo.create_item(ItemCreate(title=name, tags=["ink"], prompts=[PromptIn(text="paper boat")]))
                     for name in ("One", "Two", "Trash")]
    repo.delete_item(deleted.id)
    statements = []

    def traced_connect(library):
        conn = connect(library)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(repositories, "connect", traced_connect)
    for action in ("favorite", "favorite", "archive", "unarchive", "unfavorite"):
        statements.clear()
        result = repo.batch_items(ItemBatchRequest(action=action, item_ids=[b.id, "missing", a.id, deleted.id, a.id]))
        assert result.item_ids == [b.id, a.id, a.id]
        assert (result.requested, result.changed, result.failed, result.skipped) == (5, 3, 2, 0)
        assert result.errors == {"missing": "Item not found", deleted.id: "Item not found"}
        assert sum(sql.startswith("BEGIN") for sql in statements) == 1
        assert not any("item_search" in sql or "prompts" in sql for sql in statements)
        assert repo.list_items(q="boat tag:ink", archived=action == "archive").total == 2
    assert repo.get_item(a.id).prompts == a.prompts
    assert not repo.get_item(deleted.id, include_trashed=True).favorite


def test_interrupted_flag_batch_does_not_commit_a_hidden_partial_update(tmp_path):
    repo = ItemRepository(tmp_path / "library")
    ids = [repo.create_item(ItemCreate(title=name)).id for name in ("First", "Second")]
    with connect(repo.library_path) as conn:
        conn.execute("""CREATE TRIGGER fail_second BEFORE UPDATE OF archived ON items
                        WHEN OLD.title='Second' BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        repo.batch_items(ItemBatchRequest(action="archive", item_ids=ids))
    assert repo.list_items().total == 2


def test_count_only_uses_one_read_and_preserves_filtered_totals(tmp_path, monkeypatch):
    repo = ItemRepository(tmp_path / "library")
    repo.create_item(ItemCreate(title="One", cluster_name="Study", favorite=True, tags=["ink"]))
    repo.create_item(ItemCreate(title="Two"))
    repo.create_item(ItemCreate(title="Archived", archived=True))
    repo.delete_item(repo.create_item(ItemCreate(title="Deleted")).id)
    reads = []

    def traced_connect(library):
        conn = connect(library)
        conn.set_trace_callback(reads.append)
        return conn

    monkeypatch.setattr(repositories, "connect", traced_connect)
    for filters in ({}, {"q": "collection:Study"}, {"cluster": "Study", "tag": "ink"},
                    {"favorite": True}, {"archived": True}, {"trashed": True}):
        page = repo.list_items(**filters)
        reads.clear()
        count = repo.list_items(limit=0, offset=10, **filters)
        assert count.total == len(page.items) > 0
        assert count.items == [] and count.offset == 10 and count.limit == 0
        assert len([sql for sql in reads if sql.lstrip().upper().startswith(("SELECT", "WITH"))]) == 1


def test_keyword_search_keeps_substrings_and_fts_without_multiplying_relations(tmp_path, monkeypatch):
    repo = ItemRepository(tmp_path / "library")
    indexed = repo.create_item(ItemCreate(title="A", source_name="OnlyIndexed"))
    fallback = repo.create_item(ItemCreate(
        title="B", favorite=True, cluster_name="StudyRoom", notes="NotesText",
        tags=[f"Topic{n}" for n in range(12)],
        prompts=[PromptIn(text=f"山水画里的飞鸟{n}", language=f"example-{n}") for n in range(8)],
    ))
    with connect(repo.library_path) as conn:
        conn.execute("DELETE FROM item_search WHERE item_id=?", (fallback.id,))

    assert [x.id for x in repo.list_items(q="OnlyInd").items] == [indexed.id]
    for query in ("画里的", "opic7", "udyR", "tesT", "tag:opic7 tag:opic8 fav:true 画里的"):
        page = repo.list_items(q=query, cluster="StudyRoom", tag="Topic7")
        assert page.total == 1 and page.items[0].id == fallback.id
    assert repo.list_items(q="画里的", offset=1).total == 1
    assert repo.list_items(q="画里的", limit=0).total == 1
    assert repo.list_items(q="画里的", favorite=False).total == 0

    # Count actual prompt comparisons on a miss, including the work for total.
    prompts_seen = []

    def missing_keyword(pattern, value):
        if value and value.startswith("山水画"):
            prompts_seen.append(value)
        return False

    def traced_connect(library):
        conn = connect(library)
        conn.create_function("like", 2, missing_keyword)
        return conn

    monkeypatch.setattr(repositories, "connect", traced_connect)
    assert repo.list_items(q="!!!").total == 0
    assert sorted(prompts_seen) == sorted(prompt.text for prompt in fallback.prompts)


def test_item_and_prompts_are_read_from_the_same_snapshot(tmp_path, monkeypatch):
    repo = ItemRepository(tmp_path / "library")
    item = repo.create_item(ItemCreate(title="Before", prompts=[PromptIn(text="Before")]))
    writes = []

    def edit_after_page(sql):
        if not writes and "FROM prompts" in sql:
            with connect(repo.library_path) as writer:
                writer.execute("UPDATE items SET title='After' WHERE id=?", (item.id,))
                writer.execute("UPDATE prompts SET text='After' WHERE item_id=?", (item.id,))
            writes.append(item.id)

    def traced_connect(library):
        conn = connect(library)
        conn.set_trace_callback(edit_after_page)
        return conn

    monkeypatch.setattr(repositories, "connect", traced_connect)
    card, = repo.list_items().items
    assert writes == [item.id]
    assert (card.title, card.prompt_snippet) == ("Before", "Before")
    assert repo.get_item(item.id).prompt_snippet == "After"


def test_detail_does_not_mix_versions_when_an_edit_commits_during_the_read(tmp_path, monkeypatch):
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.state.library_path = tmp_path / "library"
    repo = ItemRepository(app.state.library_path)
    item = repo.create_item(ItemCreate(title="Before", tags=["Before"], prompts=[PromptIn(text="Before")]))
    repo.add_image(item.id, StoredImageInput("originals/before.png"))
    client = TestClient(app)
    url = f"/api/items/{item.id}"
    before = client.get(url).json()
    read_images = ItemRepository._images

    def edit_before_images(self, conn, item_id):
        # The card row has been fetched. Commit a complete edit on a second connection.
        with connect(self.library_path) as writer:
            writer.execute("UPDATE items SET title='After' WHERE id=?", (item_id,))
            writer.execute("UPDATE images SET original_path='originals/after.png' WHERE item_id=?", (item_id,))
            writer.execute("UPDATE prompts SET text='After' WHERE item_id=?", (item_id,))
            writer.execute("UPDATE tags SET name='After' WHERE name='Before'")
        return read_images(self, conn, item_id)

    with monkeypatch.context() as patch:
        patch.setattr(ItemRepository, "_images", edit_before_images)
        assert client.get(url).json() == before

    after = client.get(url).json()
    assert after["title"] == after["prompts"][0]["text"] == after["tags"][0]["name"] == "After"
    assert after["first_image"]["original_path"] == after["images"][0]["original_path"] == "originals/after.png"


def test_cluster_pages_preserve_id_and_name_matches_across_visibility_filters(tmp_path):
    repo = ItemRepository(tmp_path / "library")
    with connect(repo.library_path) as conn:
        conn.executemany("INSERT INTO clusters(id,name,created_at,updated_at) VALUES(?,?,'2026','2026')",
                         [("first", "Study"), ("second", "first"), ("other", "Other")])
        conn.executemany("""INSERT INTO items(id,title,slug,cluster_id,archived,deleted_at,created_at,updated_at)
                            VALUES(?1,?1,?1,?2,?3,?4,'2026','2026')""", [
            ("a", "first", 0, None), ("b", "second", 0, None), ("c", "first", 1, None),
            ("d", "second", 0, "2026"), ("e", "other", 0, None),
        ])
    page = repo.list_items(cluster="first", offset=1, limit=1)
    assert page.total == 2 and [item.id for item in page.items] == ["b"]
    assert repo.list_items(cluster="first", limit=0).total == 2
    assert [item.id for item in repo.list_items(cluster="first", q="archived:true").items] == ["c"]
    assert [item.id for item in repo.list_items(cluster="first", trashed=True).items] == ["d"]


def test_cluster_previews_are_batched_and_keep_one_image_per_visible_card(tmp_path, monkeypatch):
    repo = ItemRepository(tmp_path / "library")
    with connect(repo.library_path) as conn:
        conn.executemany("INSERT INTO clusters(id,name,created_at,updated_at) VALUES(?1,?1,'2026','2026')",
                         [(f"cluster-{i:02d}",) for i in range(20)])
        conn.execute("""INSERT INTO items(id,title,slug,cluster_id,created_at,updated_at)
                        SELECT id,id,id,id,'2026','2026' FROM clusters""")
        conn.executemany("""INSERT INTO items(id,title,slug,cluster_id,archived,deleted_at,created_at,updated_at)
                            VALUES(?1,?1,?1,'cluster-00',?2,?3,'2026','2026')""", [
            ("archived", 1, None), ("trash", 0, "2026"), ("one", 0, None), ("two", 0, None),
            ("three", 0, None), ("four", 0, None), ("five", 0, None),
        ])
        conn.executemany("""INSERT INTO images(id,item_id,original_path,thumb_path,preview_path,role,sort_order,created_at)
                            VALUES(?1,?2,'originals/' || ?1,?3,?4,?5,?6,'2026')""", [
            ("hidden", "archived", None, None, "result_image", 0),
            ("deleted", "trash", None, None, "result_image", 0),
            ("reference", "one", None, None, "reference_image", 0),
            ("z-first", "one", "thumbs/shared", None, "result_image", 1),
            ("a-tied", "one", "thumbs/second", None, "result_image", 1),
            ("same-path", "two", "thumbs/shared", None, "result_image", 1),
            ("preview", "three", "", "previews/three", "result_image", 2),
            ("original", "four", None, None, "result_image", 3),
            ("later", "five", None, None, "reference_image", 0),
        ])
        conn.executemany("INSERT INTO tags(id,name,created_at) VALUES(?1,?1,'2026')", [("shown",), ("hidden",)])
        conn.execute("INSERT INTO item_tags(item_id,tag_id) SELECT id,'shown' FROM items")
        conn.execute("INSERT INTO item_tags(item_id,tag_id) VALUES('archived','hidden'),('trash','hidden')")

    assert [(t.name, t.count) for t in repo.list_tags()] == [("hidden", 0), ("shown", 25)]
    reads = []

    def traced_connect(library):
        conn = connect(library)
        conn.set_trace_callback(reads.append)
        return conn

    monkeypatch.setattr(repositories, "connect", traced_connect)
    clusters = repo.list_clusters()
    assert len([sql for sql in reads if sql.lstrip().upper().startswith(("SELECT", "WITH"))]) <= 2
    assert [c.id for c in clusters] == [f"cluster-{i:02d}" for i in range(20)]
    assert all(c.count == 1 and not c.preview_images for c in clusters[1:])
    first = clusters[0]
    assert first.count == 6
    assert first.preview_item_ids == ["one", "two", "three", "four"]
    assert first.preview_images == ["thumbs/shared", "thumbs/shared", "previews/three", "originals/original"]
