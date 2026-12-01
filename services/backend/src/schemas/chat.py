"""Public chat request contract, independent from database entities."""
from uuid import uuid4
from pydantic import BaseModel, Field
from typing import Annotated

FilterValue = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^\S(?:.*\S)?$")]

class ChatRequest(BaseModel):
    input: str = Field(min_length=1, max_length=4000)
    doc_categories: list[FilterValue] | None = Field(default=None, max_length=20)
    sources: list[FilterValue] | None = Field(default=None, max_length=20)
    session_id: str = Field(default_factory=lambda: uuid4().hex, min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
