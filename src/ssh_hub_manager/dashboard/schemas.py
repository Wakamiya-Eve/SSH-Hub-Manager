"""Public HTTP fields. Keep credentials, local paths and backend internals private."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class CreateSession(BaseModel):
    model_config = ConfigDict(extra="forbid")
    configured_session: str = Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")


class ConfiguredSession(BaseModel):
    configured_session: str
    target: str
    listen_port: int | None
    logging_enabled: bool
    can_create: bool
    unavailable_reason: str | None


class Identity(BaseModel):
    runtime_name: str
    session_ref: str | None
    configured_session: str | None
    target: str | None
    mode: Literal["dynamic", "shared", "unmapped"]
    session_id: str | None


class LiveSession(Identity):
    runtime_alive: bool
    attached_clients: int
    logging_enabled: bool | None
    listen_port: int | None
    listen_hosts: list[str]
    resume_username: str | None


class CloseResult(BaseModel):
    session_ref: str
    runtime_closed: bool
    archive_status: Literal["complete", "disabled", "pending", "incomplete", "failed"]
    archived_txt_count: int | None


class Archive(Identity):
    log_id: str
    instance_id: str
    filename: str
    archived_at: str
    size_bytes: int


class Preview(BaseModel):
    log_id: str
    size_bytes: int
    truncated: bool
    text: str
