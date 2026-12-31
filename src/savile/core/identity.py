"""De-anthropomorphization and functional identity enforcement for SAVILE vaults."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from savile.core.protocol import extract_frontmatter

PROHIBITED_HUMAN_NAMES: frozenset[str] = frozenset(
    {
        "alex",
        "alice",
        "amelia",
        "astra",
        "barry",
        "ben",
        "bob",
        "carlos",
        "carson",
        "chad",
        "charlie",
        "chloe",
        "claire",
        "dan",
        "daniel",
        "david",
        "elena",
        "emily",
        "emma",
        "harry",
        "holmes",
        "jack",
        "james",
        "john",
        "kate",
        "liam",
        "lucas",
        "marcus",
        "mary",
        "maya",
        "noah",
        "oliver",
        "paige",
        "pete",
        "quinn",
        "rachel",
        "sally",
        "sam",
        "sarah",
        "sherlock",
        "sophia",
        "tom",
        "victor",
        "winston",
    }
)

_NAME_GROUP = "|".join(sorted(PROHIBITED_HUMAN_NAMES))

# Patterns that assign a human identity to an agent or skill
_IDENTITY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "human-identity-act-as",
        re.compile(
            rf"\bact\s+as\s+(?:a\s+|an\s+|the\s+)?(?:[a-z0-9 /-]*\()?(?P<name>{_NAME_GROUP})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "human-identity-greet-as",
        re.compile(
            rf"\bgreet\s+(?:the\s+user\s+)?as\s+(?P<name>{_NAME_GROUP})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "human-identity-you-are",
        re.compile(
            rf"\byou\s+are\s+(?P<name>{_NAME_GROUP})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "human-identity-speaks-like",
        re.compile(
            rf"\bspeaks\s+like\s+(?:a\s+)?(?P<name>{_NAME_GROUP})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "human-identity-signature",
        re.compile(
            rf"\bsigned,\s+(?P<name>{_NAME_GROUP})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "human-identity-author-agent",
        re.compile(
            rf"\bauthor:\s*(?P<name>{_NAME_GROUP})\s*\([^)]*agent[^)]*\)",
            re.IGNORECASE,
        ),
    ),
)

_VALID_SLUG_RE = re.compile(r"^[a-z0-9-]+$")


@dataclass(frozen=True)
class IdentityViolation:
    path: str
    line: int
    rule: str
    matched: str
    snippet: str

    def to_dict(self) -> dict[str, str | int]:
        return {
            "path": self.path,
            "line": self.line,
            "rule": self.rule,
            "matched": self.matched,
            "snippet": self.snippet,
        }


def is_human_name_slug(name: str) -> bool:
    """Return True if a slug or any hyphen-separated token is a prohibited human name."""
    normalized = name.lower().strip()
    if normalized in PROHIBITED_HUMAN_NAMES:
        return True
    tokens = [t for t in re.split(r"[-_\s]+", normalized) if t]
    return any(token in PROHIBITED_HUMAN_NAMES for token in tokens)


def validate_functional_name(name: str) -> str:
    """Validate and normalize a functional, non-human agent/skill slug."""
    normalized = name.lower().strip()
    if not normalized or not _VALID_SLUG_RE.match(normalized) or is_human_name_slug(normalized):
        raise ValueError(
            f"Invalid agent name '{normalized}'. Agent names MUST be functional "
            "(e.g., 'ux-designer', 'qa'). Human-like names are prohibited by workspace rules."
        )
    return normalized


def audit_text_for_human_identity(
    content: str, rel_path: str, check_slug: str | None = None
) -> list[IdentityViolation]:
    """Audit a single markdown file's slug, frontmatter name, and body for human identities."""
    violations: list[IdentityViolation] = []

    if check_slug and is_human_name_slug(check_slug):
        violations.append(
            IdentityViolation(
                path=rel_path,
                line=1,
                rule="human-name-slug",
                matched=check_slug,
                snippet=f"slug '{check_slug}' contains a prohibited human name",
            )
        )

    metadata = extract_frontmatter(content)
    if isinstance(metadata, dict):
        meta_name = metadata.get("name")
        if isinstance(meta_name, str) and is_human_name_slug(meta_name):
            violations.append(
                IdentityViolation(
                    path=rel_path,
                    line=1,
                    rule="human-name-frontmatter",
                    matched=meta_name,
                    snippet=f"frontmatter name '{meta_name}' contains a prohibited human name",
                )
            )

    for line_no, line in enumerate(content.splitlines(), start=1):
        for rule_name, pattern in _IDENTITY_PATTERNS:
            match = pattern.search(line)
            if match:
                violations.append(
                    IdentityViolation(
                        path=rel_path,
                        line=line_no,
                        rule=rule_name,
                        matched=match.group("name"),
                        snippet=line.strip()[:140],
                    )
                )

    return violations


def audit_vault_identities(vault_path: Path) -> list[IdentityViolation]:
    """Scan all personas, frameworks, skills, agents, and commands in a vault for human identities."""
    violations: list[IdentityViolation] = []
    scan_dirs = ["personas", "frameworks", "skills", "agents", "commands"]

    for dirname in scan_dirs:
        root = vault_path / dirname
        if not root.exists():
            continue
        for md_file in sorted(root.rglob("*.md")):
            if md_file.name.startswith("."):
                continue
            rel = str(md_file.relative_to(vault_path))
            if dirname == "skills" and md_file.name == "SKILL.md":
                slug = md_file.parent.name
            elif dirname in {"personas", "frameworks", "agents"}:
                slug = md_file.stem
            else:
                slug = None
            content = md_file.read_text(encoding="utf-8", errors="ignore")
            violations.extend(audit_text_for_human_identity(content, rel, check_slug=slug))

    return violations
