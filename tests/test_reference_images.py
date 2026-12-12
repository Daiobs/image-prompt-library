from io import BytesIO
import sqlite3

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from backend.db import connect
from backend.main import create_app
from backend.repositories import ItemRepository
from backend.schemas import GenerationJobCreate, ItemCreate, PromptIn
from backend.services.agent_repository import AgentRepository
from backend.services.generation_jobs import GenerationJobRepository


def references(client, source, **params):
    response = client.get("/api/reference-images", params={"source": source, **params})
    assert response.status_code == 200, response.text
    return response.json()


def test_library_search_and_pagination_cover_all_selectable_items(tmp_path):
    library = tmp_path / "library"
    client = TestClient(create_app(library))
    card = ItemRepository(library).create_item(ItemCreate(
        title="Oldest portrait", model="Paint", tags=["Forest"], cluster_name="Nature",
        prompts=[PromptIn(language="en", text="x" * 300),
                 PromptIn(language="zh_hant", text="森林裡的特殊關鍵字")],
    ))
    with connect(library) as conn:
        conn.execute("UPDATE items SET updated_at='2000' WHERE id=?", (card.id,))
        conn.executemany("""INSERT INTO items(id,title,slug,created_at,updated_at)
                            VALUES(?1,?1,?1,'1999','2026')""", [(f"card-{n:04}",) for n in reversed(range(1000))])
        conn.executemany("""INSERT INTO items(id,title,slug,created_at,updated_at,archived,deleted_at)
                            VALUES(?1,?1,?1,'2027','2027',?2,?3)""",
                         [("archived", 1, None), ("trashed", 0, "2028"), ("empty", 0, None)])
        conn.execute("""INSERT INTO images(id,item_id,original_path,created_at)
                        SELECT id,id,'originals/' || id,created_at FROM items WHERE id NOT IN (?, 'empty')""", (card.id,))
        conn.executemany("""INSERT INTO images(id,item_id,original_path,thumb_path,preview_path,role,sort_order,created_at)
                            VALUES(?,?,'originals/full.png',?,'previews/large.webp',?,?,'2020')""", [
            ("reference", card.id, None, "reference_image", 0),
            ("later", card.id, None, "result_image", 3),
            ("z-first", card.id, "thumbs/first.webp", "result_image", 1),
            ("a-next", card.id, "thumbs/next.webp", "result_image", 1),
        ])
        conn.execute("UPDATE images SET preview_path='previews/one.webp' WHERE id='card-0001'")

    page = references(client, "library")
    assert (page["total"], page["offset"], page["limit"], len(page["items"])) == (1001, 0, 60, 60)
    assert [item["id"] for item in page["items"]] == [f"card-{n:04}" for n in range(60)]
    assert [item["preview_path"] for item in page["items"][:2]] == ["originals/card-0000", "previews/one.webp"]
    expected = {"id": card.id, "label": card.title, "image_id": "z-first",
                "preview_path": "thumbs/first.webp", "result_path": None}
    assert references(client, "library", limit=5, offset=1000) == {
        "items": [expected], "total": 1001, "limit": 5, "offset": 1000,
    }
    for query in ("特殊關鍵字", "OLDEST", "tag:forest model:paint collection:Nature has:reference"):
        assert references(client, "library", q=query)["items"] == [expected]
    assert references(client, "library", q="archived:true")["total"] == 0


def test_gallery_filters_before_paging_and_never_loads_or_repairs_recipes(tmp_path, monkeypatch):
    library = tmp_path / "library"
    client = TestClient(create_app(library))
    edited = "修改後" * 70 + "edited-end"
    with connect(library) as conn:
        conn.executemany("""INSERT INTO generation_jobs(id,status,prompt_text,edited_prompt_text,result_path,
                                parameters,metadata,created_at,updated_at)
                            VALUES(?1,'succeeded','Prompt ' || ?1,'  ','generation-results/' || ?1 || '/result.png',
                                '{"input_images":[{"data_url":"private"}]}','{"internal":"private"}','2026','2026')""",
                         [(f"job-{n:04d}",) for n in reversed(range(1001))])
        conn.execute("""UPDATE generation_jobs SET prompt_text='Original needle', edited_prompt_text=?
                        WHERE id='job-1000'""", (edited,))
        conn.executemany("""INSERT INTO generation_jobs(id,status,prompt_text,result_path,created_at,updated_at)
                            VALUES(?1,?2,'needle',?3,'2027','2027')""",
                         [("no-result", "succeeded", None), ("blank", "accepted", " "),
                          ("discarded", "discarded", "discarded.png"), ("failed", "failed", "partial.png"),
                          ("running", "running", "unfinished.png")])

    # Refuse reads of large or sensitive recipe columns, even when excluded from the response.
    real_connect = sqlite3.connect

    def authorize(action, table, column, database, trigger):
        if action == sqlite3.SQLITE_READ and table == "generation_jobs" and column in {
            "parameters", "metadata", "reference_image_ids", "error",
        }:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def restricted(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        connection.set_authorizer(authorize)
        return connection

    monkeypatch.setattr(sqlite3, "connect", restricted)
    path = "generation-results/job-1000/result.png"
    expected = {"id": "job-1000", "image_id": None, "label": edited[:160], "preview_path": path, "result_path": path}
    page = references(client, "gallery", limit=2, offset=999)
    assert (page["total"], page["offset"], page["limit"]) == (1001, 999, 2)
    assert [entry["id"] for entry in page["items"]] == ["job-0999", "job-1000"]
    assert page["items"][0]["label"] == "Prompt job-0999"
    assert page["items"][1] == expected
    for query in ("NEEDLE", "edited-end"):
        assert references(client, "gallery", q=query) == {
            "items": [expected], "total": 1, "offset": 0, "limit": 60,
        }
    assert references(client, "gallery", offset=1001)["items"] == []
    assert not (library / "generation-references").exists()


def test_accepted_thumbnail_is_only_a_preview_and_both_consumers_use_original_bytes(tmp_path):
    library = tmp_path / "library"
    client = TestClient(create_app(library))
    repo = GenerationJobRepository(library)
    source = repo.create_job(GenerationJobCreate(prompt_text="Original"))
    buffer = BytesIO()
    Image.new("RGB", (513, 64), "orange").save(buffer, format="PNG")
    original = buffer.getvalue()
    staged = repo.stage_result(source.id, original, "source.png")
    saved = repo.accept_result_as_new_item(source.id)
    thumb = saved.item.first_image.thumb_path
    assert (library / thumb).read_bytes() != original

    result, = references(client, "gallery")["items"]
    assert result == {"id": source.id, "label": "Original", "image_id": None,
                      "preview_path": thumb, "result_path": staged.result_path}
    downstream = repo.create_job(GenerationJobCreate(
        prompt_text="Edit", parameters={"input_images": [{"result_path": result["result_path"]}]},
    ))
    copied = downstream.parameters["input_images"][0]["result_path"]
    assert (library / copied).read_bytes() == original
    agent = AgentRepository(library)
    frozen = agent._freeze_source({"kind": "job", "jobId": result["id"]})
    assert (library / agent.asset(frozen)["path"]).read_bytes() == original


@pytest.mark.parametrize("params", [
    {"source": "missing"}, {"source": "gallery", "limit": 0},
    {"source": "library", "limit": 101}, {"source": "gallery", "offset": -1},
])
def test_reference_pages_are_bounded(tmp_path, params):
    client = TestClient(create_app(tmp_path / "library"))
    assert client.get("/api/reference-images", params=params).status_code == 422
