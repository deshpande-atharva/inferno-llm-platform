"""Request schema of POST /v1/chat (the contract the TAs load-test)."""

from pydantic import BaseModel, Field


class Message(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str


class ChatRequest(BaseModel):
    messages: list[Message]
    max_tokens: int = Field(default=256, ge=1)
    stream: bool = False
    user_id: str = "anonymous"
