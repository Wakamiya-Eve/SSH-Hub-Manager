"""TOML loading and strict validation for SSH Hub Manager."""

from __future__ import annotations

import ipaddress
import re
import tomllib
from pathlib import Path
from typing import Any

from .models import (
    ClientAuthSettings,
    CredentialProviderConfig,
    HubConfig,
    HubSettings,
    InitProfile,
    LogSettings,
    Session,
    SessionBackendConfig,
    Target,
)


class ConfigError(ValueError):
    """Raised when a configuration file is missing or invalid."""


_TOP_LEVEL_KEYS = {
    "retired_sessions", "hub", "client_auth", "session_backend", "credentials", "targets", "sessions", "init_profiles", "logging"
}
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_USER_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*\$?$")
_PLACEHOLDERS = {"change_me", "replace_with_host_or_ip", "replace_with_user", "todo"}


def _table(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must be a TOML table")
    return value


def _keys(table: dict[str, Any], allowed: set[str], name: str) -> None:
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ConfigError(f"Unknown key(s) in {name}: {', '.join(unknown)}")


def _string(table: dict[str, Any], key: str, where: str, default: str | None = None) -> str:
    value = table.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}.{key} must be a non-empty string")
    if "\x00" in value:
        raise ConfigError(f"{where}.{key} must not contain NUL")
    return value.strip()


def _boolean(table: dict[str, Any], key: str, where: str, default: bool) -> bool:
    value = table.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{where}.{key} must be a boolean")
    return value


def _integer(table: dict[str, Any], key: str, where: str, default: int, minimum: int, maximum: int) -> int:
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ConfigError(f"{where}.{key} must be an integer between {minimum} and {maximum}")
    return value


def _parse_listen_hosts(value: Any, where: str) -> tuple[str, ...]:
    """Validate an explicit, non-empty list of local unicast listener addresses."""
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{where} must be a non-empty array of explicit IP addresses")

    hosts: list[str] = []
    seen: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip() or "\x00" in item:
            raise ConfigError(f"{where}[{index}] must be a non-empty IP address")
        host = item.strip()
        if "%" in host:
            raise ConfigError(f"{where}[{index}] must not use a scoped IPv6 address")
        try:
            address = ipaddress.ip_address(host)
        except ValueError as exc:
            raise ConfigError(f"{where}[{index}] must be an explicit IP address") from exc
        if address.is_unspecified or address.is_multicast:
            raise ConfigError(
                f"{where}[{index}] must be a specific unicast or loopback IP address"
            )
        if address in seen:
            raise ConfigError(f"{where} contains duplicate listener address {host!r}")
        seen.add(address)
        hosts.append(host)
    return tuple(hosts)


def _path(value: Any, where: str, base_dir: Path, default: str | None = None) -> Path:
    if value is None:
        if default is None:
            raise ConfigError(f"{where} is required")
        value = default
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where} must be a non-empty path string")
    if "\x00" in value:
        raise ConfigError(f"{where} must not contain NUL")
    try:
        expanded = Path(value).expanduser()
    except RuntimeError as exc:
        raise ConfigError(f"{where} cannot expand the home directory") from exc
    if not expanded.is_absolute():
        expanded = base_dir / expanded
    return expanded.resolve(strict=False)


