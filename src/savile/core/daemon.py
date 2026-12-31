"""Background macOS LaunchAgent daemon management for SAVILE vault auto-sync."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from git import Repo, exc

from savile.core.harness import capture_from_harnesses, deploy_to_harnesses
from savile.core.identity import audit_vault_identities

DAEMON_LABEL = "dev.savile.sync"
SAVILE_STATE_DIR = Path.home() / ".savile"
DAEMON_STATUS_FILE = SAVILE_STATE_DIR / "daemon-status.json"
DAEMON_LOG_FILE = SAVILE_STATE_DIR / "daemon.log"


def get_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{DAEMON_LABEL}.plist"


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_savile_command(vault_path: Path) -> list[str]:
    venv_bin = vault_path / ".venv" / "bin" / "savile"
    if venv_bin.exists():
        return [str(venv_bin)]
    uv_bin = shutil.which("uv")
    if uv_bin:
        return [uv_bin, "run", "--directory", str(vault_path), "savile"]
    return [sys.executable, "-m", "savile.cli"]


def build_launch_agent_plist(
    vault_path: Path,
    interval_seconds: int = 900,
    auto_capture: bool = True,
    auto_push: bool = True,
) -> dict[str, Any]:
    """Construct the macOS launchd property list dictionary for background sync."""
    resolved_vault = vault_path.resolve()
    cmd = _resolve_savile_command(resolved_vault) + [
        "daemon",
        "run-once",
        "--vault",
        str(resolved_vault),
    ]
    if not auto_capture:
        cmd.append("--no-capture")
    if not auto_push:
        cmd.append("--no-push")

    home = Path.home()
    env_path = f"/opt/homebrew/bin:/usr/local/bin:{home}/.local/bin:/usr/bin:/bin"
    return {
        "Label": DAEMON_LABEL,
        "ProgramArguments": cmd,
        "WorkingDirectory": str(resolved_vault),
        "StartInterval": int(interval_seconds),
        "RunAtLoad": True,
        "StandardOutPath": str(DAEMON_LOG_FILE),
        "StandardErrorPath": str(DAEMON_LOG_FILE),
        "EnvironmentVariables": {
            "PATH": env_path,
            "HOME": str(home),
        },
    }


def install_launch_agent(
    vault_path: Path,
    interval_seconds: int = 900,
    auto_capture: bool = True,
    auto_push: bool = True,
    load: bool = True,
) -> Path:
    """Write and optionally load the macOS LaunchAgent plist."""
    SAVILE_STATE_DIR.mkdir(parents=True, exist_ok=True)
    plist_path = get_plist_path()
    plist_path.parent.mkdir(parents=True, exist_ok=True)

    payload = build_launch_agent_plist(
        vault_path=vault_path,
        interval_seconds=interval_seconds,
        auto_capture=auto_capture,
        auto_push=auto_push,
    )
    with open(plist_path, "wb") as f:
        plistlib.dump(payload, f)

    if load and sys.platform == "darwin":
        uid = os.getuid()
        domain = f"gui/{uid}"
        subprocess.run(
            ["launchctl", "bootout", domain, str(plist_path)],
            check=False,
            capture_output=True,
            text=True,
        )
        proc = subprocess.run(
            ["launchctl", "bootstrap", domain, str(plist_path)],
            check=False,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"launchctl bootstrap failed: {proc.stderr.strip()}")

    return plist_path


def uninstall_launch_agent(unload: bool = True) -> bool:
    """Unload and delete the macOS LaunchAgent plist if installed."""
    plist_path = get_plist_path()
    if unload and sys.platform == "darwin" and plist_path.exists():
        uid = os.getuid()
        subprocess.run(
            ["launchctl", "bootout", f"gui/{uid}", str(plist_path)],
            check=False,
            capture_output=True,
            text=True,
        )
    if plist_path.exists():
        plist_path.unlink()
        return True
    return False


def get_daemon_status() -> dict[str, Any]:
    """Return installation state, launchd status, and last heartbeat from ~/.savile/daemon-status.json."""
    plist_path = get_plist_path()
    installed = plist_path.exists()
    loaded = False
    if installed and sys.platform == "darwin":
        uid = os.getuid()
        proc = subprocess.run(
            ["launchctl", "print", f"gui/{uid}/{DAEMON_LABEL}"],
            check=False,
            capture_output=True,
            text=True,
        )
        loaded = proc.returncode == 0

    last_run = None
    if DAEMON_STATUS_FILE.is_file():
        try:
            last_run = json.loads(DAEMON_STATUS_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            last_run = None

    return {
        "label": DAEMON_LABEL,
        "installed": installed,
        "loaded": loaded,
        "plist_path": str(plist_path),
        "log_path": str(DAEMON_LOG_FILE),
        "last_run": last_run,
    }


def _write_daemon_status(payload: dict[str, Any]) -> None:
    SAVILE_STATE_DIR.mkdir(parents=True, exist_ok=True)
    DAEMON_STATUS_FILE.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def run_daemon_cycle(
    vault_path: Path,
    auto_capture: bool = True,
    auto_push: bool = True,
) -> dict[str, Any]:
    """Execute one background sync cycle: capture -> audit -> pull -> deploy -> commit/push."""
    resolved_vault = vault_path.resolve()
    result: dict[str, Any] = {
        "timestamp": _utc_now(),
        "vault": str(resolved_vault),
        "status": "ok",
        "capture": None,
        "deploy": None,
        "git": {"pulled": False, "committed": False, "pushed": False, "error": None},
        "identity_violations": [],
    }

    try:
        if auto_capture:
            result["capture"] = capture_from_harnesses(resolved_vault, dry_run=False)

        violations = audit_vault_identities(resolved_vault)
        if violations:
            result["identity_violations"] = [v.to_dict() for v in violations]
            result["status"] = "blocked_identity_violation"
            _write_daemon_status(result)
            return result

        # Git pull/push if vault is a git repository
        if (resolved_vault / ".git").exists():
            repo = Repo(str(resolved_vault))
            has_origin = any(r.name == "origin" for r in repo.remotes)

            if has_origin:
                try:
                    repo.git.pull("--rebase", "--autostash", "origin", repo.active_branch.name)
                    result["git"]["pulled"] = True
                except exc.GitCommandError as e:
                    result["git"]["error"] = f"pull failed: {e!s}"

            result["deploy"] = deploy_to_harnesses(resolved_vault, dry_run=False)

            if auto_push:
                repo.git.add(all=True)
                if repo.is_dirty(index=True, working_tree=True) or repo.untracked_files:
                    ts = _utc_now()
                    repo.index.commit(f"chore(savile): background harness sync {ts}")
                    result["git"]["committed"] = True
                if has_origin and result["git"]["committed"]:
                    try:
                        repo.remotes.origin.push(repo.active_branch.name)
                        result["git"]["pushed"] = True
                    except exc.GitCommandError as e:
                        result["git"]["error"] = f"push failed: {e!s}"
        else:
            result["deploy"] = deploy_to_harnesses(resolved_vault, dry_run=False)

    except (OSError, RuntimeError, ValueError, exc.GitError) as e:
        result["status"] = "error"
        result["error"] = str(e)

    _write_daemon_status(result)
    return result
