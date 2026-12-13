"""Command-line interface for SH-01 configuration and preflight operations."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from . import __version__
from .config import ConfigError, load_config
from .environment import check_environment
from .models import SessionBackendConfig
from .preflight import preflight_targets
from .backends import BackendError, create_backend
from .gateway.shell import GatewayError, dispatch_shell, open_session, resolve_session
from .gateway.session_identity import (
    SessionIdentityError,
    describe_runtime_name,
    resolve_session_reference,
    session_reference_for_runtime,
)
from .credentials import CredentialProviderError
from .agent import agent_status, refresh_agent
from .gateway.listener import render_listener_config
from .gateway.dispatch import dispatch_request
from .session_log import LogError, LogSpec
from .transcript_service import TranscriptService
from .deployment import backend_for_service, wait_backend, render_bundle, write_bundle, check_service_dependencies


def _default_config() -> Path:
    configured = os.environ.get("SSH_HUB_CONFIG")
    if configured:
        return Path(configured).expanduser()
    return Path("~/.config/ssh-hub-manager/config.toml").expanduser()


class _EnrollmentParser(argparse.ArgumentParser):
    def error(self, message):
        # Argparse errors can echo a mistakenly supplied password or key path.
        print('{"error":"invalid_input"}')
        self.exit(2)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ssh-hub", description="SSH Hub Manager administration CLI")
    parser.add_argument("--version", action="version", version=f"ssh-hub {__version__}")
    parser.add_argument("--config", type=Path, default=_default_config(), help="TOML configuration file")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("config-check", help="parse and validate the TOML configuration")
    subparsers.add_parser("env-check", help="check Linux, Python, OpenSSH and persistence backend")
    subparsers.add_parser("targets", help="list configured target aliases")
    enrollment = subparsers.add_parser("credential-enroll", help="inspect or enroll a target account")
    operations = enrollment.add_subparsers(dest="operation", required=True, parser_class=_EnrollmentParser)
    operations.add_parser("keys", help="list approved bootstrap key IDs and fingerprints")
    probe = operations.add_parser("probe", help="read the host key of a configured endpoint")
    probe.add_argument("--name", required=True)
    run = operations.add_parser("run", help="verify or enroll a Hub-local identity", allow_abbrev=False)
    run.add_argument("--name", required=True)
    run.add_argument("--mode", choices=["verify", "initialize", "resume", "repair"], required=True)
    run.add_argument("--target-kind", choices=["new", "existing"])
    run.add_argument("--host")
    run.add_argument("--user")
    run.add_argument("--port", type=int)
    run.add_argument("--connect-timeout", type=int)
    run.add_argument("--expected-fingerprint", help="independently trusted SHA256 host fingerprint")
    run.add_argument("--confirm-repair", action="store_true")
    auth = run.add_mutually_exclusive_group()
    auth.add_argument("--password", action="store_true", help="prompt on the controlling terminal")
    auth.add_argument("--key-id", help="local bootstrap ID from credential-enroll keys")
    preflight = subparsers.add_parser("preflight", help="test non-interactive SSH access to targets")
    preflight.add_argument("--target", help="test only one configured target alias")
    preflight.add_argument("--timeout", type=int, help="override per-target SSH connect timeout (1-120s)")
    for command, help_text in (
        ("session-open", "create or attach a configured session locally"),
        ("session-detach", "detach all clients from a managed session"),
        ("session-close", "terminate a managed session"),
        ("gateway-shell", "legacy shell-only entrypoint"),
        ("gateway-dispatch", "internal sshd shell/exec/SFTP entrypoint"),
    ):
        subparsers.add_parser(command, help=help_text).add_argument("session")
    subparsers.add_parser("session-list", help="list managed sessions")
    archive = subparsers.add_parser("session-archive", help="rotate transcript and optionally clear terminal history")
    archive.add_argument("session")
    group = archive.add_mutually_exclusive_group()
    group.add_argument("--no-clear", action="store_true", help="archive without clearing terminal history")
    group.add_argument("--clear-screen", action="store_true", help="also send Ctrl-L; only use at an idle shell")
    subparsers.add_parser("session-log-status", help="show recorded instance status").add_argument("session")
    gateway_check = subparsers.add_parser("gateway-check", help="validate native SSH channel gateway prerequisites")
    gateway_check.add_argument("session")
    gateway_check.add_argument("--host-key", type=Path, required=True)
    gateway_serve = subparsers.add_parser("gateway-serve", help="run the native SSH channel gateway")
    gateway_serve.add_argument("session")
    gateway_serve.add_argument("--host-key", type=Path, required=True)
    unified = subparsers.add_parser("gateway-serve-all", help="serve all dtach templates")
    unified.add_argument("--host-key", type=Path, required=True)
    subparsers.add_parser("gateway-status", help="inspect unified listeners; fail if not converged")
    listener = subparsers.add_parser("gateway-config", help="render dedicated sshd listener config")
    listener.add_argument("session")
    listener.add_argument("--user", required=True, help="non-root Hub runtime account")
    listener.add_argument("--host-key", type=Path, required=True, help="absolute sshd host private key path")
    subparsers.add_parser(
        "dashboard-serve", help="serve the optional local Dashboard API (SSH_HUB_DASHBOARD_TOKEN)"
    )
    subparsers.add_parser("backend-serve")
    subparsers.add_parser("backend-ready")
    subparsers.add_parser("deploy-check")
    deploy = subparsers.add_parser("deploy-render")
    deploy.add_argument("--user", required=True)
    deploy.add_argument("--host-key", type=Path, required=True)
    deploy.add_argument("--sshd", default="/usr/sbin/sshd")
    deploy.add_argument("--output", type=Path, required=True)
    status = subparsers.add_parser("session-status")
    status.add_argument("session", nargs="?")
    subparsers.add_parser("agent-status", help="probe the registered agent").add_argument("session")
    subparsers.add_parser("agent-refresh", help="register this local login's SSH_AUTH_SOCK").add_argument("session")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args, extra = parser.parse_known_args(argv)
    if extra:
        if args.command == "credential-enroll":
            print('{"error":"invalid_input"}')
            return 2
        parser.error("unrecognized arguments: " + " ".join(extra))
    if args.command == "dashboard-serve":
        try:
            from .dashboard.app import serve
        except ModuleNotFoundError as exc:
            if exc.name not in {"fastapi", "pydantic", "uvicorn"}:
                raise
            print("[FAIL] install the dashboard extra with pip install -e '.[dashboard]'", file=sys.stderr)
            return 2
        try:
            serve(args.config, os.environ.pop("SSH_HUB_DASHBOARD_TOKEN", ""))
        except (ValueError, BackendError, OSError) as exc:
            print(f"[FAIL] dashboard: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.command == "env-check":
        backend = SessionBackendConfig(kind="tmux", command="tmux")
        if args.config.is_file():
            try:
                backend = load_config(args.config).session_backend
            except ConfigError as exc:
                print(f"[FAIL] config: {exc}", file=sys.stderr)
                return 2
        report = check_environment(backend)
        for item in report.checks:
            marker = "OK" if item.available else ("FAIL" if item.required else "WARN")
            print(f"[{marker}] {item.name}: {item.detail}")
        return 0 if report.ok else 1

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        if args.command == "credential-enroll":
            print('{"error":"invalid_config"}')
        else:
            print(f"[FAIL] config: {exc}", file=sys.stderr)
        return 2

    if args.command == "credential-enroll":
        from .enrollment import run_cli
        return run_cli(config, args)

    if args.command == "gateway-check":
        try:
            from .gateway.channel_gateway import check_gateway
            check_gateway(config, args.session, args.host_key)
            print("[OK] native SSH channel gateway prerequisites")
            return 0
        except (GatewayError, OSError, ValueError) as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 1

    if args.command == "gateway-status":
        import json
        from .gateway.manager import query
        from .config_store import read
        try:
            snapshot = read(config.source_path)
            report = query(snapshot.config)
            print(json.dumps(report))
            return int(report["revision"] != snapshot.revision or any(
                row["state"] == "failed" for row in report["listeners"]
            ))
        except (OSError, ValueError):
            print("[FAIL] unified Gateway unavailable", file=sys.stderr)
            return 1

    if args.command in {"gateway-serve", "gateway-serve-all"}:
        try:
            if args.command == "gateway-serve-all":
                from .gateway.manager import serve_all
                asyncio.run(serve_all(config, args.host_key))
            else:
                from .gateway.channel_gateway import serve_gateway
                asyncio.run(serve_gateway(config, args.session, args.host_key))
            return 0
        except KeyboardInterrupt:
            return 0
        except Exception as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 1

    if args.command == "config-check":
        enabled = sum(1 for target in config.targets.values() if target.enabled)
        print(f"[OK] configuration valid: {config.source_path}")
        print(
            f"[INFO] targets={len(config.targets)} enabled={enabled} "
            f"sessions={len(config.sessions)} providers={len(config.credential_providers)}"
        )
        return 0

    if args.command == "targets":
        if not config.targets:
            print("No targets configured.")
            return 0
        for target in config.targets.values():
            status = "enabled" if target.enabled else "disabled"
            endpoint = (
                f"{target.user}@{target.host}:{target.port}"
                if target.host.casefold() != "change_me"
                else "not configured"
            )
            print(f"{target.name:20} {status:8} {endpoint}")
        return 0

    if args.command in {"agent-status", "agent-refresh"}:
        try:
            resolve_session(config, args.session)
            if args.command == "agent-refresh":
                refresh_agent(config, args.session, os.environ.get("SSH_AUTH_SOCK"))
                print("[OK] agent registered; source connection must remain open")
                return 0
            ok, detail = agent_status(config, args.session)
            print(detail)
            return 0 if ok else 1
        except (CredentialProviderError, GatewayError, OSError) as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 1

    if args.command in {"backend-serve", "backend-ready", "deploy-check", "deploy-render", "session-status"}:
        try:
            if args.command == "backend-serve":
                backend_for_service(config).serve()
                return 1
            if args.command == "backend-ready":
                return 0 if wait_backend(config) else 1
            if args.command == "deploy-check":
                problems = check_service_dependencies(config)
                for problem in problems:
                    print(f"[FAIL] {problem}", file=sys.stderr)
                if not problems:
                    print("[OK] systemd deployment prerequisites")
                return 1 if problems else 0
            if args.command == "deploy-render":
                write_bundle(args.output, render_bundle(config, user=args.user,
                             host_key=args.host_key, sshd_path=args.sshd))
                print(args.output)
                return 0
            backend = create_backend(config.session_backend, config.hub.state_dir,
                                     require_running=config.hub.require_backend_service)
            live = {state.name: state for state in backend.list_sessions()}

            if args.session is not None:
                configured_name, runtime_name = resolve_session_reference(config, args.session)
                entries = [(configured_name, runtime_name, session_reference_for_runtime(config, runtime_name))]
            else:
                entries = [
                    (name, name, f"{name}+shared")
                    for name in sorted(config.sessions)
                ]
                for runtime_name in sorted(live):
                    configured_name, reference = describe_runtime_name(config, runtime_name)
                    if configured_name is not None and runtime_name != configured_name:
                        entries.append((configured_name, runtime_name, reference))
                    elif configured_name is None:
                        print(f"{reference} target=unknown runtime={runtime_name} "
                              f"present=True attached={live[runtime_name].attached_clients}")

            for configured_name, runtime_name, reference in entries:
                session = config.sessions[configured_name]
                state = live.get(runtime_name)
                target = config.targets[session.target]
                print(f"{reference} target={session.target} enabled={session.enabled and target.enabled} "
                      f"port={session.listen_port or '-'} runtime={runtime_name} "
                      f"present={state is not None} "
                      f"attached={state.attached_clients if state else 0} logging={session.logging}")
            return 0
        except (BackendError, GatewayError, OSError, ValueError) as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 1

    if args.command in {"session-open", "session-detach", "session-close", "session-list", "gateway-shell", "gateway-dispatch", "gateway-config", "session-archive", "session-log-status"}:
        try:
            if args.command == "gateway-config":
                print(render_listener_config(config, args.session, user=args.user,
                                             host_key=args.host_key), end="")
                return 0
            if args.command == "gateway-dispatch":
                return dispatch_request(config, args.session)
            if args.command == "gateway-shell":
                return dispatch_shell(config, args.session)
            if args.command == "session-open":
                if not (sys.stdin.isatty() and sys.stdout.isatty()):
                    raise GatewayError("session-open requires a terminal")
                return open_session(config, args.session)
            if args.command in {"session-archive", "session-log-status"}:
                _, runtime_name = resolve_session_reference(config, args.session)
                spec = LogSpec(config.hub.log_dir, config.log_settings)
                if args.command == "session-log-status":
                    for instance, status in TranscriptService.status(spec, runtime_name):
                        print(f"{instance} {status}")
                    return 0
                backend = create_backend(config.session_backend, config.hub.state_dir,
                                         require_running=config.hub.require_backend_service)
                clear_history = not args.no_clear
                if backend.coordinator.history is None:
                    if args.clear_screen:
                        raise LogError("selected runtime has no terminal scrollback to clear")
                    # dtach has no retained history; its default archive is storage-only.
                    clear_history = False
                for path in backend.coordinator.archive(
                    runtime_name, spec, clear_history=clear_history,
                    clear_screen=args.clear_screen,
                ):
                    print(path)
                    print(path.with_suffix(".txt"))
                return 0
            backend = create_backend(config.session_backend, config.hub.state_dir,
                                         require_running=config.hub.require_backend_service)
            if args.command == "session-list":
                for state in backend.list_sessions():
                    reference = session_reference_for_runtime(config, state.name)
                    print(f"{reference} runtime={state.name} attached={state.attached_clients}")
            elif args.command in {"session-detach", "session-close"}:
                _, runtime_name = resolve_session_reference(config, args.session)
                if args.command == "session-detach":
                    backend.detach(runtime_name)
                else:
                    backend.terminate(runtime_name)
            return 0
        except (BackendError, GatewayError, CredentialProviderError, LogError, ValueError, OSError) as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 1

    if args.command == "preflight":
        if args.timeout is not None and not 1 <= args.timeout <= 120:
            print("[FAIL] --timeout must be between 1 and 120 seconds", file=sys.stderr)
            return 2
        try:
            results = preflight_targets(
                config, target_name=args.target, timeout=args.timeout
            )
        except ValueError as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 2
        attempted = 0
        failed = 0
        for result in results:
            if result.status == "skipped":
                print(f"[SKIP] {result.target}: {result.detail}")
            elif result.status == "connected":
                attempted += 1
                print(f"[OK] {result.target}: {result.detail}")
            else:
                attempted += 1
                failed += 1
                print(f"[FAIL] {result.target}: {result.detail}")
        if attempted == 0:
            print("[WARN] no enabled targets were tested")
            return 2
        print(f"[SUMMARY] tested={attempted} connected={attempted - failed} failed={failed}")
        return 1 if failed else 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
