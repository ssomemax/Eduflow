from pydantic import BaseModel, ConfigDict, Field, field_validator


class TeachingAnswer(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    answer: str = Field(min_length=1)
    key_points: list[str] = Field(min_length=1, max_length=5)
    needs_teacher_review: bool

    @field_validator("answer", mode="after")
    @classmethod
    def answer_must_contain_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("answer must contain non-whitespace text")
        return value

    @field_validator("key_points", mode="after")
    @classmethod
    def key_points_must_contain_text(cls, value: list[str]) -> list[str]:
        for point in value:
            if not point.strip():
                raise ValueError("key_points must contain non-whitespace text")
        return value

class TokenUsage(BaseModel):
    model_config = ConfigDict(strict=True)

    input_tokens: int | None = Field(ge=0)
    output_tokens: int | None = Field(ge=0)

class ChatResponse(BaseModel):
    result: TeachingAnswer
    usage: TokenUsage