"""Fixed operation for an administrator-approved POSIX account. Only a public key is sent."""

import shlex

import asyncssh

# Keep file checks and the append on the same open descriptors. SFTP v3
# cannot reliably report hard links or lock against another installer.
_HELPER = r"""
import base64, fcntl, os, stat, sys

def check(fd, directory=False):
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError()
    if not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise ValueError()

def install():
    line = sys.stdin.buffer.read(128)
    kind, blob = line.split()
    data = base64.b64decode(blob, validate=True)
    if (kind != b'ssh-ed25519' or line != kind + b' ' + blob + b'\n'
            or len(data) != 51 or not data.startswith(b'\0\0\0\x0bssh-ed25519\0\0\0\x20')):
        raise ValueError()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if os.getcwd() != os.environ['HOME']:
        raise ValueError()
    home = os.open('.', flags)
    check(home, True)
    try:
        os.mkdir('.ssh', 0o700, dir_fd=home)
    except FileExistsError:
        pass
    ssh = os.open('.ssh', flags, dir_fd=home)
    check(ssh, True)
    fd = os.open('authorized_keys', os.O_RDWR | os.O_APPEND | os.O_CREAT |
                 os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=ssh)
    check(fd)
    fcntl.flock(fd, fcntl.LOCK_EX)
    check(fd)
    with os.fdopen(fd, 'rb', closefd=False) as stream:
        old = stream.read(1048577)
    if len(old) > 1048576:
        raise ValueError()
    for row in old.splitlines():
        # An options prefix (including quoted spaces) must never be bypassed.
        if not row.lstrip().startswith(b'#') and blob in row.split():
            return 'unchanged'
    addition = (b'\n' if old and not old.endswith(b'\n') else b'') + line
    if os.write(fd, addition) != len(addition):
        raise OSError()
    os.fsync(fd)
    os.fsync(ssh)
    os.fsync(home)
    return 'added'

try:
    print(install())
except Exception:
    sys.exit(1)
"""

COMMAND = "python3 -I -S -c " + shlex.quote(_HELPER)


async def install(connection, public: bytes) -> str:
    async with connection.create_process(COMMAND, encoding=None, stderr=asyncssh.DEVNULL) as proc:
        proc.stdin.write(public)
        proc.stdin.write_eof()
        output = b""
        while len(output) <= 10:
            chunk = await proc.stdout.read(11 - len(output))
            if not chunk:
                break
            output += chunk
        if output not in (b"added\n", b"unchanged\n"):
            raise ValueError("invalid installer reply")
        await proc.wait_closed()
        if proc.exit_status != 0:
            raise ValueError("installation unconfirmed")
        return output.decode("ascii").strip()


class OneShotClient(asyncssh.SSHClient):
    """Supply only the selected credential, once, after server key verification."""

    def __init__(self, password=None, key=None):
        self.password = password
        self.key = key
        self.offered = False

    def password_auth_requested(self):
        if self.password is not None and not self.offered:
            self.offered = True
            read, self.password = self.password, None
            return read()
        return None

    def public_key_auth_requested(self):
        if self.key is not None and not self.offered:
            self.offered = True
            key, self.key = self.key, None
            return [key]
        return None


def connect(target, pin, client):
    password = client.password is not None
    return asyncssh.connect(
        target.host, target.port, username=target.user, client_factory=lambda: client,
        known_hosts=([pin.public_key], [], []), config=None,
        agent_path=None, agent_forwarding=False, client_keys=None,
        gss_auth=False, gss_kex=False, host_based_auth=False, kbdint_auth=False,
        preferred_auth=["password" if password else "publickey"],
        password_auth=password, public_key_auth=not password,
        connect_timeout=target.connect_timeout, login_timeout=target.connect_timeout)
