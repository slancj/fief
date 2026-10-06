"""`fief service`: Linux systemd-user background service for `fief up`.

Why this exists: `fief up` is a foreground supervisor (tunnel thread +
mesh join). Closing the terminal or sleeping the laptop drops the whole
network. This module generates a user-level systemd unit that runs the
same flow in the background, restarts it on failure, and starts it on
login — no terminal tab required.

Linux only (systemd --user). Other platforms fail plainly.

Layout (all under the user's config home, no root):

- unit: ``~/.config/systemd/user/fief.service`` (``WantedBy=default.target``)
- env:  ``~/.config/fief/fief.env`` (systemd ``EnvironmentFile``, mode 600)

The env file is a snapshot of the relevant ``fief`` vars at install
time (after ``.env``/sops resolution), so the service survives reboots
without depending on the shell's cwd. ``ExecStart`` reuses the current
interpreter (``sys.executable -m fief up ...``), so venv installs keep
working. ``--system``/``--no-ssh``/``--socket`` mirror ``fief up``.

Kernel module (see tests/test_arch.py): stdlib + config/store/log only,
never tunnel or mesh parts — install time only shells out to
``systemctl``/``loginctl``/``journalctl``.
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

from .config import KNOWN_VARS, ensure_local_env
from .log import LogBuffer

LOG = LogBuffer()

UNIT_NAME = "fief.service"
ENV_REL = Path("fief") / "fief.env"
UNIT_REL = Path("systemd") / "user" / UNIT_NAME


def register(sub: argparse._SubParsersAction) -> None:
    svc = sub.add_parser("service", help="background service (systemd user unit)")
    svc_sub = svc.add_subparsers(dest="service_cmd", required=True)
    install = svc_sub.add_parser("install", help="install + start the user unit")
    install.add_argument(
        "--no-ssh",
        action="store_true",
        help="skip the 2222 sshd forward; same as FIEF_NO_SSH=1",
    )
    install.add_argument(
        "--system",
        action="store_true",
        help="drive the system daemon (reuse its login, no new node)",
    )
    install.add_argument("--socket", default="", help="daemon socket (system mode)")
    install.set_defaults(func=run)
    uninstall = svc_sub.add_parser("uninstall", help="stop + remove the user unit")
    uninstall.add_argument(
        "--purge",
        action="store_true",
        help="also delete the snapshotted env file (secrets)",
    )
    uninstall.set_defaults(func=run)
    svc_sub.add_parser("status", help="show unit state").set_defaults(func=run)
    logs = svc_sub.add_parser("logs", help="show unit logs (journalctl)")
    logs.add_argument(
        "-f", "--follow", action="store_true", help="stream logs (journalctl -f)"
    )
    logs.add_argument(
        "-n", "--lines", default="50", help="lines of log to show (default 50)"
    )
    logs.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    if args.service_cmd == "install":
        return cmd_install(no_ssh=args.no_ssh, system=args.system, socket=args.socket)
    if args.service_cmd == "uninstall":
        return cmd_uninstall(purge=args.purge)
    if args.service_cmd == "status":
        return cmd_status()
    return cmd_logs(follow=args.follow, lines=args.lines)


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def systemctl_bin() -> str | None:
    return shutil.which("systemctl")


def config_home() -> Path:
    override = os.environ.get("XDG_CONFIG_HOME", "")
    if override:
        return Path(override)
    return Path.home() / ".config"


def unit_path(home: Path | None = None) -> Path:
    return (home or config_home()) / UNIT_REL


def env_path(home: Path | None = None) -> Path:
    return (home or config_home()) / ENV_REL


def resolve_exec() -> list[str]:
    """Interpreter-pinned entry: the venv python running this install."""
    return [sys.executable, "-m", "fief"]


def build_exec_args(
    no_ssh: bool = False, system: bool = False, socket: str = ""
) -> list[str]:
    args = ["up"]
    if no_ssh:
        args.append("--no-ssh")
    if system:
        args.append("--system")
    if socket:
        args += ["--socket", socket]
    return args


def _quote_value(value: str) -> str:
    """Double-quote style valid for systemd EnvironmentFile (and shells).

    Secrets in practice are ``user:pass`` / ``tskey-...`` / URLs (no
    quotes or newlines); anything outside a safe bare token gets
    double-quoted with backslash/quote escapes. Newlines are refused —
    neither systemd nor dotenv handles them inline.
    """
    if "\n" in value or "\r" in value:
        raise ValueError("env value contains a newline (refusing)")
    if value and all(c.isalnum() or c in "_@+/:.,=-" for c in value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_env_content(snapshot: Mapping[str, str]) -> str:
    lines = ["# generated by `fief service install` — DO NOT COMMIT"]
    for key in sorted(snapshot):
        lines.append(f"{key}={_quote_value(snapshot[key])}")
    return "\n".join(lines) + "\n"


def build_unit(exec_cmd: list[str], env_file: Path) -> str:
    return (
        "[Unit]\n"
        "Description=fief up (tunnel + mesh, background service)\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={shlex.join(exec_cmd)}\n"
        f"EnvironmentFile={env_file}\n"
        "WorkingDirectory=%h\n"
        "Restart=always\n"
        "RestartSec=10\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def snapshot_env() -> dict[str, str]:
    """Current fief vars (env wins, then .env file): the service's env."""
    ensure_local_env()
    return {key: os.environ[key] for key in KNOWN_VARS if os.environ.get(key, "")}


def _run(
    cmd: list[str],
    emit: Callable[[str], None],
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, capture_output=capture, text=True, check=False)
    if capture and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        if detail:
            emit(f"{cmd[0]} {' '.join(cmd[1:])}: {detail[-1][:200]}")
    return proc


