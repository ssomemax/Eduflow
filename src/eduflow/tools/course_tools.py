from pydantic import BaseModel, ConfigDict, Field, field_validator

COURSE_NOTES: tuple[dict[str, str], ...] = (
    {
        "note_id": "OOP_Lesson-1",
        "course_code": "EP0736",
        "title": "Introduction and Elementary Programming",
        "content": "Introduction to Java programming, object Oriented Programming",
     },
    {
        "note_id": "OOP_Lesson-2",
        "course_code": "EP0736",
        "title": "Math API and Arrays",
        "content": "Java api, array",
    },
    {
        "note_id": "OOP_Lesson-3",
        "course_code": "EP0736",
        "title": "Class and Object",
        "content": "Defining a class and creating Object",
    },
    {
        "note_id": "MAI_Lesson-1",
        "course_code": "EP0732",
        "title": "Introduction to AI",
        "content": "Foundations, Applications, and the AI Development Options",
    },
    {
        "note_id": "MAI_Lesson-2",
        "course_code": "EP0732",
        "title": "Python Programming for AI",
        "content": "Development Environment; Syntax, Functions & OOP Concepts",
    },
    {
        "note_id": "ECS_Lesson-1",
        "course_code": "EP0104",
        "title": "Introduction to Embedded Systems",
        "content": "Foundations, Applications, and Developments",
    },

)
COURSE_SCHEDULES: tuple[dict[str, str], ...] = (
    {
        "course_code": "EP0736",
        "course_name": "Object Oriented Programming",
        "day": "Monday",
        "time": "15:00",
        "location": "T12A406",
    },
    {
        "course_code": "EP0732",
        "course_name": "Machine Learning & AI",
        "day": "Monday",
        "time": "12:00",
        "location": "T12502",
    },
    {
        "course_code": "EP0104",
        "course_name": "Embedded Computer Systems",
        "day": "Tuesday",
        "time": "9:00",
        "location": "T12701",
    },
)

class SearchCourseNotesArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    keyword: str = Field(min_length=1)

    @field_validator("keyword", mode="after")
    @classmethod
    def keyword_must_contain_text(cls, value: str) -> str:
        keyword = value.strip()
        if not keyword:
            raise ValueError("keyword must contain non-whitespace text")
        return keyword

class GetCourseScheduleArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    course_code: str = Field(min_length=1)

    @field_validator("course_code", mode="after")
    @classmethod
    def course_code_must_contain_text(cls, value: str) -> str:
        course_code = value.strip()
        if not course_code:
            raise ValueError("course_code must contain non-whitespace text")
        return course_code

def search_course_notes(keyword: str) -> dict[str, object]:
    query = SearchCourseNotesArgs(keyword=keyword).keyword.casefold()
    matches = []

    for note in sorted(COURSE_NOTES, key=lambda note: note["note_id"]):
        title = note["title"]
        content = note["content"]
        if query in title.casefold() or query in content.casefold():
            matches.append({
                "note_id": note["note_id"],
                "title": title,
                "excerpt": content,
            })

    if not matches:
        return {"status": "not_found", "message": "Not Found", "matches": []}

    return {"status": "found", "matches": matches}

def get_course_schedule(course_code: str) -> dict[str, object]:
    query = GetCourseScheduleArgs(course_code=course_code).course_code.casefold()

    for schedule in COURSE_SCHEDULES:
        if schedule["course_code"].casefold() == query:
            return {"status": "found", "schedule": schedule.copy()}

    return {"status": "not_found", "message": "Not Found"}