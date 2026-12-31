"""Multi-harness skill, subagent, command, and plugin lifecycle management for SAVILE."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from savile.core.identity import audit_text_for_human_identity, is_human_name_slug
from savile.core.protocol import extract_frontmatter

HARNESS_MANIFEST_NAME = "harness.yaml"
HARNESS_LOCK_NAME = "harness.lock.yaml"
IGNORED_NAMES = frozenset({".DS_Store", "__pycache__", ".git", ".pytest_cache", ".ruff_cache"})

DEFAULT_HARNESS_TARGETS: dict[str, dict[str, str]] = {
    "opencode": {
        "skills": "~/.config/opencode/skills",
        "agents": "~/.config/opencode/agents",
        "commands": "~/.config/opencode/commands",
        "config": "~/.config/opencode/opencode.json",
    },
    "agents": {
        "skills": "~/.agents/skills",
        "lockfile": "~/.agents/.skill-lock.json",
    },
    "claude": {
        "skills": "~/.claude/skills",
    },
    "gemini": {
        "skills": "~/.gemini/skills",
        "agents": "~/.gemini/agents",
    },
}


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _expand(path_str: str) -> Path:
    return Path(path_str).expanduser()


def _safe_child(root: Path, *parts: str) -> Path:
    resolved_root = root.resolve()
    target = resolved_root.joinpath(*parts).resolve()
    if not target.is_relative_to(resolved_root):
        raise ValueError(f"Path traversal blocked for parts={parts!r} under {resolved_root}")
    return target


def compute_path_sha256(path: Path) -> str:
    """Compute a deterministic SHA-256 digest for a file or directory tree."""
    digest = hashlib.sha256()
    if path.is_file():
        digest.update(path.read_bytes())
        return digest.hexdigest()

    if not path.is_dir():
        return ""

    entries: list[Path] = []
    for child in sorted(path.rglob("*")):
        if any(part in IGNORED_NAMES for part in child.relative_to(path).parts):
            continue
        if child.is_file():
            entries.append(child)

    for file_path in entries:
        rel = file_path.relative_to(path).as_posix().encode("utf-8")
        digest.update(rel + b"\0")
        digest.update(file_path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def bump_semver(version: str, part: str = "patch") -> str:
    """Increment a semantic version string (major.minor.patch)."""
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)$", str(version).strip())
    if not match:
        major, minor, patch = 1, 0, 0
    else:
        major, minor, patch = (int(match.group(1)), int(match.group(2)), int(match.group(3)))

    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    if part == "patch":
        return f"{major}.{minor}.{patch + 1}"
    raise ValueError(f"Unsupported semver part '{part}'. Must be 'major', 'minor', or 'patch'.")


def load_harness_manifest(vault_path: Path) -> dict[str, Any]:
    """Load harness.yaml from the vault, merging defaults for missing harness target paths."""
    manifest_path = vault_path / HARNESS_MANIFEST_NAME
    if manifest_path.exists():
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    else:
        raw = {}

    harnesses = {}
    raw_harnesses = raw.get("harnesses") or {}
    for h_name, defaults in DEFAULT_HARNESS_TARGETS.items():
        merged = dict(defaults)
        if isinstance(raw_harnesses.get(h_name), dict):
            merged.update(raw_harnesses[h_name])
        harnesses[h_name] = merged

    return {
        "schema_version": raw.get("schema_version", 1),
        "vault_name": raw.get("vault_name", vault_path.name),
        "harnesses": harnesses,
        "skill_targets": raw.get("skill_targets") or {},
        "git_skills": raw.get("git_skills") or [],
        "upstream_skill_packs": raw.get("upstream_skill_packs") or [],
        "plugins": raw.get("plugins") or {},
        "exclude_skills": set(raw.get("exclude_skills") or []),
        "daemon": raw.get("daemon")
        or {"interval_seconds": 900, "auto_capture": True, "auto_push": True},
    }


def load_lockfile(vault_path: Path) -> dict[str, Any]:
    """Load harness.lock.yaml tracking versions and content hashes."""
    lock_path = vault_path / HARNESS_LOCK_NAME
    if not lock_path.exists():
        return {"schema_version": 1, "updated_at": _utc_now(), "skills": {}, "agents": {}, "commands": {}}
    data = yaml.safe_load(lock_path.read_text(encoding="utf-8")) or {}
    data.setdefault("schema_version", 1)
    data.setdefault("skills", {})
    data.setdefault("agents", {})
    data.setdefault("commands", {})
    return data


def save_lockfile(vault_path: Path, lock_data: dict[str, Any]) -> Path:
    lock_data["updated_at"] = _utc_now()
    lock_path = vault_path / HARNESS_LOCK_NAME
    lock_path.write_text(yaml.safe_dump(lock_data, sort_keys=True), encoding="utf-8")
    return lock_path


def _load_upstream_locked_skill_names(manifest: dict[str, Any]) -> set[str]:
    """Return skill names managed by upstream ~/.agents/.skill-lock.json."""
    lock_str = manifest["harnesses"].get("agents", {}).get("lockfile")
    if not lock_str:
        return set()
    lock_path = _expand(lock_str)
    if not lock_path.is_file():
        return set()
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        skills = data.get("skills", {})
        if isinstance(skills, dict):
            return set(skills.keys())
    except (OSError, json.JSONDecodeError):
        return set()
    return set()


def _git_skill_names(manifest: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for entry in manifest.get("git_skills", []):
        if isinstance(entry, dict):
            if entry.get("name"):
                names.add(str(entry["name"]))
            for child in entry.get("skill_names") or []:
                names.add(str(child))
    return names


def _copy_tree_clean(src: Path, dst: Path) -> None:
    """Replace destination directory atomically with a clean copy of src."""
    if dst.is_symlink():
        dst.unlink()
    elif dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns(*IGNORED_NAMES),
        symlinks=False,
    )


def _audit_dir_markdown(src_dir: Path, label: str, slug: str) -> list[str]:
    errors: list[str] = []
    for md_file in sorted(src_dir.rglob("*.md")):
        if md_file.name.startswith("."):
            continue
        rel = f"{label}/{md_file.relative_to(src_dir).as_posix()}"
        check_slug = slug if md_file.name == "SKILL.md" else None
        content = md_file.read_text(encoding="utf-8", errors="ignore")
        for v in audit_text_for_human_identity(content, rel, check_slug=check_slug):
            errors.append(f"{v.path}:{v.line} [{v.rule}] {v.snippet}")
    return errors


def _default_targets_for_skill(skill_name: str, manifest: dict[str, Any], lock: dict[str, Any]) -> list[str]:
    configured = manifest.get("skill_targets", {}).get(skill_name)
    if configured:
        return list(configured)
    locked = lock.get("skills", {}).get(skill_name, {}).get("targets")
    if locked:
        return list(locked)
    return ["agents"]


def get_harness_status(vault_path: Path) -> dict[str, Any]:
    """Compare vault skills/agents/commands/plugins against live harness directories."""
    manifest = load_harness_manifest(vault_path)
    lock = load_lockfile(vault_path)
    upstream_locked = _load_upstream_locked_skill_names(manifest)
    git_skill_names = _git_skill_names(manifest)
    excluded = manifest["exclude_skills"] | upstream_locked | git_skill_names

    skills_report: dict[str, Any] = {}
    vault_skills_dir = vault_path / "skills"
    vault_skill_names: set[str] = set()
    if vault_skills_dir.exists():
        for entry in sorted(vault_skills_dir.iterdir()):
            if entry.is_dir() and not entry.name.startswith(".") and (entry / "SKILL.md").is_file():
                vault_skill_names.add(entry.name)
                vault_hash = compute_path_sha256(entry)
                targets = _default_targets_for_skill(entry.name, manifest, lock)
                target_states: dict[str, str] = {}
                for harness_name in targets:
                    skills_root_str = manifest["harnesses"].get(harness_name, {}).get("skills")
                    if not skills_root_str:
                        target_states[harness_name] = "unconfigured"
                        continue
                    live_dir = _expand(skills_root_str) / entry.name
                    if not live_dir.exists():
                        target_states[harness_name] = "missing_local"
                    else:
                        live_hash = compute_path_sha256(live_dir)
                        target_states[harness_name] = "in_sync" if live_hash == vault_hash else "drifted"

                locked_meta = lock.get("skills", {}).get(entry.name, {})
                skills_report[entry.name] = {
                    "version": locked_meta.get("version", "1.0.0"),
                    "vault_sha256": vault_hash[:12],
                    "targets": target_states,
                }

    # Detect untracked local skills across harnesses
    untracked_local_skills: dict[str, list[str]] = {}
    for harness_name, cfg in manifest["harnesses"].items():
        skills_root_str = cfg.get("skills")
        if not skills_root_str:
            continue
        skills_root = _expand(skills_root_str)
        if not skills_root.exists():
            continue
        for entry in sorted(skills_root.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            if not (entry / "SKILL.md").is_file():
                continue
            if entry.name in vault_skill_names or entry.name in excluded:
                continue
            untracked_local_skills.setdefault(entry.name, []).append(harness_name)

    # Agents report
    agents_report: dict[str, Any] = {}
    vault_agents_dir = vault_path / "agents"
    if vault_agents_dir.exists():
        for harness_dir in sorted(vault_agents_dir.iterdir()):
            if not harness_dir.is_dir() or harness_dir.name.startswith("."):
                continue
            harness_name = harness_dir.name
            live_root_str = manifest["harnesses"].get(harness_name, {}).get("agents")
            for agent_file in sorted(harness_dir.glob("*.md")):
                key = f"{harness_name}/{agent_file.stem}"
                vault_hash = compute_path_sha256(agent_file)
                if not live_root_str:
                    state = "unconfigured"
                else:
                    live_file = _expand(live_root_str) / agent_file.name
                    if not live_file.is_file():
                        state = "missing_local"
                    else:
                        state = "in_sync" if compute_path_sha256(live_file) == vault_hash else "drifted"
                agents_report[key] = {
                    "version": lock.get("agents", {}).get(key, {}).get("version", "1.0.0"),
                    "vault_sha256": vault_hash[:12],
                    "status": state,
                }

    # Commands report
    commands_report: dict[str, Any] = {}
    vault_commands_dir = vault_path / "commands"
    if vault_commands_dir.exists():
        for harness_dir in sorted(vault_commands_dir.iterdir()):
            if not harness_dir.is_dir() or harness_dir.name.startswith("."):
                continue
            harness_name = harness_dir.name
            live_root_str = manifest["harnesses"].get(harness_name, {}).get("commands")
            for cmd_file in sorted(harness_dir.rglob("*.md")):
                rel = cmd_file.relative_to(harness_dir).as_posix()
                key = f"{harness_name}/{rel}"
                vault_hash = compute_path_sha256(cmd_file)
                if not live_root_str:
                    state = "unconfigured"
                else:
                    live_file = _expand(live_root_str) / rel
                    if not live_file.is_file():
                        state = "missing_local"
                    else:
                        state = "in_sync" if compute_path_sha256(live_file) == vault_hash else "drifted"
                commands_report[key] = {
                    "version": lock.get("commands", {}).get(key, {}).get("version", "1.0.0"),
                    "vault_sha256": vault_hash[:12],
                    "status": state,
                }

    # Plugins & git_skills status
    plugins_report = list_plugins_status(vault_path)

    return {
        "vault": str(vault_path),
        "skills": skills_report,
        "untracked_local_skills": untracked_local_skills,
        "agents": agents_report,
        "commands": commands_report,
        "plugins": plugins_report,
        "upstream_locked_count": len(upstream_locked),
    }


def list_plugins_status(vault_path: Path) -> dict[str, Any]:
    """Inspect declared plugins, git-backed skill repos, and upstream packs."""
    manifest = load_harness_manifest(vault_path)
    plugins_cfg = manifest.get("plugins") or {}
    report: dict[str, Any] = {
        "opencode_npm": [],
        "system_binaries": [],
        "gemini_extensions": [],
        "git_skills": [],
        "upstream_skill_packs": manifest.get("upstream_skill_packs") or [],
    }

    # Check opencode.json plugin entries (non-secret read only)
    opencode_cfg_path = _expand(manifest["harnesses"].get("opencode", {}).get("config", "~/.config/opencode/opencode.json"))
    installed_opencode_plugins: set[str] = set()
    if opencode_cfg_path.is_file():
        try:
            oc_data = json.loads(opencode_cfg_path.read_text(encoding="utf-8"))
            for key in ("plugin", "plugins"):
                val = oc_data.get(key)
                if isinstance(val, list):
                    installed_opencode_plugins.update(str(item) for item in val)
        except (OSError, json.JSONDecodeError):
            pass

    for pkg in plugins_cfg.get("opencode_npm") or []:
        report["opencode_npm"].append(
            {"package": pkg, "installed": pkg in installed_opencode_plugins}
        )

    for bin_entry in plugins_cfg.get("system_binaries") or []:
        name = bin_entry.get("name", "") if isinstance(bin_entry, dict) else str(bin_entry)
        binary = bin_entry.get("binary", name) if isinstance(bin_entry, dict) else name
        found = shutil.which(binary)
        report["system_binaries"].append(
            {
                "name": name,
                "binary": binary,
                "installed": bool(found),
                "path": found,
                "install": bin_entry.get("install") if isinstance(bin_entry, dict) else None,
            }
        )

    for ext in plugins_cfg.get("gemini_extensions") or []:
        ext_name = ext.get("name", "") if isinstance(ext, dict) else str(ext)
        ext_path = Path.home() / ".gemini" / "extensions" / ext_name
        report["gemini_extensions"].append(
            {"name": ext_name, "installed": ext_path.exists()}
        )

    for gs in manifest.get("git_skills") or []:
        if not isinstance(gs, dict):
            continue
        clone_to = _expand(gs.get("clone_to", "")) if gs.get("clone_to") else None
        report["git_skills"].append(
            {
                "name": gs.get("name"),
                "repo": gs.get("repo"),
                "cloned": bool(clone_to and clone_to.exists()),
                "targets": gs.get("targets") or [],
            }
        )

    return report


def capture_from_harnesses(
    vault_path: Path,
    items: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Capture new or modified skills, agents, and commands from live harnesses into the vault."""
    manifest = load_harness_manifest(vault_path)
    lock = load_lockfile(vault_path)
    upstream_locked = _load_upstream_locked_skill_names(manifest)
    git_skill_names = _git_skill_names(manifest)
    excluded = manifest["exclude_skills"] | upstream_locked | git_skill_names
    filter_set = set(items) if items else None

    captured: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    # 1. Capture skills (priority order: opencode -> agents -> claude -> gemini)
    seen_skills: dict[str, tuple[Path, list[str]]] = {}
    for harness_name in ["opencode", "agents", "claude", "gemini"]:
        skills_root_str = manifest["harnesses"].get(harness_name, {}).get("skills")
        if not skills_root_str:
            continue
        skills_root = _expand(skills_root_str)
        if not skills_root.exists():
            continue
        for entry in sorted(skills_root.iterdir()):
            if entry.name.startswith("."):
                continue
            if not entry.is_dir() or not (entry / "SKILL.md").is_file():
                continue
            if entry.name in excluded:
                continue
            if filter_set and entry.name not in filter_set:
                continue
            if entry.is_symlink():
                # Skip symlinks pointing to standalone git repos
                resolved = entry.resolve()
                if (resolved / ".git").exists():
                    continue
            if entry.name not in seen_skills:
                seen_skills[entry.name] = (entry, [harness_name])
            else:
                seen_skills[entry.name][1].append(harness_name)

    vault_skills_dir = vault_path / "skills"
    for skill_name, (src_dir, found_harnesses) in sorted(seen_skills.items()):
        if is_human_name_slug(skill_name):
            rejected.append({"type": "skill", "name": skill_name, "reason": "Prohibited human name slug"})
            continue

        violations = _audit_dir_markdown(src_dir, f"skills/{skill_name}", skill_name)
        if violations:
            rejected.append({"type": "skill", "name": skill_name, "reason": violations})
            continue

        live_hash = compute_path_sha256(src_dir)
        dst_dir = _safe_child(vault_skills_dir, skill_name)
        vault_hash = compute_path_sha256(dst_dir) if dst_dir.exists() else ""

        existing_meta = lock["skills"].get(skill_name, {})
        merged_targets = sorted(
            set(existing_meta.get("targets") or [])
            | set(manifest.get("skill_targets", {}).get(skill_name) or [])
            | set(found_harnesses)
        )

        if vault_hash == live_hash and existing_meta.get("targets") == merged_targets:
            skipped.append({"type": "skill", "name": skill_name, "reason": "unchanged"})
            continue

        prev_version = existing_meta.get("version")
        if not prev_version:
            fm = extract_frontmatter((src_dir / "SKILL.md").read_text(encoding="utf-8", errors="ignore"))
            new_version = str(fm.get("version", "1.0.0")) if isinstance(fm, dict) else "1.0.0"
        elif vault_hash != live_hash:
            new_version = bump_semver(prev_version, "patch")
        else:
            new_version = prev_version

        if not dry_run:
            _copy_tree_clean(src_dir, dst_dir)
            lock["skills"][skill_name] = {
                "version": new_version,
                "sha256": live_hash,
                "targets": merged_targets,
                "updated_at": _utc_now(),
            }

        captured.append(
            {
                "type": "skill",
                "name": skill_name,
                "version": new_version,
                "targets": merged_targets,
                "action": "added" if not vault_hash else "updated",
            }
        )

    # 2. Capture subagents (opencode, gemini)
    for harness_name in ["opencode", "gemini"]:
        agents_root_str = manifest["harnesses"].get(harness_name, {}).get("agents")
        if not agents_root_str:
            continue
        agents_root = _expand(agents_root_str)
        if not agents_root.exists():
            continue
        for agent_file in sorted(agents_root.glob("*.md")):
            if agent_file.name.startswith("."):
                continue
            key = f"{harness_name}/{agent_file.stem}"
            if filter_set and agent_file.stem not in filter_set and key not in filter_set:
                continue
            content = agent_file.read_text(encoding="utf-8", errors="ignore")
            violations = audit_text_for_human_identity(content, f"agents/{key}.md", check_slug=agent_file.stem)
            if violations:
                rejected.append(
                    {
                        "type": "agent",
                        "name": key,
                        "reason": [f"{v.path}:{v.line} [{v.rule}] {v.snippet}" for v in violations],
                    }
                )
                continue

            live_hash = compute_path_sha256(agent_file)
            dst_file = _safe_child(vault_path / "agents" / harness_name, agent_file.name)
            vault_hash = compute_path_sha256(dst_file) if dst_file.is_file() else ""
            existing_meta = lock["agents"].get(key, {})

            if vault_hash == live_hash and existing_meta.get("sha256") == live_hash:
                skipped.append({"type": "agent", "name": key, "reason": "unchanged"})
                continue

            prev_version = existing_meta.get("version")
            new_version = "1.0.0" if not prev_version else bump_semver(prev_version, "patch")
            if not dry_run:
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(agent_file, dst_file)
                lock["agents"][key] = {
                    "version": new_version,
                    "sha256": live_hash,
                    "harness": harness_name,
                    "updated_at": _utc_now(),
                }
            captured.append(
                {
                    "type": "agent",
                    "name": key,
                    "version": new_version,
                    "action": "added" if not vault_hash else "updated",
                }
            )

    # 3. Capture commands (opencode)
    for harness_name in ["opencode"]:
        cmds_root_str = manifest["harnesses"].get(harness_name, {}).get("commands")
        if not cmds_root_str:
            continue
        cmds_root = _expand(cmds_root_str)
        if not cmds_root.exists():
            continue
        for cmd_file in sorted(cmds_root.rglob("*.md")):
            if cmd_file.name.startswith("."):
                continue
            rel = cmd_file.relative_to(cmds_root).as_posix()
            key = f"{harness_name}/{rel}"
            if filter_set and rel not in filter_set and key not in filter_set:
                continue
            content = cmd_file.read_text(encoding="utf-8", errors="ignore")
            violations = audit_text_for_human_identity(content, f"commands/{key}")
            if violations:
                rejected.append(
                    {
                        "type": "command",
                        "name": key,
                        "reason": [f"{v.path}:{v.line} [{v.rule}] {v.snippet}" for v in violations],
                    }
                )
                continue

            live_hash = compute_path_sha256(cmd_file)
            dst_file = _safe_child(vault_path / "commands" / harness_name, *Path(rel).parts)
            vault_hash = compute_path_sha256(dst_file) if dst_file.is_file() else ""
            existing_meta = lock["commands"].get(key, {})

            if vault_hash == live_hash and existing_meta.get("sha256") == live_hash:
                skipped.append({"type": "command", "name": key, "reason": "unchanged"})
                continue

            prev_version = existing_meta.get("version")
            new_version = "1.0.0" if not prev_version else bump_semver(prev_version, "patch")
            if not dry_run:
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(cmd_file, dst_file)
                lock["commands"][key] = {
                    "version": new_version,
                    "sha256": live_hash,
                    "harness": harness_name,
                    "updated_at": _utc_now(),
                }
            captured.append(
                {
                    "type": "command",
                    "name": key,
                    "version": new_version,
                    "action": "added" if not vault_hash else "updated",
                }
            )

    if not dry_run and (captured or not (vault_path / HARNESS_LOCK_NAME).exists()):
        save_lockfile(vault_path, lock)

    return {
        "dry_run": dry_run,
        "captured": captured,
        "skipped_count": len(skipped),
        "rejected": rejected,
    }


