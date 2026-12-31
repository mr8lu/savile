import json

import pytest
import yaml

from savile.core.harness import (
    bump_item_version,
    bump_semver,
    capture_from_harnesses,
    deploy_to_harnesses,
    get_harness_status,
    hydrate_workspace,
)
from savile.mcp.server import call_tool_handler, list_tools_handler


def _setup_mock_env(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    live_root = tmp_path / "home"
    oc_skills = live_root / ".config" / "opencode" / "skills"
    oc_agents = live_root / ".config" / "opencode" / "agents"
    oc_cmds = live_root / ".config" / "opencode" / "commands"
    oc_cfg = live_root / ".config" / "opencode" / "opencode.json"
    agents_skills = live_root / ".agents" / "skills"
    claude_skills = live_root / ".claude" / "skills"
    gemini_agents = live_root / ".gemini" / "agents"

    for d in [oc_skills, oc_agents, oc_cmds, agents_skills, claude_skills, gemini_agents]:
        d.mkdir(parents=True)

    oc_cfg.write_text(json.dumps({"plugin": [], "mcp": {"secret": "untouched"}}), encoding="utf-8")

    manifest = {
        "schema_version": 1,
        "vault_name": "test-vault",
        "harnesses": {
            "opencode": {
                "skills": str(oc_skills),
                "agents": str(oc_agents),
                "commands": str(oc_cmds),
                "config": str(oc_cfg),
            },
            "agents": {
                "skills": str(agents_skills),
                "lockfile": str(live_root / ".agents" / ".skill-lock.json"),
            },
            "claude": {"skills": str(claude_skills)},
            "gemini": {
                "skills": str(live_root / ".gemini" / "skills"),
                "agents": str(gemini_agents),
            },
        },
        "plugins": {"opencode_npm": ["opencode-gemini-auth@latest"]},
    }
    (vault / "harness.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    return vault, live_root, oc_skills, oc_agents, oc_cmds, oc_cfg, agents_skills


def test_bump_semver():
    assert bump_semver("1.0.0", "patch") == "1.0.1"
    assert bump_semver("1.2.3", "minor") == "1.3.0"
    assert bump_semver("1.2.3", "major") == "2.0.0"


def test_capture_deploy_version_and_reject_human_name(tmp_path):
    vault, _, oc_skills, oc_agents, oc_cmds, oc_cfg, _ = _setup_mock_env(tmp_path)

    # Create a valid multi-file skill
    skill_dir = oc_skills / "blast-radius"
    (skill_dir / "scripts").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: blast-radius\nversion: 1.0.0\n---\n# Blast Radius\n", encoding="utf-8"
    )
    (skill_dir / "scripts" / "check.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

    # Create a valid subagent and command
    (oc_agents / "comment-auditor.md").write_text(
        "---\nname: comment-auditor\n---\n# Comment Auditor\n", encoding="utf-8"
    )
    (oc_cmds / "security").mkdir()
    (oc_cmds / "security" / "analyze.md").write_text(
        "---\ndescription: Run security audit\n---\nLoad security-audit.\n", encoding="utf-8"
    )

    # Create a forbidden human-named skill
    bad_dir = oc_skills / "winston"
    bad_dir.mkdir()
    (bad_dir / "SKILL.md").write_text("---\nname: winston\n---\nYou are Winston.\n", encoding="utf-8")

    res = capture_from_harnesses(vault)
    captured_names = {c["name"] for c in res["captured"]}
    assert "blast-radius" in captured_names
    assert "opencode/comment-auditor" in captured_names
    assert "opencode/security/analyze.md" in captured_names
    assert len(res["rejected"]) == 1
    assert res["rejected"][0]["name"] == "winston"

    # Multi-file bundle preserved
    assert (vault / "skills" / "blast-radius" / "scripts" / "check.sh").is_file()

    # Status shows in_sync
    status = get_harness_status(vault)
    assert status["skills"]["blast-radius"]["targets"]["opencode"] == "in_sync"
    assert status["agents"]["opencode/comment-auditor"]["status"] == "in_sync"
    assert status["commands"]["opencode/security/analyze.md"]["status"] == "in_sync"

    # Bump version updates lockfile + SKILL.md frontmatter
    bumped = bump_item_version(vault, "blast-radius", part="minor")
    assert bumped["new_version"] == "1.1.0"
    assert "version: 1.1.0" in (vault / "skills" / "blast-radius" / "SKILL.md").read_text()

    # Remove live skill and hydrate workspace to verify recovery + plugin reconciliation
    import shutil

    shutil.rmtree(skill_dir)
    hyd = hydrate_workspace(vault)
    assert (oc_skills / "blast-radius" / "SKILL.md").is_file()
    assert "opencode-gemini-auth@latest" in hyd["opencode_plugins_added"]
    cfg_after = json.loads(oc_cfg.read_text())
    assert "opencode-gemini-auth@latest" in cfg_after["plugin"]
    # Secrets/other fields untouched
    assert cfg_after["mcp"]["secret"] == "untouched"

    # Subsequent deploy reports unchanged
    dep = deploy_to_harnesses(vault)
    assert dep["deployed"] == []
    assert dep["unchanged_count"] >= 3


@pytest.mark.asyncio
async def test_mcp_harness_tools(tmp_path):
    vault, _, oc_skills, _, _, _, _ = _setup_mock_env(tmp_path)
    (oc_skills / "why").mkdir()
    (oc_skills / "why" / "SKILL.md").write_text("---\nname: why\n---\n# Why\n", encoding="utf-8")

    tools = await list_tools_handler(vault)
    tool_names = {t.name for t in tools}
    assert "harness_status" in tool_names
    assert "harness_capture" in tool_names
    assert "harness_deploy" in tool_names
    assert "audit_identities" in tool_names
    assert "daemon_status" in tool_names

    cap_out = await call_tool_handler(vault, "harness_capture", {})
    cap_data = json.loads(cap_out[0].text)
    assert any(c["name"] == "why" for c in cap_data["captured"])

    audit_out = await call_tool_handler(vault, "audit_identities", None)
    audit_data = json.loads(audit_out[0].text)
    assert audit_data["clean"] is True
