-- One browser action can create one job, an ordered batch, or a Library image.
-- Retain identity after deletion so a stale request cannot recreate user data.
CREATE TABLE generation_submissions (
    request_id TEXT PRIMARY KEY NOT NULL CHECK(length(request_id) = 64),
    fingerprint TEXT NOT NULL CHECK(length(fingerprint) = 64),
    kind TEXT NOT NULL CHECK(kind IN ('job', 'set', 'accept')),
    resource_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Index only explicit Gallery edits. Opening a detail must not read all recipes.
CREATE INDEX IF NOT EXISTS idx_generation_gallery_root
ON generation_jobs(json_extract(metadata, '$.gallery_edit.root_id'))
WHERE json_extract(metadata, '$.gallery_edit.root_id') IS NOT NULL;
