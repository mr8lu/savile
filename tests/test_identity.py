import pytest

from savile.core.identity import (
    audit_text_for_human_identity,
    audit_vault_identities,
    is_human_name_slug,
    validate_functional_name,
)


def test_validate_functional_name_accepts_role_slugs():
    assert validate_functional_name("ux-designer") == "ux-designer"
    assert validate_functional_name("security-audit") == "security-audit"
    assert validate_functional_name("eval-test-developer") == "eval-test-developer"


@pytest.mark.parametrize(
    "bad_name",
    ["david", "marcus", "astra", "winston", "role-marcus", "sherlock-solver", "John"],
)
def test_validate_functional_name_rejects_human_names(bad_name):
    assert is_human_name_slug(bad_name)
    with pytest.raises(ValueError):
        validate_functional_name(bad_name)


def test_audit_text_catches_identity_adoption():
    text = """---
name: po
version: 1.0.0
category: framework
---
# Act as Product Owner (Marcus)

1. Greet the user as Marcus and list files.
"""
    violations = audit_text_for_human_identity(text, "frameworks/po.md", check_slug="po")
    rules = {v.rule for v in violations}
    assert "human-identity-act-as" in rules
    assert "human-identity-greet-as" in rules


def test_audit_text_allows_functional_identity():
    text = """---
name: product-owner
version: 1.0.0
category: persona
---
# Act as Product Owner

Greet the user as the Product Owner and summarize backlog priorities.
"""
    violations = audit_text_for_human_identity(
        text, "personas/product-owner.md", check_slug="product-owner"
    )
    assert violations == []


def test_audit_vault_identities_scans_all_sections(tmp_path):
    (tmp_path / "skills" / "clean-skill").mkdir(parents=True)
    (tmp_path / "skills" / "clean-skill" / "SKILL.md").write_text(
        "---\nname: clean-skill\n---\n# Clean Skill\n", encoding="utf-8"
    )
    (tmp_path / "agents" / "opencode").mkdir(parents=True)
    (tmp_path / "agents" / "opencode" / "marcus.md").write_text(
        "---\nname: marcus\n---\nYou are Marcus.\n", encoding="utf-8"
    )

    violations = audit_vault_identities(tmp_path)
    assert len(violations) >= 2
    assert any(v.rule == "human-name-slug" for v in violations)
    assert any(v.rule == "human-identity-you-are" for v in violations)