def _link_or_copy(src: Path, dst: Path, symlink: bool) -> None:
    if symlink:
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        elif dst.is_dir():
            shutil.rmtree(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(src.resolve(), dst)
    elif src.is_dir():
        _copy_tree_clean(src, dst)
    else:
        if dst.is_symlink():
            dst.unlink()
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def deploy_to_harnesses(
    vault_path: Path,
    items: list[str] | None = None,
    symlink: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Deploy vault skills, agents, and commands into their live target harnesses."""
    manifest = load_harness_manifest(vault_path)
    lock = load_lockfile(vault_path)
    filter_set = set(items) if items else None

    deployed: list[dict[str, Any]] = []
    unchanged = 0

    # 1. Deploy skills
    vault_skills_dir = vault_path / "skills"
    if vault_skills_dir.exists():
        for src_dir in sorted(vault_skills_dir.iterdir()):
            if not src_dir.is_dir() or src_dir.name.startswith(".") or not (src_dir / "SKILL.md").is_file():
                continue
            if filter_set and src_dir.name not in filter_set:
                continue
            targets = _default_targets_for_skill(src_dir.name, manifest, lock)
            vault_hash = compute_path_sha256(src_dir)
            for harness_name in targets:
                skills_root_str = manifest["harnesses"].get(harness_name, {}).get("skills")
                if not skills_root_str:
                    continue
                dst_dir = _safe_child(_expand(skills_root_str), src_dir.name)
                if (
                    not symlink
                    and dst_dir.exists()
                    and not dst_dir.is_symlink()
                    and compute_path_sha256(dst_dir) == vault_hash
                ):
                    unchanged += 1
                    continue
                if symlink and dst_dir.is_symlink() and dst_dir.resolve() == src_dir.resolve():
                    unchanged += 1
                    continue
                if not dry_run:
                    _link_or_copy(src_dir, dst_dir, symlink=symlink)
                deployed.append(
                    {
                        "type": "skill",
                        "name": src_dir.name,
                        "harness": harness_name,
                        "target": str(dst_dir),
                        "mode": "symlink" if symlink else "copy",
                    }
                )

    # 2. Deploy agents
    vault_agents_dir = vault_path / "agents"
    if vault_agents_dir.exists():
        for harness_dir in sorted(vault_agents_dir.iterdir()):
            if not harness_dir.is_dir() or harness_dir.name.startswith("."):
                continue
            harness_name = harness_dir.name
            live_root_str = manifest["harnesses"].get(harness_name, {}).get("agents")
            if not live_root_str:
                continue
            for src_file in sorted(harness_dir.glob("*.md")):
                key = f"{harness_name}/{src_file.stem}"
                if filter_set and src_file.stem not in filter_set and key not in filter_set:
                    continue
                dst_file = _safe_child(_expand(live_root_str), src_file.name)
                if (
                    not symlink
                    and dst_file.is_file()
                    and not dst_file.is_symlink()
                    and compute_path_sha256(dst_file) == compute_path_sha256(src_file)
                ):
                    unchanged += 1
                    continue
                if not dry_run:
                    _link_or_copy(src_file, dst_file, symlink=symlink)
                deployed.append(
                    {
                        "type": "agent",
                        "name": key,
                        "harness": harness_name,
                        "target": str(dst_file),
                        "mode": "symlink" if symlink else "copy",
                    }
                )

    # 3. Deploy commands
    vault_commands_dir = vault_path / "commands"
    if vault_commands_dir.exists():
        for harness_dir in sorted(vault_commands_dir.iterdir()):
            if not harness_dir.is_dir() or harness_dir.name.startswith("."):
                continue
            harness_name = harness_dir.name
            live_root_str = manifest["harnesses"].get(harness_name, {}).get("commands")
            if not live_root_str:
                continue
            for src_file in sorted(harness_dir.rglob("*.md")):
                rel = src_file.relative_to(harness_dir).as_posix()
                key = f"{harness_name}/{rel}"
                if filter_set and rel not in filter_set and key not in filter_set:
                    continue
                dst_file = _safe_child(_expand(live_root_str), *Path(rel).parts)
                if (
                    not symlink
                    and dst_file.is_file()
                    and not dst_file.is_symlink()
                    and compute_path_sha256(dst_file) == compute_path_sha256(src_file)
                ):
                    unchanged += 1
                    continue
                if not dry_run:
                    _link_or_copy(src_file, dst_file, symlink=symlink)
                deployed.append(
                    {
                        "type": "command",
                        "name": key,
                        "harness": harness_name,
                        "target": str(dst_file),
                        "mode": "symlink" if symlink else "copy",
                    }
                )

    return {
        "dry_run": dry_run,
        "deployed": deployed,
        "unchanged_count": unchanged,
    }


def _reconcile_opencode_plugins(manifest: dict[str, Any], dry_run: bool) -> list[str]:
    """Ensure declared non-secret npm plugins exist in opencode.json without touching secrets."""
    declared = manifest.get("plugins", {}).get("opencode_npm") or []
    if not declared:
        return []
    cfg_path = _expand(
        manifest["harnesses"].get("opencode", {}).get("config", "~/.config/opencode/opencode.json")
    )
    if not cfg_path.is_file():
        return []
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []

    key = "plugin" if "plugin" in data else "plugins"
    existing = list(data.get(key) or [])
    added: list[str] = []
    for pkg in declared:
        if pkg not in existing:
            existing.append(pkg)
            added.append(pkg)

    if added and not dry_run:
        data[key] = existing
        cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return added


def hydrate_workspace(
    vault_path: Path,
    with_upstream: bool = False,
    symlink: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Full new-machine hydration: deploy vault, clone git_skills, reconcile plugins, and optional upstream packs."""
    manifest = load_harness_manifest(vault_path)
    deploy_res = deploy_to_harnesses(vault_path, symlink=symlink, dry_run=dry_run)
    plugins_added = _reconcile_opencode_plugins(manifest, dry_run=dry_run)

    git_actions: list[dict[str, Any]] = []
    for gs in manifest.get("git_skills") or []:
        if not isinstance(gs, dict) or not gs.get("repo") or not gs.get("clone_to"):
            continue
        clone_dir = _expand(gs["clone_to"])
        action = "exists"
        if not clone_dir.exists():
            action = "cloned" if not dry_run else "would_clone"
            if not dry_run:
                clone_dir.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    ["git", "clone", "--quiet", gs["repo"], str(clone_dir)],
                    check=True,
                )
        link_subpath = gs.get("skill_subpath")
        source_dir = clone_dir / link_subpath if link_subpath else clone_dir
        linked_targets: list[str] = []
        for harness_name in gs.get("targets") or []:
            skills_root_str = manifest["harnesses"].get(harness_name, {}).get("skills")
            if not skills_root_str:
                continue
            dst = _safe_child(_expand(skills_root_str), gs["name"])
            if not dst.exists() and not dst.is_symlink():
                if not dry_run:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(source_dir.resolve(), dst)
                linked_targets.append(str(dst))
        git_actions.append({"name": gs["name"], "action": action, "linked": linked_targets})

    upstream_actions: list[dict[str, Any]] = []
    if with_upstream:
        for pack in manifest.get("upstream_skill_packs") or []:
            source = pack.get("source") if isinstance(pack, dict) else str(pack)
            if not source:
                continue
            if dry_run:
                upstream_actions.append({"source": source, "status": "would_install"})
                continue
            cmd = ["npx", "-y", "skills", "add", source, "-g", "-y"]
            proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
            upstream_actions.append(
                {
                    "source": source,
                    "status": "installed" if proc.returncode == 0 else "failed",
                    "error": proc.stderr.strip()[:200] if proc.returncode != 0 else "",
                }
            )

    return {
        "dry_run": dry_run,
        "deploy": deploy_res,
        "opencode_plugins_added": plugins_added,
        "git_skills": git_actions,
        "upstream_skill_packs": upstream_actions,
    }


def bump_item_version(vault_path: Path, name: str, part: str = "patch") -> dict[str, Any]:
    """Bump semantic version of a tracked skill, agent, or command in lockfile and frontmatter."""
    lock = load_lockfile(vault_path)

    for section in ("skills", "agents", "commands"):
        if name in lock.get(section, {}):
            old_ver = lock[section][name].get("version", "1.0.0")
            new_ver = bump_semver(old_ver, part)
            lock[section][name]["version"] = new_ver
            lock[section][name]["updated_at"] = _utc_now()
            save_lockfile(vault_path, lock)

            # Update frontmatter version if present on markdown file
            target_md: Path | None = None
            if section == "skills":
                target_md = _safe_child(vault_path / "skills", name, "SKILL.md")
            elif section == "agents":
                parts = name.split("/", 1)
                if len(parts) == 2:
                    target_md = _safe_child(vault_path / "agents", parts[0], f"{parts[1]}.md")
            elif section == "commands":
                parts = name.split("/", 1)
                if len(parts) == 2:
                    target_md = _safe_child(vault_path / "commands", parts[0], *Path(parts[1]).parts)

            if target_md and target_md.is_file():
                text = target_md.read_text(encoding="utf-8")
                if text.startswith("---"):
                    split_parts = text.split("---", 2)
                    if len(split_parts) >= 3:
                        meta = yaml.safe_load(split_parts[1])
                        if isinstance(meta, dict) and "version" in meta:
                            meta["version"] = new_ver
                            updated = "---\n" + yaml.safe_dump(meta, sort_keys=False) + "---" + split_parts[2]
                            target_md.write_text(updated, encoding="utf-8")
                            # Re-hash after frontmatter update
                            hash_target = target_md.parent if section == "skills" else target_md
                            lock[section][name]["sha256"] = compute_path_sha256(hash_target)
                            save_lockfile(vault_path, lock)

            return {"section": section, "name": name, "old_version": old_ver, "new_version": new_ver}

    raise ValueError(f"Managed item '{name}' not found in {HARNESS_LOCK_NAME}.")
