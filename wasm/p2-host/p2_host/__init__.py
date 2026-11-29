"""Host implementation for the repository's pinned WASI Preview 2 worlds."""

from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))
try:
    from .core import HostState
finally:
    sys.path.pop(0)

from .cli import Cli, CliConfig
from .clocks import Clocks
from .filesystem import Filesystem
from .http import Http
from .io import Io


class Host(HostState):
    def __init__(self, *, grant, manifest=None, auditor=None, cli=None, preopens=(),
                 fs_handle_limit=128, transport=None, http_body_limit=8 * 1024 * 1024):
        super().__init__(grant=grant, manifest=manifest, auditor=auditor)
        self.io = Io(self)
        self.cli = Cli(self, cli if cli is not None else CliConfig())
        self.clocks = Clocks(self.io)
        self.fs = Filesystem(self, preopens, fs_handle_limit)
        self.http = Http(self, transport, http_body_limit)
