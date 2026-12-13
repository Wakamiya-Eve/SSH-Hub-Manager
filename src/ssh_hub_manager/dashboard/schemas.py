"""Public HTTP fields. Keep credentials, local paths and backend internals private."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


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


class SessionConfig(BaseModel):
    name: str
    target: str
    enabled: bool
    backend: str
    listen_port: int | None
    logging: bool
    init_profile: str | None


class SessionView(SessionConfig):
    target_enabled: bool
    can_create: bool
    unavailable_reason: str | None


class TargetView(BaseModel):
    name: str
    enabled: bool
    host: str
    port: int
    user: str
    connect_timeout: int
    credential_provider: str
    provider_kind: str
    has_identity: bool
    known_hosts_source: Literal["global", "target"]
    strict_host_key_checking: bool
    used_by: list[str]


class ProfileView(BaseModel):
    name: str
    cwd: str | None
    environment: dict[str, str]
    commands: list[str]
    used_by: list[str]


class SessionDetail(BaseModel):
    session: SessionConfig
    target: TargetView
    profile: ProfileView | None
    listen_hosts: list[str]
    can_create: bool
    unavailable_reason: str | None


class EditBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class TemplateCreate(EditBody):
    name: str = Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")
    target: str
    enabled: bool
    logging: bool
    init_profile: str | None
    listen_port: int | None = Field(ge=1024, le=65535)


class ProfileFields(EditBody):
    cwd: str | None
    environment: dict[str, str]
    commands: list[str]


class ProfileCopy(ProfileFields):
    name: str = Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")


class ProfilePut(ProfileFields):
    confirm_users: list[str]


class Patch(EditBody):
    @model_validator(mode="after")
    def check_patch(self):
        fields = self.model_fields_set
        if not fields or any(getattr(self, k) is None for k in fields - {"init_profile"}):
            raise ValueError("empty patch or invalid null")
        return self


class SessionPatch(Patch):
    rename_to: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")
    enabled: bool | None = None
    logging: bool | None = None
    listen_port: int | None = Field(default=None, ge=1024, le=65535)
    init_profile: str | None = None
    copy_profile: ProfileCopy | None = None

    @model_validator(mode="after")
    def check_exclusive(self):
        if (self.rename_to or self.copy_profile) and len(self.model_fields_set) != 1:
            raise ValueError("rename and copy must be independent actions")
        return self


class TargetPatch(Patch):
    rename_to: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")
    enabled: bool | None = None
    host: str | None = None
    user: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)

    @model_validator(mode="after")
    def check_activation(self):
        if (self.enabled is not None or self.rename_to is not None) and len(self.model_fields_set) != 1:
            raise ValueError("enable, rename and endpoint changes must be separate")
        return self


class DeploymentAction(BaseModel):
    session: str
    action: Literal["enable", "restart", "disable", "verify"]
    listen_port: int | None


class EditResult(BaseModel):
    name: str
    actions: list[DeploymentAction]


class ListenerView(BaseModel):
    name: str
    port: int | None
    addresses: list[str]
    state: Literal["listening", "recovery", "stopped", "failed"]
    error: Literal["bind_failed", "check_failed"] | None = None


class GatewayView(BaseModel):
    pid: int
    revision: str
    listeners: list[ListenerView]
