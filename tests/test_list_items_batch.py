import sqlite3

from backend import repositories
from backend.db import connect
from backend.repositories import ItemRepository, StoredImageInput
from backend.schemas import ItemCreate, ItemSummary, PromptIn


def test_list_queries_are_bounded_and_related_rows_follow_page_order(tmp_path, monkeypatch):
    repo = ItemRepository(tmp_path / "library")
    ids = [f"card-{n:04d}" for n in range(1000)]
    with connect(repo.library_path) as conn:
        conn.executemany(
            "INSERT INTO items(id,title,slug,created_at,updated_at) VALUES(?1,?1,?1,'2026','2026')",
            [(key,) for key in ids],
        )
        conn.execute("INSERT INTO tags(id,name,created_at) VALUES('tag','Shared','2026')")
        conn.execute("INSERT INTO item_tags(item_id,tag_id) SELECT id,'tag' FROM items")
        conn.execute("""INSERT INTO prompts(id,item_id,language,text,is_original,created_at,updated_at)
                        SELECT id,id,'en',title,1,created_at,updated_at FROM items""")
        conn.execute("""INSERT INTO images(id,item_id,original_path,created_at)
                        SELECT id,id,'originals/' || id,created_at FROM items""")

    statements = []

    def traced_connect(library):
        conn = connect(library)
        if hasattr(conn, "setlimit"):
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(repositories, "connect", traced_connect)
    ids.reverse()
    for limit, offset, budget in [(5, 498, 5), (100, 50, 5), (1000, 0, 8), (100, 1000, 2)]:
        statements.clear()
        page = repo.list_items(sort="title_desc", limit=limit, offset=offset)
        reads = [sql for sql in statements if sql.lstrip().upper().startswith(("SELECT", "WITH"))]
        assert 0 < len(reads) <= budget
        assert (page.total, page.limit, page.offset) == (len(ids), limit, offset)
        assert [item.id for item in page.items] == ids[offset:offset + limit]
        for item in page.items:
            assert item.first_image.item_id == item.id
            assert item.prompts[0].text == item.prompt_snippet == item.id
            assert [tag.name for tag in item.tags] == ["Shared"]


def test_list_preserves_detail_fields_originals_and_first_image_on_ties(tmp_path):
    repo = ItemRepository(tmp_path / "library")
    original = "  Portrait of {{Subject}}\nKeep access_token=example verbatim.  "
    translated = "主題 " * 100
    card = repo.create_item(ItemCreate(
        title="Forest", cluster_name="Nature", source_name="Studio", favorite=True, rating=4,
        tags=["sky", "Sky", "Template"], prompts=[
            PromptIn(language="zh_hant", text=translated, is_primary=True),
            PromptIn(language="en", text=original, is_original=True),
            PromptIn(language="fr", text="Portrait"),
        ],
    ))
    repo.update_cluster_names(card.cluster.id, {"zh_hant": "自然"})
    empty = repo.create_item(ItemCreate(title="apple"))
    reference = repo.create_item(ItemCreate(title="Winter"))
    ref = repo.add_image(reference.id, StoredImageInput("originals/ref.png", role="reference_image"))
    with connect(repo.library_path) as conn:
        conn.execute("UPDATE prompts SET provenance=? WHERE item_id=? AND language='en'",
                     ('{"kind":"manual","accessToken":"private","image_url":"data:image/png;base64,AAA"}', card.id))
        conn.execute("UPDATE prompts SET provenance='bad-json' WHERE item_id=? AND language='fr'", (card.id,))
        conn.executemany("""INSERT INTO images(id,item_id,original_path,role,sort_order,created_at)
                            VALUES(?,?,'originals/shared.png',?,?,?)""", [
            ("reference", card.id, "reference_image", 0, "2023"),
            ("later-order", card.id, "result_image", 3, "2023"),
            ("later-date", card.id, "result_image", 2, "2025"),
            ("z-first", card.id, "result_image", 2, "2024"),
            ("a-second", card.id, "result_image", 2, "2024"),
        ])

    blank, listed, ref_only = repo.list_items(sort="title_asc").items
    assert blank.id == empty.id and blank.first_image is blank.prompt_snippet is None
    assert blank.prompts == blank.tags == []
    assert ref_only.id == reference.id and ref_only.first_image == ref
    detail = repo.get_item(card.id)
    assert listed.model_dump() == detail.model_dump(include=set(ItemSummary.model_fields))
    assert listed.first_image.id == "z-first"
    assert listed.cluster.names == {"zh_hant": "自然"}
    assert [tag.name for tag in listed.tags] == ["Sky", "Template", "sky", "template"]
    assert [p.text for p in listed.prompts] == [translated, original, "Portrait"]
    assert [p.is_original for p in listed.prompts] == [False, True, False]
    assert listed.prompt_snippet == translated[:220]
    assert listed.prompts[1].provenance == {"kind": "manual"}
    assert listed.prompts[2].provenance == {}
    assert repo.list_items(q="portrait has:reference has:result", cluster="Nature",
                           favorite=True, tag="template").items == [listed]
    assert repo.list_items(tag="TEMPLATE").total == 0


def test_list_keeps_archived_and_trashed_associations_separate(tmp_path):
    repo = ItemRepository(tmp_path / "library")
    kept = repo.create_item(ItemCreate(title="Keep", tags=["shared"], archived=True))
    gone = repo.create_item(ItemCreate(
        title="Gone", tags=["shared", "removed"], archived=True,
        prompts=[PromptIn(text="Archived original")],
    ))
    repo.add_image(gone.id, StoredImageInput("originals/gone.png"))
    deleted = repo.delete_item(gone.id)
    assert repo.list_items().total == 0
    assert [i.id for i in repo.list_items(q="archived:true", tag="shared").items] == [kept.id]
    trash = repo.list_items(trashed=True, tag="shared")
    assert trash.total == 1
    assert trash.items[0].model_dump() == deleted.model_dump(include=set(ItemSummary.model_fields))
