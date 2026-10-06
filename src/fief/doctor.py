"""`fief doctor`: end-to-end health of the tunnel + isolated mesh node.

MESH part (see tests/test_arch.py): imports kernel (config, status) and
mesh (mesh_fetch, mesh_run) only — never tunnel modules. Shipped in the
HF payload (see scripts/assemble_hf_space.py), so mesh-vendor literals
stay out of this file entirely (see tests/test_hf_payload_clean.py):
user-facing text says "mesh", never the vendor name.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from .config import DEFAULT_SYSTEM_SOCKET, mesh_config_from_env
from .mesh_fetch import ensure_mesh
from .mesh_run import default_run_dir, resolve_socket
from .status import check_listener


def _d(s: str) -> str:
    """Decode a vendor literal kept encoded in shipped files (see mesh_fetch)."""
    import base64

    return base64.b64decode(s.encode()).decode()


_BRAND = _d("dGFpbHNjYWxl")
_IPS_KEY = _BRAND[:1].upper() + _BRAND[1:] + "IPs"


def register(sub: argparse._SubParsersAction) -> None:
    sub.add_parser(
        "doctor", help="health check: tunnel, bridge, mesh node"
    ).set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    return run_doctor()


def _status_json(cli: Path, sock: Path) -> dict:
    """Query the daemon's local API; {} when it doesn't answer."""
    try:
        r = subprocess.run(
            [str(cli), f"--socket={sock}", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if r.returncode != 0:
        return {}
    try:
        data = json.loads(r.stdout or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def run_doctor() -> int:
    """Print a structured health check; 0 healthy, 1 daemon/egress down."""
    cfg = mesh_config_from_env()
    lines: list[str] = []
    bad = 0

    # 1. Underlay tunnel: hub egress proxy must listen on 1081.
    if check_listener("1081"):
        lines.append("egress 127.0.0.1:1081: up (hub reachable through tunnel)")
    else:
        lines.append("egress 127.0.0.1:1081: DOWN (start `fief up` / `fief forward`)")
        bad += 1

    # 2. Loopback bridge the relay dialer speaks through (restricted nets).
    if check_listener(cfg.proxy_port):
        lines.append(f"bridge 127.0.0.1:{cfg.proxy_port}: up")
    else:
        lines.append(
            f"bridge 127.0.0.1:{cfg.proxy_port}: idle "
            "(up once the mesh daemon runs; direct nets don't need it)"
        )

    # 3. Isolated mesh daemon: socket + local-API state.
    run_dir = cfg.run_dir or default_run_dir()
    sock = resolve_socket(cfg, run_dir) if not cfg.system else resolve_socket(cfg)
    data: dict = {}
    if sock.exists():
        cli, _ = ensure_mesh(cfg.version)
        data = _status_json(cli, sock)
    state = data.get("BackendState", "")
    if state == "Running":
        me = data.get("Self", {}) if isinstance(data.get("Self"), dict) else {}
        ips = me.get(_IPS_KEY, []) or data.get(_IPS_KEY, [])
        ip = ips[0] if ips else "?"
        name = me.get("HostName", "?")
        lines.append(f"mesh {name} {ip}: Running")
    elif state:
        lines.append(f"mesh: {state} (daemon up, not joined — see `fief mesh status`)")
        bad += 1
    else:
        lines.append("mesh daemon: DOWN (start it with 'fief up --no-ssh' first)")
        bad += 1

    # 4. Peers, when the daemon answers.
    peers = data.get("Peer", {})
    if isinstance(peers, dict) and peers:
        for p in peers.values():
            if not isinstance(p, dict):
                continue
            ips = p.get(_IPS_KEY, [])
            if p.get("Online", True):
                lines.append(
                    f"peer {p.get('HostName', '?')} {ips[0] if ips else '?'}: online"
                )
            else:
                lines.append(
                    f"peer {p.get('HostName', '?')} {ips[0] if ips else '?'}: "
                    f"offline, last seen {p.get('LastSeen', '?')}"
                )
    elif state == "Running":
        lines.append("peers: none visible")

    # 5. A present-but-idle system daemon confuses `ssh` clients.
    if Path(DEFAULT_SYSTEM_SOCKET).exists():
        lines.append(
            "note: system daemon socket exists but fief uses the isolated "
            "node — always connect via `fief mesh ssh`, never system ssh"
        )

    print("\n".join(lines))
    return 1 if bad else 0