def cmd_install(
    no_ssh: bool = False,
    system: bool = False,
    socket: str = "",
    log: Callable[[str], None] | None = None,
    home: Path | None = None,
) -> int:
    """Write env snapshot + unit, enable linger, enable --now. Idempotent."""
    emit = log or LOG.log
    if not is_linux():
        print("fief service is Linux-only (systemd --user); nothing installed")
        return 2
    systemctl = systemctl_bin()
    if systemctl is None:
        print("systemctl not found (systemd is required for fief service)")
        return 2

    snap = snapshot_env()
    if not system:
        if not snap.get("CHISEL_AUTH"):
            print(
                "CHISEL_AUTH not found (env, .env, or sops secrets.yaml) — "
                "run `fief config export --node laptop > .env` first "
                "(or install with --system for keyless system-daemon mode)"
            )
            return 2
        if not snap.get("FIEF_MESH_KEY"):
            print(
                "FIEF_MESH_KEY not found — mint a reusable key and store it "
                "(env/`.env`/secrets.yaml), or install with --system "
                "to reuse the system login instead"
            )
            return 2

    base = home or config_home()
    env_file = base / ENV_REL
    unit_file = base / UNIT_REL
    try:
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text(build_env_content(snap))
        env_file.chmod(0o600)
    except (OSError, ValueError) as exc:
        print(f"could not write {env_file} ({exc})")
        return 1
    exec_cmd = [*resolve_exec(), *build_exec_args(no_ssh, system, socket)]
    try:
        unit_file.parent.mkdir(parents=True, exist_ok=True)
        unit_file.write_text(build_unit(exec_cmd, env_file))
    except OSError as exc:
        print(f"could not write {unit_file} ({exc})")
        return 1

    emit(f"wrote {unit_file}")
    emit(f"wrote {env_file} ({len(snap)} vars)")
    rc = 0
    if _run([systemctl, "--user", "daemon-reload"], emit).returncode != 0:
        rc = 1
    linger = shutil.which("loginctl")
    if linger is not None:
        user = os.environ.get("USER", "")
        r = _run(
            [linger, "enable-linger", user] if user else [linger, "enable-linger"], emit
        )
        if r.returncode != 0:
            emit("linger not enabled (login at boot still starts the service)")
    if _run([systemctl, "--user", "enable", "--now", UNIT_NAME], emit).returncode != 0:
        print(f"enable failed (see `systemctl --user status {UNIT_NAME}`)")
        return 1
    print(f"service installed: {unit_file} (env: {env_file})")
    return rc


def cmd_uninstall(
    purge: bool = False,
    log: Callable[[str], None] | None = None,
    home: Path | None = None,
) -> int:
    """Stop + disable the unit, remove it (env kept unless --purge)."""
    emit = log or LOG.log
    if not is_linux():
        print("fief service is Linux-only (systemd --user); nothing to remove")
        return 2
    systemctl = systemctl_bin()
    base = home or config_home()
    unit_file = base / UNIT_REL
    env_file = base / ENV_REL
    if systemctl is not None:
        _run([systemctl, "--user", "disable", "--now", UNIT_NAME], emit)
        _run([systemctl, "--user", "daemon-reload"], emit)
    else:
        emit("systemctl not found; removing the unit file only")
    try:
        unit_file.unlink(missing_ok=True)
    except OSError as exc:
        print(f"could not remove {unit_file} ({exc})")
        return 1
    if purge:
        try:
            env_file.unlink(missing_ok=True)
        except OSError as exc:
            print(f"could not remove {env_file} ({exc})")
            return 1
        print(f"service removed (unit + env): {unit_file}")
    else:
        print(f"service removed: {unit_file} (env kept: {env_file})")
    return 0


def _systemctl_show(systemctl: str, *args: str) -> str:
    try:
        r = subprocess.run(
            [systemctl, "--user", *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if r.returncode != 0:
        return (r.stdout or "").strip() or "inactive"
    return (r.stdout or "").strip() or "unknown"


def cmd_status(
    log: Callable[[str], None] | None = None,
    home: Path | None = None,
) -> int:
    """Print unit/env paths plus active/enabled state; 0 iff active."""
    emit = log or LOG.log
    base = home or config_home()
    unit_file = base / UNIT_REL
    env_file = base / ENV_REL
    if not unit_file.exists():
        print(f"service not installed (no {unit_file}; run `fief service install`)")
        return 1
    systemctl = systemctl_bin()
    if systemctl is None or not is_linux():
        print(f"unit: {unit_file}\nstatus: unknown (systemctl unavailable)")
        return 1
    active = _systemctl_show(systemctl, "is-active", UNIT_NAME)
    enabled = _systemctl_show(systemctl, "is-enabled", UNIT_NAME)
    emit(f"unit: {unit_file}")
    emit(f"env: {env_file}")
    emit(f"active: {active}")
    emit(f"enabled: {enabled}")
    print(f"unit: {unit_file}\nenv: {env_file}\nactive: {active}\nenabled: {enabled}")
    return 0 if active == "active" else 1


def cmd_logs(
    follow: bool = False,
    lines: str = "50",
    log: Callable[[str], None] | None = None,
) -> int:
    """Stream/tail the unit's journal. Inherits stdio so -f streams live."""
    emit = log or LOG.log
    journal = shutil.which("journalctl")
    if journal is None or not is_linux():
        emit("journalctl not found (systemd is required for fief service logs)")
        return 2
    cmd = [journal, "--user", "-u", UNIT_NAME, "-n", str(lines)]
    if follow:
        cmd.append("-f")
    try:
        return subprocess.run(cmd, check=False).returncode
    except OSError as exc:
        emit(f"journalctl failed to start ({exc})")
        return 127
