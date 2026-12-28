-- Search kept two extra copies of every page and transcript. The full-text index is now
-- contentless and a chunk row only maps its rowid to a version, so the text is stored once.
CREATE TABLE page_chunks (
    chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id TEXT NOT NULL REFERENCES page_versions(version_id) ON DELETE CASCADE
);

INSERT INTO page_chunks(chunk_id, version_id)
SELECT chunk_id, version_id FROM page_search_chunks ORDER BY chunk_id;

CREATE INDEX page_chunks_version_idx ON page_chunks(version_id);

CREATE VIRTUAL TABLE page_fts USING fts5(chunk_text, content='', tokenize='unicode61');

INSERT INTO page_fts(rowid, chunk_text)
SELECT chunk_id, chunk_text FROM page_search_chunks ORDER BY chunk_id;

DROP TABLE page_search_fts;

DROP TABLE page_search_chunks;

CREATE TABLE session_chunks (
    chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id TEXT NOT NULL REFERENCES session_event_versions(version_id) ON DELETE CASCADE
);

INSERT INTO session_chunks(chunk_id, version_id)
SELECT chunk_id, version_id FROM session_search_chunks ORDER BY chunk_id;

CREATE INDEX session_chunks_version_idx ON session_chunks(version_id);

CREATE VIRTUAL TABLE session_fts USING fts5(chunk_text, content='', tokenize='unicode61');

INSERT INTO session_fts(rowid, chunk_text)
SELECT chunk_id, chunk_text FROM session_search_chunks ORDER BY chunk_id;

DROP TABLE session_search_fts;

DROP TABLE session_search_chunks;
