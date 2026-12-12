"""Request schemas. ChatRequest is POST /v1/chat (the contract the TAs
load-test); the conversation schemas are Phase 3c."""

from pydantic import BaseModel, ConfigDict, Field


class Message(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str


class ChatRequest(BaseModel):
    messages: list[Message]
    max_tokens: int = Field(default=256, ge=1)
    stream: bool = False
    user_id: str = "anonymous"


class CreateConversation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(default="", max_length=200)


class PostMessage(BaseModel):
    """ONE new user message. No role and no history: every earlier turn comes
    from the server's store, so a client cannot supply an assistant turn.
    Unknown fields (e.g. "messages") are rejected with 422."""

    model_config = ConfigDict(extra="forbid")
    content: str = Field(min_length=1)
    max_tokens: int = Field(default=256, ge=1)
    stream: bool = False


class RenameConversation(BaseModel):
    """PATCH /v1/conversations/{id} (Phase 5): the UI's rename."""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
