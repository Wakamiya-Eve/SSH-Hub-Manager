# systemd deployment

A service unit will be added after the gateway has a runnable entry point. The service should run as a dedicated unprivileged account, use explicit configuration/state directories, and restart on failure without silently replaying user commands.
