# SH-08 Windows Agent Forwarding

Code delivered; real Windows/MobaXterm and Linux OpenSSH integration acceptance is SH-09.

Hub-local and forwarded-agent modes are selected per target, not per client or automatic fallback. To keep both for one physical server, configure two target aliases and distinct session names/ports.

~~~toml
[credentials.providers.windows_agent]
type = "forwarded_agent"

[targets.gpu13-agent]
enabled = false # set true after filling real host and user
host = "CHANGE_ME"
user = "CHANGE_ME"
port = 22
credential_provider = "windows_agent"
# Optional public key selector, never a private key:
# identity_file = "~/.ssh/ssh-hub-manager/gpu13.pub"

[sessions.gpu13-agent]
target = "gpu13-agent"
listen_port = 2313
logging = true
~~~

Set the real target host/user, enable it, and independently provision the verified target known_hosts. Regenerate/restart only the corresponding listener after changing provider. The native sshd listener allows agent forwarding only for agent targets; TCP/Unix socket forwarding, X11, tunnels and arbitrary exec remain disabled. Hub-local listeners keep DisableForwarding yes.

On Windows, configure the OpenSSH agent and add the intended key (the service may require administrator setup). Example:

~~~powershell
Get-Service ssh-agent
ssh-add $env:USERPROFILE\.ssh\id_ed25519
ssh-add -l
ssh -A -p 2313 HUB_RUNTIME_USER@HUB_ADDRESS
~~~

Use a trusted Hub only. An agent-forwarded login grants the Hub account access to signing operations while the source connection lives; it does not copy the private key. Keep agent keys limited, prefer a dedicated key or destination constraints if supported, and verify both SSH trust hops. MobaXterm may use a separate agent implementation; enable agent forwarding and choose the correct key there. Its independent SFTP channel may consume the live reference registered by the shell, even if it does not request forwarding itself. If SFTP connects first it must provide an agent or a valid previously registered reference. The latest successful refresh for the same logical session wins; separate users/agents must use separate sessions. This is not a multi-tenant authorization boundary.

The Hub validates socket type, ownership and availability with bounded ssh-add -l probes (identity output suppressed). It stores a private reference under state_dir/agents/SESSION.socket, not key material. Transport uses explicit IdentityAgent and either IdentityFile=none or an operator-provided public selector. No password/local-key fallback; strict target host-key checking remains enabled. Agent identity availability is not proof of successful target authentication. Downstream ForwardAgent=no prevents exposing the forwarded agent to the target.

## Refresh and expiry

A new shell login with -A refreshes the session reference even if it attaches to an existing pane. A failed refresh cannot destroy an already authenticated shell. A new downstream authentication fails if its agent is missing/expired/empty. The source Windows connection must remain open until authentication completes. After disconnect the existing SSH shell can continue, but fresh SFTP or a new shell may fail until an agent is available again.

Local Hub administration, from an authorized login that itself has a forwarded agent:

~~~bash
ssh-hub agent-refresh gpu13-agent
ssh-hub agent-status gpu13-agent
ssh-hub preflight --target gpu13-agent
~~~

Preflight uses the current login's SSH_AUTH_SOCK, not a session registry. An explicit refresh from Windows while leaving the current terminal attached is possible using a separate restricted connection:

~~~powershell
ssh -A -T -p 2313 HUB_RUNTIME_USER@HUB_ADDRESS ssh-hub-agent-refresh-v1
~~~

Keep this connection open (do not use -n or close stdin) while the agent is required. It accepts no arbitrary commands, does not attach to or restart the shell, and holds the forwarding source until EOF/disconnect. The remote target shell cannot directly update a Hub-side socket and no agent is forwarded to it. A refreshed socket is used by subsequent new connections, not injected into running SSH processes. Existing shells can be reattached even when the last agent expired.

SH-09 acceptance: verify local key mode with Windows offline, real forwarded signing with no private key on Hub, initial/repeated login, SFTP separate channel and refresh, agent socket disappearance and no silent fallback, retained PID/cwd/env, restricted exec, and no downstream agent socket exposure. Validate MobaXterm forwarding implementation separately.
