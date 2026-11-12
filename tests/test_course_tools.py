import pytest
from pydantic import ValidationError
from eduflow.tools import course_tools

from eduflow.tools.course_tools import SearchCourseNotesArgs

def test_search_rejects_whitespace_only_keyword():
    with pytest.raises(ValidationError):
        SearchCourseNotesArgs(keyword="   ")


def test_search_matches_title_and_content_in_note_id_order(monkeypatch):
    notes = (
        {
            "note_id": "NOTE-02",
            "course_code": "SCI101",
            "title": "Falling objects",
            "content": "Gravity pulls an object toward Earth.",
        },
        {
            "note_id": "NOTE-01",
            "course_code": "SCI101",
            "title": "Gravity basics",
            "content": "Objects with mass attract each other.",
        },
    )
    monkeypatch.setattr(course_tools, "COURSE_NOTES", notes)

    result = course_tools.search_course_notes("  GRAVITY  ")

    assert result["status"] == "found"
    assert result["matches"] == [
        {
            "note_id": "NOTE-01",
            "title": "Gravity basics",
            "excerpt": "Objects with mass attract each other.",
        },
        {
            "note_id": "NOTE-02",
            "title": "Falling objects",
            "excerpt": "Gravity pulls an object toward Earth.",
        },
    ]

def test_schedule_lookup_matches_the_full_course_code(monkeypatch):
    schedule = {
        "course_code": "SCI101",
        "course_name": "Introduction to Motion",
        "day": "Tuesday",
        "time": "10:00",
        "location": "Room B2",
    }
    monkeypatch.setattr(course_tools, "COURSE_SCHEDULES", (schedule,))

    assert course_tools.get_course_schedule("  sci101  ") == {
        "status": "found",
        "schedule": schedule,
    }
    assert course_tools.get_course_schedule("SCI") == {
        "status": "not_found",
        "message": "Not Found",
    }


def test_schedule_lookup_rejects_blank_course_code():
    with pytest.raises(ValidationError):
        course_tools.get_course_schedule("   ")


def test_note_course_codes_resolve_to_existing_schedules():
    note_course_codes = {note["course_code"] for note in course_tools.COURSE_NOTES}

    for code in sorted(note_course_codes):
        result = course_tools.get_course_schedule(code)
        assert result["status"] == "found", code
        assert result["schedule"]["course_code"] == code
