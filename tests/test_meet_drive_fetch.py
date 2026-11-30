from __future__ import annotations

import io
import zipfile

from scripts.notes.meet_drive_fetch import docx_text, note_name


def _docx(paragraphs: list[str]) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs)
    document = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", document)
    return buffer.getvalue()


def test_word_transcript_becomes_a_plain_text_note():
    # Teams transcripts reach Drive as .docx, which the Docs export cannot convert.
    payload = _docx(["Meeting Transcript", "00:00:01 Anna: SAP ingestion is next.", "00:00:04 Philipp: Agreed."])
    document = {"name": "Meeting Transcript- Contoso ML Oct 26 2026.docx", "createdTime": "2026-10-26T17:44:00Z"}

    assert docx_text(payload) == (
        "Meeting Transcript\n00:00:01 Anna: SAP ingestion is next.\n00:00:04 Philipp: Agreed."
    )
    assert note_name(document) == "2026-10-26--meeting-transcript-contoso-ml-oct-26-2026"


def test_fetch_disambiguates_filename_collisions_and_writes_sidecar_before_md(
    tmp_path,
    monkeypatch,
):
    import json
    from pathlib import Path

    from scripts.notes import meet_drive_fetch

    docs = [
        {
            "id": "drive-doc-aaa",
            "name": "Weekly Sync - Notes by Gemini",
            "mimeType": meet_drive_fetch.DOCUMENT_MIME,
            "createdTime": "2026-10-26T10:00:00Z",
            "webViewLink": "https://docs.google.com/aaa",
        },
        {
            "id": "drive-doc-bbb",
            "name": "Weekly Sync - Notes by Gemini",
            "mimeType": meet_drive_fetch.DOCUMENT_MIME,
            "createdTime": "2026-10-26T14:00:00Z",
            "webViewLink": "https://docs.google.com/bbb",
        },
    ]

    write_order: list[str] = []
    real_replace = Path.replace

    def track_replace(self: Path, target: Path):
        write_order.append(Path(target).suffix)
        return real_replace(self, target)

    monkeypatch.setattr(meet_drive_fetch, "resolve_token", lambda: "token")
    monkeypatch.setattr(meet_drive_fetch, "list_documents", lambda *_a, **_kw: docs)
    monkeypatch.setattr(
        meet_drive_fetch,
        "document_text",
        lambda _t, _q, doc: f"Body for {doc['id']}",
    )
    monkeypatch.setattr(Path, "replace", track_replace)

    first = meet_drive_fetch.fetch(tmp_path, days=7, dry_run=False, quota_project="qp")
    second = meet_drive_fetch.fetch(tmp_path, days=7, dry_run=False, quota_project="qp")

    assert first == {"found": 2, "written": 2, "skipped": 0}
    assert second == {"found": 2, "written": 0, "skipped": 2}

    md_files = sorted(tmp_path.glob("*.md"))
    assert len(md_files) == 2
    sidecar_ids = {
        json.loads(md.with_suffix(".json").read_text(encoding="utf-8"))["external_id"]
        for md in md_files
    }
    assert sidecar_ids == {"gmeet-drive-doc-aaa", "gmeet-drive-doc-bbb"}
    # For each document, sidecar .json is written before .md.
    assert write_order == [".json", ".md", ".json", ".md"]