def _validate_host(host: str, where: str, enabled: bool) -> None:
    valid = bool(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", host))
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
            valid = "%" not in host or bool(re.fullmatch(r"[A-Za-z0-9_.-]+", host.split("%", 1)[1]))
        except ValueError:
            valid = False
    if not valid:
        raise ConfigError(f"{where}.host is not a valid SSH host value")
    if enabled and host.casefold() in _PLACEHOLDERS:
        raise ConfigError(f"{where}.host is still a placeholder; set enabled=false or configure a real host")


def load_config(path: str | Path) -> HubConfig:
    """Load and validate a config file. Relative paths resolve from its directory."""
    config_path = Path(path).expanduser().resolve(strict=False)
    try:
        data = config_path.read_bytes()
    except FileNotFoundError as exc:
        raise ConfigError(f"Configuration file not found: {config_path}") from exc
    except OSError as exc:
        raise ConfigError(f"Cannot read configuration file {config_path}: {exc}") from exc
    return parse_config(data, config_path)


def parse_config(data: bytes, config_path: Path) -> HubConfig:
    """Parse one immutable copy, resolving relative paths against its source."""
    try:
        raw = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Invalid TOML in {config_path}: {exc}") from exc

    _keys(raw, _TOP_LEVEL_KEYS, "root")
    base_dir = config_path.parent

    hub_raw = _table(raw.get("hub"), "hub")
    _keys(
        hub_raw,
        {"listen_host", "listen_hosts", "state_dir", "log_dir", "require_backend_service"},
        "hub",
    )
    if "listen_host" in hub_raw and "listen_hosts" in hub_raw:
        raise ConfigError("hub must specify either listen_host or listen_hosts, not both")
    if "listen_hosts" in hub_raw:
        listen_hosts = _parse_listen_hosts(hub_raw["listen_hosts"], "hub.listen_hosts")
        listen_host = listen_hosts[0]
    else:
        # Backward compatibility for existing single-address configurations.
        listen_host = _string(hub_raw, "listen_host", "hub", "127.0.0.1")
        listen_hosts = ()
    hub = HubSettings(
        listen_host=listen_host,
        state_dir=_path(hub_raw.get("state_dir"), "hub.state_dir", base_dir, "~/.local/state/ssh-hub-manager"),
        log_dir=_path(hub_raw.get("log_dir"), "hub.log_dir", base_dir, "~/.local/state/ssh-hub-manager/logs"),
        require_backend_service=_boolean(hub_raw, "require_backend_service", "hub", False),
        listen_hosts=listen_hosts,
    )

    logging_raw = _table(raw.get("logging"), "logging")
    _keys(logging_raw, {"max_size_mib", "rotate_seconds", "retention_days"}, "logging")
    log_settings = LogSettings(
        max_size_mib=_integer(logging_raw, "max_size_mib", "logging", 50, 1, 1024),
        rotate_seconds=_integer(logging_raw, "rotate_seconds", "logging", 86400, 1, 604800),
        retention_days=_integer(logging_raw, "retention_days", "logging", 30, 1, 3650),
    )

    auth_raw = _table(raw.get("client_auth"), "client_auth")
    _keys(auth_raw, {"authorized_keys_file"}, "client_auth")
    client_auth = ClientAuthSettings(
        authorized_keys_file=_path(
            auth_raw.get("authorized_keys_file"),
            "client_auth.authorized_keys_file",
            base_dir,
            "~/.config/ssh-hub-manager/authorized_keys",
        )
    )

    backend_raw = _table(raw.get("session_backend"), "session_backend")
    _keys(backend_raw, {"type", "command"}, "session_backend")
    backend_kind = _string(backend_raw, "type", "session_backend", "tmux")
    if backend_kind not in {"tmux", "dtach"}:
        raise ConfigError("session_backend.type must be 'tmux' or 'dtach'")
    backend = SessionBackendConfig(
        kind=backend_kind,
        command=_string(backend_raw, "command", "session_backend", backend_kind),
    )

    credentials_raw = _table(raw.get("credentials"), "credentials")
    _keys(credentials_raw, {"known_hosts_file", "strict_host_key_checking", "providers"}, "credentials")
    known_hosts_file = _path(
        credentials_raw.get("known_hosts_file"),
        "credentials.known_hosts_file",
        base_dir,
        "~/.ssh/known_hosts",
    )
    strict_host_key_checking = _boolean(
        credentials_raw, "strict_host_key_checking", "credentials", True
    )
    if not strict_host_key_checking:
        raise ConfigError("credentials.strict_host_key_checking must remain true")
    providers_raw = _table(credentials_raw.get("providers"), "credentials.providers")
    providers: dict[str, CredentialProviderConfig] = {}
    if not providers_raw:
        providers_raw = {"hub_local": {"type": "hub_local"}}
    for name, value in providers_raw.items():
        where = f"credentials.providers.{name}"
        provider_raw = _table(value, where)
        _keys(provider_raw, {"type", "options"}, where)
        kind = _string(provider_raw, "type", where)
        if kind not in {"hub_local", "forwarded_agent"}:
            raise ConfigError(f"{where}.type must be 'hub_local' or 'forwarded_agent'")
        options_raw = _table(provider_raw.get("options"), f"{where}.options")
        options: dict[str, str] = {}
        for option_name, option_value in options_raw.items():
            if not isinstance(option_value, str):
                raise ConfigError(f"{where}.options.{option_name} must be a string")
            options[option_name] = option_value
        providers[name] = CredentialProviderConfig(name=name, kind=kind, options=options)

    targets_raw = _table(raw.get("targets"), "targets")
    targets: dict[str, Target] = {}
    for name, value in targets_raw.items():
        where = f"targets.{name}"
        target_raw = _table(value, where)
        _keys(
            target_raw,
            {
                "host", "user", "port", "enabled", "credential_provider", "identity_file",
                "known_hosts_file", "strict_host_key_checking", "connect_timeout", "identity_name",
            },
            where,
        )
        enabled = _boolean(target_raw, "enabled", where, True)
        host = _string(target_raw, "host", where, "CHANGE_ME")
        user = _string(target_raw, "user", where, "CHANGE_ME")
        _validate_host(host, where, enabled)
        if enabled and user.casefold() in _PLACEHOLDERS:
            raise ConfigError(f"{where}.user is still a placeholder; set enabled=false or configure a real user")
        if enabled and not _USER_NAME.fullmatch(user):
            raise ConfigError(f"{where}.user contains unsupported characters")
        provider_name = _string(target_raw, "credential_provider", where, "hub_local")
        if provider_name not in providers:
            raise ConfigError(f"{where}.credential_provider references unknown provider '{provider_name}'")
        identity_value = target_raw.get("identity_file")
        identity_file = None if identity_value is None else _path(identity_value, f"{where}.identity_file", base_dir)
        if enabled and providers[provider_name].kind == "hub_local" and identity_file is None:
            raise ConfigError(f"{where}.identity_file is required for an enabled hub_local target")
        known_value = target_raw.get("known_hosts_file")
        target_known_hosts = None if known_value is None else _path(known_value, f"{where}.known_hosts_file", base_dir)
        target_strict = _boolean(target_raw, "strict_host_key_checking", where, strict_host_key_checking)
        if not target_strict:
            raise ConfigError(f"{where}.strict_host_key_checking must remain true")
        identity_name = None
        if "identity_name" in target_raw:
            identity_name = _string(target_raw, "identity_name", where)
            if (providers[provider_name].kind != "hub_local" or not identity_file or
                    identity_file.parent.name != "identities" or
                    not re.fullmatch(r"[0-9a-f]{32}", identity_file.name) or
                    target_known_hosts != identity_file.parent.parent / "known_hosts" / identity_file.name or
                    not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}", identity_name)):
                raise ConfigError(f"{where}.identity_name requires a managed identity and valid binding")
        targets[name] = Target(
            name=name,
            host=host,
            user=user,
            port=_integer(target_raw, "port", where, 22, 1, 65535),
            enabled=enabled,
            credential_provider=provider_name,
            identity_file=identity_file,
            known_hosts_file=target_known_hosts,
            strict_host_key_checking=target_strict,
            connect_timeout=_integer(target_raw, "connect_timeout", where, 8, 1, 120),
            identity_name=identity_name,
        )

    profiles_raw = _table(raw.get("init_profiles"), "init_profiles")
    profiles: dict[str, InitProfile] = {}
    for name, value in profiles_raw.items():
        where = f"init_profiles.{name}"
        profile_raw = _table(value, where)
        _keys(profile_raw, {"cwd", "commands", "environment"}, where)
        cwd_value = profile_raw.get("cwd")
        if cwd_value is not None and (not isinstance(cwd_value, str) or not cwd_value.strip() or "\x00" in cwd_value):
            raise ConfigError(f"{where}.cwd must be a non-empty string when provided")
        commands_value = profile_raw.get("commands", [])
        if not isinstance(commands_value, list) or any(not isinstance(item, str) or not item.strip() or "\x00" in item for item in commands_value):
            raise ConfigError(f"{where}.commands must be an array of non-empty strings")
        environment_raw = _table(profile_raw.get("environment"), f"{where}.environment")
        environment: dict[str, str] = {}
        for env_name, env_value in environment_raw.items():
            if not _ENV_NAME.fullmatch(env_name) or not isinstance(env_value, str) or "\x00" in env_value:
                raise ConfigError(f"{where}.environment contains an invalid variable name or value")
            environment[env_name] = env_value
        profiles[name] = InitProfile(
            name=name,
            cwd=cwd_value.strip() if isinstance(cwd_value, str) else None,
            commands=tuple(commands_value),
            environment=environment,
        )

    sessions_raw = _table(raw.get("sessions"), "sessions")
    sessions: dict[str, Session] = {}
    listener_ports: set[int] = set()
    for name, value in sessions_raw.items():
        where = f"sessions.{name}"
        session_raw = _table(value, where)
        _keys(session_raw, {"target", "backend", "init_profile", "logging", "listen_port", "enabled"}, where)
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}", name):
            raise ConfigError(f"{where} must use a safe 1-64 character session name")
        target_name = _string(session_raw, "target", where)
        if target_name not in targets:
            raise ConfigError(f"{where}.target references unknown target '{target_name}'")
        init_profile = session_raw.get("init_profile")
        if init_profile == "none":
            init_profile = None
        if init_profile is not None and (not isinstance(init_profile, str) or init_profile not in profiles):
            raise ConfigError(f"{where}.init_profile references unknown profile '{init_profile}'")
        session_backend = _string(session_raw, "backend", where, backend.kind)
        if session_backend != backend.kind:
            raise ConfigError(f"{where}.backend must match the configured session_backend.type")
        listen_port = None
        if "listen_port" in session_raw:
            listen_port = _integer(session_raw, "listen_port", where, 0, 1024, 65535)
            if listen_port in listener_ports:
                raise ConfigError(f"{where}.listen_port duplicates another session listener")
            listener_ports.add(listen_port)
        sessions[name] = Session(
            name=name,
            target=target_name,
            backend=session_backend,
            init_profile=init_profile,
            logging=_boolean(session_raw, "logging", where, True),
            enabled=_boolean(session_raw, "enabled", where, True),
            listen_port=listen_port,
        )

    retired = _table(raw.get("retired_sessions"), "retired_sessions")
    for name, target in retired.items():
        if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}", name)
                or not isinstance(target, str) or not target.strip() or "\x00" in target):
            raise ConfigError("invalid retired session")

    config = HubConfig(
        source_path=config_path,
        hub=hub,
        client_auth=client_auth,
        session_backend=backend,
        known_hosts_file=known_hosts_file,
        strict_host_key_checking=strict_host_key_checking,
        credential_providers=providers,
        targets=targets,
        sessions=sessions,
        init_profiles=profiles,
        log_settings=log_settings,
        retired_sessions=retired,
    )
    if retired:
        from .gateway.session_identity import SessionIdentityError, validate_runtime_namespaces
        try:
            validate_runtime_namespaces(config)
        except SessionIdentityError as exc:
            raise ConfigError("conflicting retired session namespace") from exc
    return config
