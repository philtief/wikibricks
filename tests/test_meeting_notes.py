from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from scripts.notes.note_from_calendar import note_body
from wikibricks.adapters.meeting_notes import note_to_session


def test_note_from_calendar_serializes_colons_and_iso_timestamps_safely(tmp_path: Path):
    event = {
        "hangoutLink": "https://meet.google.com/abc-defg-hij",
        "attendees": [{"email": "alice@example.com"}, {"email": "room@resource.calendar.google.com", "resource": True}],
    }
    started = "2026-10-20T14:30:00+02:00"
    rendered = note_body(event, "Allianz: Q4 Architecture & Pricing", started)
    note_path = tmp_path / "2026-10-20--allianz.md"
    note_path.write_text(rendered, encoding="utf-8")

    session = note_to_session(note_path, user_id="user", root=tmp_path)

    assert session.metadata["title"] == "Allianz: Q4 Architecture & Pricing"
    assert session.started_at == started
    assert session.metadata["attendees"] == ["alice@example.com"]


def test_meeting_notes_disambiguates_shared_stem_suffixes(tmp_path: Path):
    md = tmp_path / "2026-10-20--rwe-sap.md"
    vtt = tmp_path / "2026-10-20--rwe-sap.vtt"
    md.write_text("# RWE SAP\n\nSummary notes.\n", encoding="utf-8")
    vtt.write_text(
        "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n<v Philipp>Hello.</v>\n",
        encoding="utf-8",
    )

    md_session = note_to_session(md, user_id="user", root=tmp_path)
    vtt_session = note_to_session(vtt, user_id="user", root=tmp_path)

    assert md_session.external_id != vtt_session.external_id
    assert md_session.external_id == "2026-10-20--rwe-sap.md"
    assert vtt_session.external_id == "2026-10-20--rwe-sap.vtt"


def test_meeting_notes_normalizes_yaml_dates_and_tracks_file_mtime(tmp_path: Path):
    note = tmp_path / "2026-10-21--review.md"
    note.write_text(
        "---\n"
        "title: Review\n"
        "started_at: 2026-10-21T15:00:00+00:00\n"
        "---\n\n"
        "Edited content.\n",
        encoding="utf-8",
    )
    later = datetime(2026, 10, 25, 12, 0, 0, tzinfo=timezone.utc)
    os.utime(note, (later.timestamp(), later.timestamp()))

    session = note_to_session(note, user_id="user", root=tmp_path)
    assert session.started_at == "2026-10-21T15:00:00+00:00"
    assert session.updated_at == later.isoformat()

    # Date-only frontmatter also becomes valid ISO timestamp, and older mtime keeps started_at.
    dated = tmp_path / "2026-10-22--dated.md"
    dated.write_text(
        "---\n"
        "title: Dated\n"
        "started_at: 2026-10-22\n"
        "---\n\n"
        "Notes.\n",
        encoding="utf-8",
    )
    earlier = datetime(2026, 10, 1, 0, 0, 0, tzinfo=timezone.utc)
    os.utime(dated, (earlier.timestamp(), earlier.timestamp()))

    dated_session = note_to_session(dated, user_id="user", root=tmp_path)
    assert dated_session.started_at == "2026-10-22T00:00:00+00:00"
    assert dated_session.updated_at == "2026-10-22T00:00:00+00:00"
