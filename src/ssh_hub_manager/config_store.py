"""Read a versioned TOML snapshot without touching the runtime or credentials."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from .config import parse_config
from .models import HubConfig


@dataclass(frozen=True, slots=True)
class Snapshot:
    config: HubConfig
    revision: str


def read(path: Path) -> Snapshot:
    source = path.expanduser().resolve(strict=False)
    data = source.read_bytes()
    return Snapshot(parse_config(data, source), sha256(data).hexdigest())
