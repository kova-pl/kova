import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "wasm" / "p2-host"))

from p2_host import Host
from contracts.authority.authority import Grant


def grant(allow=None, deny=()):
    return Grant.from_dict({
        "schema": "kovar.authority.grant/v1",
        "id": "wasi-test",
        "boundaries": ["wasi"],
        "allow": allow or {},
        "deny": list(deny),
    })


def host(**options):
    return Host(grant=options.pop("grant", grant()), **options)
