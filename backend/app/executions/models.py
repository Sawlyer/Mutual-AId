from typing import Literal

from pydantic import BaseModel, ConfigDict

ExecutionStatus = Literal["planning", "running", "pausing", "paused", "awaiting_approval", "validating", "completed", "partial", "failed", "cancelled", "interrupted"]
TaskStatus = Literal["pending", "ready", "running", "awaiting_approval", "validating", "completed", "failed", "blocked", "paused", "interrupted", "cancelled"]
ResultReviewStatus = Literal["pending", "verified", "needs_review", "unavailable", "skipped"]


class TaskRead(BaseModel):
    id: str
    title: str
    description: str
    dependencies: list[str]
    capability_ids: list[str]
    agent_profile_id: str | None
    agent_profile_snapshot: dict[str, object] | None = None
    approval_id: str | None = None
    connector_ids: list[str]
    expected_output: str
    approval_required: bool
    status: TaskStatus
    attempts: int = 0
    result: str | None = None
    error: str | None = None
    tools_used: list[str] = []

    model_config = ConfigDict(frozen=True)


class ExecutionRead(BaseModel):
    id: str
    conversation_id: str
    status: ExecutionStatus
    summary: str
    tasks: list[TaskRead]
    result_review_status: ResultReviewStatus = "pending"
    result_review_feedback: str | None = None
    created_at: str
    updated_at: str

    model_config = ConfigDict(frozen=True)


class ExecutionEventRead(BaseModel):
    id: int
    task_id: str | None
    agent_id: str | None
    event_type: str
    status: str
    message: str
    created_at: str

    model_config = ConfigDict(frozen=True)


class ExecutionArtifactRead(BaseModel):
    id: str
    task_id: str
    name: str
    media_type: str
    created_at: str

    model_config = ConfigDict(frozen=True)


class ExecutionArtifactContent(ExecutionArtifactRead):
    content: str
