"""Secret-shaped content detection for indexed chunks.

The regexes only see the text stored in the index: what an MCP client receives
as snippets. Every reported excerpt is masked before it reaches the output.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

from .config import Config

MASK_LENGTH = 12

PLACEHOLDER_MARKERS = ("<", "${", "{{", "$(", "%(", "...")

PLACEHOLDER_WORDS = frozenset(
    {
        "changeme",
        "example",
        "none",
        "null",
        "password",
        "placeholder",
        "redacted",
        "secret",
        "todo",
        "token",
        "your_token_here",
    }
)

PLACEHOLDER_PREFIXES = ("changeme", "example", "placeholder", "redacted", "your")

PATTERNS: dict[str, re.Pattern[str]] = {
    "aws_access_key_id": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "aws_secret_access_key": re.compile(
        r"(?i)aws_secret_access_key\s*[:=]\s*[\"']?([A-Za-z0-9/+=]{40})"
    ),
    "authorization_header": re.compile(
        r"(?i)authorization\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+([A-Za-z0-9\-._~+/=]{8,})"
    ),
    "bearer_token": re.compile(r"(?i)\bbearer\s+([A-Za-z0-9\-._~+/=]{16,})"),
    "secret_assignment": re.compile(
        r"(?i)\b(?:token|password|passwd|secret|api[_-]?key|access[_-]?key)\b"
        r"\s*[:=]\s*[\"']?([^\s\"'`,;]{6,})"
    ),
    "jwt": re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    "pem_private_key": re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    "github_token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b"),
    "slack_token": re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"),
    "google_api_key": re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    "connection_string": re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s:/@]+:([^\s/@]{3,})@"),
}


@dataclass(frozen=True)
class Finding:
    """One secret-shaped match with a masked excerpt."""

    library_id: str
    rel_path: str
    pattern: str
    excerpt: str


def mask(value: str) -> str:
    """Keep at most the first 12 characters so the full secret never leaks."""
    if len(value) <= MASK_LENGTH:
        return value[: max(1, len(value) // 2)] + "..."
    return value[:MASK_LENGTH] + "..."


def _is_placeholder(value: str) -> bool:
    lowered = value.lower()
    if any(marker in value for marker in PLACEHOLDER_MARKERS):
        return True
    if lowered in PLACEHOLDER_WORDS:
        return True
    return lowered.startswith(PLACEHOLDER_PREFIXES)


def active_patterns(cfg: Config) -> dict[str, re.Pattern[str]]:
    """Built-in patterns minus the disabled ones plus the user's extra regexes."""
    disabled = {name.strip() for name in cfg.get_str("leaks.disabled").split(",") if name.strip()}
    patterns = {name: regex for name, regex in PATTERNS.items() if name not in disabled}
    for raw in cfg.get_str("leaks.extra_patterns").split(","):
        extra = raw.strip()
        if not extra:
            continue
        try:
            patterns[f"extra:{extra}"] = re.compile(extra)
        except re.error:
            continue
    return patterns


def scan_text(
    text: str, patterns: dict[str, re.Pattern[str]], library_id: str = "", rel_path: str = ""
) -> list[Finding]:
    """Scan one chunk and return deduplicated findings with masked excerpts."""
    findings: list[Finding] = []
    seen: set[Finding] = set()
    for name, regex in patterns.items():
        for match in regex.finditer(text):
            secret = match.group(1) if match.lastindex else match.group(0)
            if not secret or _is_placeholder(secret):
                continue
            finding = Finding(library_id, rel_path, name, mask(secret))
            if finding in seen:
                continue
            seen.add(finding)
            findings.append(finding)
    return findings


def scan_index(conn: sqlite3.Connection, cfg: Config) -> list[Finding]:
    """Scan every stored chunk of every library in index order."""
    patterns = active_patterns(cfg)
    findings: list[Finding] = []
    seen: set[Finding] = set()
    rows = conn.execute(
        """
        SELECT c.library_id, d.rel_path, c.text
        FROM chunks c JOIN documents d ON d.id = c.document_id
        ORDER BY c.library_id, d.rel_path, c.ord
        """
    )
    for row in rows:
        for finding in scan_text(row["text"], patterns, row["library_id"], row["rel_path"]):
            if finding in seen:
                continue
            seen.add(finding)
            findings.append(finding)
    return findings
