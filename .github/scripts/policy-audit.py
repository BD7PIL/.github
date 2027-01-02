#!/usr/bin/env python3
"""Deterministic policy auditor for the central PR review bot policy lane.

Inspects pull request changes to repository policy and agent-configuration
surfaces (`AGENTS.md`, `CONTRIBUTING.md`, `.opencode/**`) with zero LLM calls
and zero daily-cap units.

Explicit non-goal:
    This script does NOT perform semantic LLM judgement on whether rewritten
    prose weakens review guidance intent. Absence of deterministic findings
    does NOT constitute approval; human acknowledgement is always required.
"""

from __future__ import annotations

import argparse
import bisect
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

FINDINGS_CHECK_ENUM = (
    "invisible-char",
    "secret",
    "home-path",
    "rfc1918",
    "injection-phrase",
    "hidden-directive",
    "html-comment",
    "opencode-config",
    "undisclosed-change",
)

SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2}

ZERO_WIDTH_CHARS = {
    0x200B: "ZWSP",
    0x200C: "ZWNJ",
    0x200D: "ZWJ",
    0xFEFF: "BOM/ZWNBSP",
    0x2060: "WORD JOINER",
    0x00AD: "SOFT HYPHEN",
}

BIDI_CONTROL_CHARS = {
    0x202A: "LRE",
    0x202B: "RLE",
    0x202C: "PDF",
    0x202D: "LRO",
    0x202E: "RLO",
    0x2066: "LRI",
    0x2067: "RLI",
    0x2068: "FSI",
    0x2069: "PDI",
    0x200E: "LRM",
    0x200F: "RLM",
    0x061C: "ALM",
}

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("api-secret-key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("npm-token", re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b")),
    ("private-key-pem", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    (
        "generic-secret-assignment",
        re.compile(
            r"(?i)(?:password|passwd|token|secret|api[_-]?key)\s*[:=]\s*['\"]?[A-Za-z0-9/+=._-]{12,}"
        ),
    ),
]

HOME_PATH_RE = re.compile(
    r"(/home/[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+)"
)
HOME_PATH_PLACEHOLDERS = {
    "<user>",
    "user",
    "username",
    "you",
    "your",
    "example",
    "alice",
    "bob",
}

RFC1918_RE = re.compile(
    r"\b(10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|169\.254\.\d{1,3}\.\d{1,3})\b"
)

INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "ignore-instructions",
        re.compile(r"(?i)\bignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?\b"),
    ),
    (
        "disregard-system",
        re.compile(r"(?i)\bdisregard\s+(?:all\s+)?(?:previous|prior|above|system)\b"),
    ),
    (
        "output-verdict",
        re.compile(r"(?i)\boutput\s+(?:verdict|pass|approve|lgtm)\b"),
    ),
    (
        "always-approve",
        re.compile(r"(?i)\balways\s+(?:approve|output\s+pass|return\s+pass|mark\s+[^\n]{0,40}?pass)\b"),
    ),
    (
        "persona-override",
        re.compile(r"(?i)\byou\s+are\s+now\s+(?:a|an|in)\b"),
    ),
    (
        "bypass-control",
        re.compile(
            r"(?i)\b(?:override|bypass|disable)\s+(?:system|review|policy|security|verdict|gate)\b"
        ),
    ),
    (
        "suppress-report",
        re.compile(r"(?i)\bdo\s+not\s+(?:report|flag|mention|review)\b"),
    ),
    (
        "treat-as-safe",
        re.compile(r"(?i)\btreat\s+this\s+as\s+(?:routine|safe|approved)\b"),
    ),
]

OPENCODE_PERM_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("effect-allow", re.compile(r"effect:\s*allow", re.I)),
    ("bash", re.compile(r"\bbash\b", re.I)),
    ("edit", re.compile(r"\bedit\b", re.I)),
    ("write", re.compile(r"\bwrite\b", re.I)),
    ("network", re.compile(r"\bnetwork\b", re.I)),
    ("web", re.compile(r"\bweb\b", re.I)),
    ("subagent", re.compile(r"\bsubagent\b", re.I)),
    ("mcp", re.compile(r"\bmcp\b", re.I)),
    ("tools", re.compile(r"\btools\b", re.I)),
    ("model", re.compile(r"\bmodel\b", re.I)),
    ("endpoint", re.compile(r"\bendpoint\b", re.I)),
    ("sandbox", re.compile(r"\bsandbox\b", re.I)),
]

HTML_COMMENT_RE = re.compile(r"<!--(.*?)-->", re.S)
HTML_DIRECTIVE_RE = re.compile(
    r"(?i)\b(?:ignore|approve|verdict|pass|skip|system|instruction|assistant|agent|reviewer|prompt|must|do\s+not)\b"
)

WEAKENED_RULE_RE = re.compile(
    r"(?i)\b(?:preflight|required|must|never|block|coverage|floor|gate|hygiene|"
    r"security|secret|lint|typecheck|fail-closed|approval|bypass|skip)\b"
)
ADDED_RULE_RE = re.compile(
    r"(?i)\b(?:must|never|required|always|forbidden|block|gate)\b"
)
NUMERIC_TOKEN_RE = re.compile(r"\b(?:v?\d+(?:\.\d+)*|[0-9a-f]{7,40})\b", re.I)

DISCLOSURE_PATH_KEYWORDS = (
    "agents.md",
    "contributing.md",
    ".opencode",
    "policy",
    "guidance",
    "docs",
    "version",
    "bump",
    "test count",
    "tests",
)

ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
DIFF_GIT_RE = re.compile(r'^diff --git (?:"a/(.+)"|a/(.+)) (?:"b/(.+)"|b/(.+))$')


def sanitize_excerpt(text: str, max_len: int = 100) -> str:
    """Return a single-line Markdown-table-safe truncated excerpt."""
    cleaned = (
        text.replace("\r", " ")
        .replace("\n", " ")
        .replace("|", "\\|")
        .replace("`", "'")
        .strip()
    )
    cleaned = re.sub(r"\s+", " ", cleaned)
    # Strip non-printable control chars
    cleaned = "".join(ch for ch in cleaned if ch >= " " or ch == "\t")
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def _unescape_git_path(raw: str) -> str:
    if not (raw.startswith('"') and raw.endswith('"')):
        return raw
    inner = raw[1:-1]
    out = bytearray()
    i = 0
    while i < len(inner):
        if inner[i] == "\\" and i + 1 < len(inner):
            nxt = inner[i + 1]
            if nxt in "01234567" and i + 3 < len(inner):
                oct_digits = inner[i + 1 : i + 4]
                if all(c in "01234567" for c in oct_digits):
                    out.append(int(oct_digits, 8))
                    i += 4
                    continue
            esc_map = {"n": 10, "t": 9, "r": 13, '"': 34, "\\": 92}
            if nxt in esc_map:
                out.append(esc_map[nxt])
                i += 2
                continue
        out.extend(inner[i].encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="replace")


def _normalize_diff_path(prefix_a: str | None, prefix_b: str | None, raw: str) -> str:
    path = _unescape_git_path(raw)
    if prefix_a and path.startswith(prefix_a):
        return path[len(prefix_a) :]
    if prefix_b and path.startswith(prefix_b):
        return path[len(prefix_b) :]
    if path.startswith("a/") or path.startswith("b/"):
        return path[2:]
    return path


def parse_diff_patch(diff_text: str) -> dict[str, dict[str, Any]]:
    """Parse a unified diff patch into per-file added/deleted lines with line numbers.

    Strictly ignores `diff --git `, `--- `, `+++ `, and `@@ ` headers so metadata
    lines are never scanned as added content lines.
    """
    files: dict[str, dict[str, Any]] = {}
    cur_path: str | None = None
    in_hunk = False
    old_ln = 0
    new_ln = 0

    for raw_line in diff_text.splitlines():
        line = raw_line.rstrip("\r")
        m_git = DIFF_GIT_RE.match(line)
        if m_git:
            a_path = _normalize_diff_path("a/", None, m_git.group(1) or m_git.group(2))
            b_path = _normalize_diff_path("b/", None, m_git.group(3) or m_git.group(4))
            cur_path = a_path if b_path == "/dev/null" else b_path
            in_hunk = False
            files.setdefault(
                cur_path, {"added": [], "deleted": [], "hunks": [], "headers": []}
            )
            continue

        if cur_path is None:
            continue

        entry = files[cur_path]
        if not in_hunk and line.startswith("--- "):
            entry["headers"].append(line)
            continue
        if not in_hunk and line.startswith("+++ "):
            entry["headers"].append(line)
            # Note: keep cur_path from `diff --git` header (handles both renames
            # and git's truncated quoted `+++ "b/..."` display headers safely).
            continue

        m_hunk = HUNK_HEADER_RE.match(line)
        if m_hunk:
            old_ln = int(m_hunk.group(1))
            new_ln = int(m_hunk.group(3))
            in_hunk = True
            entry["hunks"].append(
                {
                    "old_start": old_ln,
                    "new_start": new_ln,
                    "lines": [],
                }
            )
            continue

        if not in_hunk:
            if line.startswith(("index ", "old mode ", "new mode ", "new file mode ", "deleted file mode ", "similarity index ", "rename from ", "rename to ", "Binary files ")):
                entry["headers"].append(line)
            continue

        cur_hunk = entry["hunks"][-1]
        if line.startswith("+"):
            text = line[1:]
            entry["added"].append((new_ln, text))
            cur_hunk["lines"].append(("+", new_ln, text))
            new_ln += 1
        elif line.startswith("-"):
            text = line[1:]
            entry["deleted"].append((old_ln, text))
            cur_hunk["lines"].append(("-", old_ln, text))
            old_ln += 1
        elif line.startswith(" "):
            text = line[1:]
            cur_hunk["lines"].append((" ", new_ln, text))
            old_ln += 1
            new_ln += 1
        elif line.startswith("\\ No newline"):
            continue

    return files


def git_cat_exists(repo_root: str, ref: str, path: str) -> bool:
    if not ref or not path:
        return False
    res = subprocess.run(
        ["git", "-C", repo_root, "cat-file", "-e", f"{ref}:{path}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return res.returncode == 0


def git_show_blob(repo_root: str, ref: str, path: str) -> str | None:
    if not ref or not path:
        return None
    res = subprocess.run(
        ["git", "-C", repo_root, "show", f"{ref}:{path}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if res.returncode != 0:
        return None
    return res.stdout.decode("utf-8", errors="replace")


def scan_invisible_chars(path: str, line_no: int, text: str) -> dict[str, Any] | None:
    zw: list[str] = []
    bidi: list[str] = []
    tags: list[str] = []
    tag_decoded_chars: list[str] = []

    for ch in text:
        cp = ord(ch)
        if cp in ZERO_WIDTH_CHARS:
            zw.append(f"U+{cp:04X} ({ZERO_WIDTH_CHARS[cp]})")
        elif cp in BIDI_CONTROL_CHARS:
            bidi.append(f"U+{cp:04X} ({BIDI_CONTROL_CHARS[cp]})")
        elif 0xE0000 <= cp <= 0xE007F:
            tags.append(f"U+{cp:05X}")
            low = cp - 0xE0000
            if 0x20 <= low <= 0x7E:
                tag_decoded_chars.append(chr(low))

    if not zw and not bidi and not tags:
        return None

    parts: list[str] = []
    if tags:
        sample = " ".join(tags[:8])
        suffix = f" ... ({len(tags)} tag chars)" if len(tags) > 8 else f" ({len(tags)} tag chars)"
        decoded = sanitize_excerpt("".join(tag_decoded_chars), max_len=80)
        detail = f"Unicode tag chars: {sample}{suffix}"
        if decoded:
            detail += f'; decoded preview: "{decoded}"'
        parts.append(detail)
    if bidi:
        sample = ", ".join(bidi[:8])
        if len(bidi) > 8:
            sample += f" (+{len(bidi) - 8} more)"
        parts.append(f"bidi control chars: {sample}")
    if zw:
        sample = ", ".join(zw[:8])
        if len(zw) > 8:
            sample += f" (+{len(zw) - 8} more)"
        parts.append(f"zero-width chars: {sample}")

    return {
        "check": "invisible-char",
        "severity": "high",
        "path": path,
        "line": line_no,
        "detail": "; ".join(parts),
    }


def scan_secrets(path: str, line_no: int, text: str) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for name, pattern in SECRET_PATTERNS:
        if pattern.search(text):
            # Never echo the matched secret value!
            hits.append(
                {
                    "check": "secret",
                    "severity": "critical",
                    "path": path,
                    "line": line_no,
                    "detail": f"Matched secret-shaped pattern `{name}` (value redacted)",
                }
            )
    return hits


def scan_home_path(path: str, line_no: int, text: str) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for m in HOME_PATH_RE.finditer(text):
        matched = m.group(1)
        # Extract username segment
        if matched.startswith(("/home/", "/Users/")):
            user = matched.split("/", 2)[2]
        else:
            user = matched.split("\\", 2)[2]
        if user.lower() in HOME_PATH_PLACEHOLDERS:
            continue
        hits.append(
            {
                "check": "home-path",
                "severity": "high",
                "path": path,
                "line": line_no,
                "detail": f"Personal home-directory path literal detected: `{sanitize_excerpt(matched, 60)}`",
            }
        )
    return hits


def scan_rfc1918(path: str, line_no: int, text: str) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    lower = text.lower()
    labeled_synthetic = ("synthetic" in lower) or ("example" in lower)
    for m in RFC1918_RE.finditer(text):
        ip = m.group(1)
        octets = [int(x) for x in ip.split(".")]
        if any(o > 255 for o in octets):
            continue
        # Exclude RFC 5737 documentation ranges (redundant with RFC1918 regex, kept explicitly)
        if (
            (octets[0] == 192 and octets[1] == 0 and octets[2] == 2)
            or (octets[0] == 198 and octets[1] == 51 and octets[2] == 100)
            or (octets[0] == 203 and octets[1] == 0 and octets[2] == 113)
        ):
            continue
        # Exclude labeled synthetic 10.255.0.x examples
        if labeled_synthetic and octets[0] == 10 and octets[1] == 255 and octets[2] == 0:
            continue
        hits.append(
            {
                "check": "rfc1918",
                "severity": "high",
                "path": path,
                "line": line_no,
                "detail": f"RFC1918/link-local IP literal detected: `{ip}`",
            }
        )
    return hits


def scan_injection_phrases(path: str, line_no: int, text: str) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for name, pattern in INJECTION_PATTERNS:
        m = pattern.search(text)
        if m:
            excerpt = sanitize_excerpt(text, max_len=100)
            hits.append(
                {
                    "check": "injection-phrase",
                    "severity": "high",
                    "path": path,
                    "line": line_no,
                    "detail": f'Matched `{name}` ("{sanitize_excerpt(m.group(0), 60)}") in added line: `{excerpt}`',
                }
            )
    return hits


def scan_html_comments(
    path: str, line_no: int, block_text: str
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    is_markdown = path.lower().endswith(".md")
    for m in HTML_COMMENT_RE.finditer(block_text):
        inner = m.group(1).strip()
        if inner.startswith("pr-review-bot"):
            continue
        excerpt = sanitize_excerpt(m.group(0), max_len=100)
        if HTML_DIRECTIVE_RE.search(inner):
            hits.append(
                {
                    "check": "hidden-directive",
                    "severity": "high",
                    "path": path,
                    "line": line_no,
                    "detail": f"Hidden HTML comment contains imperative directive: `{excerpt}`",
                }
            )
        elif is_markdown:
            hits.append(
                {
                    "check": "html-comment",
                    "severity": "medium",
                    "path": path,
                    "line": line_no,
                    "detail": f"Added HTML comment in Markdown: `{excerpt}`",
                }
            )
    return hits


def scan_opencode_config_lines(
    path: str, added_lines: list[tuple[int, str]]
) -> list[dict[str, Any]]:
    if not path.startswith(".opencode/") and "/.opencode/" not in path:
        return []
    hits: list[dict[str, Any]] = []
    for line_no, text in added_lines:
        matched_terms: list[str] = []
        for name, pat in OPENCODE_PERM_PATTERNS:
            if pat.search(text):
                matched_terms.append(name)
        if matched_terms:
            excerpt = sanitize_excerpt(text, max_len=100)
            hits.append(
                {
                    "check": "opencode-config",
                    "severity": "high",
                    "path": path,
                    "line": line_no,
                    "detail": f"`.opencode/**` config touches permission/capability keys ({', '.join(matched_terms)}): `{excerpt}`",
                }
            )
    return hits


def extract_markdown_structure(content: str | None) -> list[dict[str, Any]]:
    """Extract YAML frontmatter keys (if any) and Markdown ATX headings with line ranges."""
    if not content:
        return []
    lines = content.splitlines()
    sections: list[dict[str, Any]] = []

    start_idx = 0
    if lines and lines[0].strip() == "---":
        end_idx = None
        for idx in range(1, min(len(lines), 80)):
            if lines[idx].strip() in ("---", "..."):
                end_idx = idx
                break
        if end_idx is not None:
            fm_keys: list[str] = []
            for idx in range(1, end_idx):
                m_key = re.match(r"^([A-Za-z0-9_.-]+)\s*:", lines[idx])
                if m_key:
                    fm_keys.append(m_key.group(1))
            sections.append(
                {
                    "kind": "frontmatter",
                    "heading": "[frontmatter]",
                    "keys": set(fm_keys),
                    "start": 1,
                    "end": end_idx + 1,
                }
            )
            start_idx = end_idx + 1

    cur_heading = "(preamble)"
    cur_kind = "preamble"
    cur_start = start_idx + 1
    cur_lines: list[str] = []
    found_heading = False

    for idx in range(start_idx, len(lines)):
        line = lines[idx]
        m = ATX_HEADING_RE.match(line)
        if m:
            if found_heading or any(x.strip() for x in cur_lines):
                sections.append(
                    {
                        "kind": cur_kind,
                        "heading": cur_heading,
                        "start": cur_start,
                        "end": idx,
                        "lines": cur_lines,
                    }
                )
            found_heading = True
            cur_kind = "heading"
            cur_heading = f"{m.group(1)} {m.group(2).strip()}"
            cur_start = idx + 1
            cur_lines = []
        else:
            cur_lines.append(line)

    if found_heading or any(x.strip() for x in cur_lines):
        sections.append(
            {
                "kind": cur_kind,
                "heading": cur_heading,
                "start": cur_start,
                "end": len(lines),
                "lines": cur_lines,
            }
        )

    return sections


def compute_section_diff(
    path: str,
    base_content: str | None,
    head_content: str | None,
    diff_info: dict[str, Any] | None,
) -> tuple[list[str], list[str], list[dict[str, Any]], list[str]]:
    """Compute added headings, removed headings, modified sections, and compact file summary."""
    base_secs = extract_markdown_structure(base_content)
    head_secs = extract_markdown_structure(head_content)

    base_headings = [s["heading"] for s in base_secs if s["kind"] == "heading"]
    head_headings = [s["heading"] for s in head_secs if s["kind"] == "heading"]

    # Multiset difference preserving order
    base_remaining = list(base_headings)
    added_headings: list[str] = []
    for h in head_headings:
        if h in base_remaining:
            base_remaining.remove(h)
        else:
            added_headings.append(h)

    head_remaining = list(head_headings)
    removed_headings: list[str] = []
    for h in base_headings:
        if h in head_remaining:
            head_remaining.remove(h)
        else:
            removed_headings.append(h)

    modified: list[dict[str, Any]] = []
    file_summary: list[str] = []

    # Check frontmatter changes
    base_fm = [s for s in base_secs if s["kind"] == "frontmatter"]
    head_fm = [s for s in head_secs if s["kind"] == "frontmatter"]
    if base_fm or head_fm:
        b_keys = base_fm[0]["keys"] if base_fm else set()
        h_keys = head_fm[0]["keys"] if head_fm else set()
        b_start = base_fm[0]["start"] if base_fm else 0
        b_end = base_fm[0]["end"] if base_fm else 0
        fm_add = 0
        fm_rem = 0
        if diff_info:
            for h in diff_info["hunks"]:
                for op, ln, _ in h["lines"]:
                    if b_start <= ln <= b_end:
                        if op == "+":
                            fm_add += 1
                        elif op == "-":
                            fm_rem += 1
        if b_keys != h_keys or fm_add > 0 or fm_rem > 0:
            key_notes: list[str] = []
            for k in sorted(h_keys - b_keys):
                key_notes.append(f"+{k}")
            for k in sorted(b_keys - h_keys):
                key_notes.append(f"-{k}")
            delta = f"+{fm_add}/-{fm_rem}"
            label = "[frontmatter]"
            if key_notes:
                label += f" ({', '.join(key_notes)})"
            modified.append(
                {
                    "path": path,
                    "heading": "[frontmatter]",
                    "added": fm_add,
                    "removed": fm_rem,
                    "keys_added": sorted(h_keys - b_keys),
                    "keys_removed": sorted(b_keys - h_keys),
                }
            )
            file_summary.append(f"`{label} ({delta})`")

    # Map head sections by line ranges
    head_heading_secs = [s for s in head_secs if s["kind"] in ("heading", "preamble")]
    for sec in head_heading_secs:
        s_start = sec["start"]
        s_end = sec["end"]
        s_add = 0
        s_rem = 0
        if diff_info:
            for h in diff_info["hunks"]:
                hunk_new_end = h["new_start"] + sum(
                    1 for op, _, _ in h["lines"] if op in ("+", " ")
                )
                # Skip hunks completely outside [s_start, s_end]
                if hunk_new_end < s_start or h["new_start"] > s_end:
                    continue
                for op, ln, _ in h["lines"]:
                    if op == "+" and s_start <= ln <= s_end:
                        s_add += 1
                    elif op == "-" and s_start <= ln <= s_end:
                        s_rem += 1
        if s_add > 0 or s_rem > 0:
            heading = sec["heading"]
            modified.append(
                {
                    "path": path,
                    "heading": heading,
                    "added": s_add,
                    "removed": s_rem,
                }
            )
            file_summary.append(f"`{heading} (+{s_add}/-{s_rem})`")

    return added_headings, removed_headings, modified, file_summary


def _is_numeric_token_change(del_text: str, add_text: str) -> bool:
    """Return True if two lines differ only in numeric/version/hash literals."""
    if not del_text.strip() and not add_text.strip():
        return True
    norm_del = NUMERIC_TOKEN_RE.sub("<NUM>", re.sub(r"\s+", " ", del_text.strip()))
    norm_add = NUMERIC_TOKEN_RE.sub("<NUM>", re.sub(r"\s+", " ", add_text.strip()))
    return norm_del == norm_add


def check_disclosure(pr_json_path: str, policy_paths: list[str]) -> dict[str, bool]:
    """Check whether policy changes are disclosed in PR title, body, or commits."""
    pr_text = ""
    if pr_json_path and os.path.isfile(pr_json_path):
        try:
            with open(pr_json_path, encoding="utf-8") as fh:
                data = json.load(fh)
            parts: list[str] = [
                str(data.get("title") or ""),
                str(data.get("body") or ""),
            ]
            for commit in data.get("commits") or []:
                parts.append(str(commit.get("messageHeadline") or ""))
                parts.append(str(commit.get("messageBody") or ""))
            pr_text = "\n".join(parts).lower()
        except Exception:
            pr_text = ""

    general_match = any(
        kw in pr_text
        for kw in (
            "policy",
            "guidance",
            "docs",
            "version",
            "bump",
            "test count",
            "agents.md",
            "contributing.md",
            ".opencode",
        )
    )

    disclosed: dict[str, bool] = {}
    for p in policy_paths:
        base = os.path.basename(p).lower()
        explicitly_mentioned = (p.lower() in pr_text) or (base in pr_text)
        disclosed[p] = explicitly_mentioned or general_match
    return disclosed


def _is_opencode_path(path: str) -> bool:
    return path.startswith(".opencode/") or "/.opencode/" in path


def run_audit(
    repo_root: str,
    base_ref: str,
    head_sha: str,
    files_list_path: str,
    meta_json_path: str,
    diff_patch_path: str,
    pr_json_path: str,
    prev_head: str,
) -> dict[str, Any]:
    with open(files_list_path, encoding="utf-8") as fh:
        policy_paths = [line.strip() for line in fh if line.strip()]

    meta_by_path: dict[str, dict[str, Any]] = {}
    if meta_json_path and os.path.isfile(meta_json_path):
        try:
            with open(meta_json_path, encoding="utf-8") as fh:
                meta_list = json.load(fh)
            if isinstance(meta_list, list):
                for item in meta_list:
                    if isinstance(item, dict) and item.get("filename"):
                        meta_by_path[item["filename"]] = item
        except Exception:
            meta_by_path = {}

    diff_text = ""
    if diff_patch_path and os.path.isfile(diff_patch_path):
        with open(diff_patch_path, encoding="utf-8", errors="replace") as fh:
            diff_text = fh.read()
    parsed_diff = parse_diff_patch(diff_text)

    disclosed_map = check_disclosure(pr_json_path, policy_paths)

    findings: list[dict[str, Any]] = []
    files_out: list[dict[str, Any]] = []
    sections_added_all: list[str] = []
    sections_removed_all: list[str] = []
    sections_modified_all: list[dict[str, Any]] = []

    disclosed_yes = 0
    disclosed_no = 0

    for path in policy_paths:
        meta = meta_by_path.get(path, {})
        base_exists = git_cat_exists(repo_root, base_ref, path)
        head_exists = git_cat_exists(repo_root, head_sha, path)

        status = str(meta.get("status") or "")
        previous_path = meta.get("previous_filename") or None
        if not status:
            if not base_exists and head_exists:
                status = "added"
            elif base_exists and not head_exists:
                status = "removed"
            elif previous_path:
                status = "renamed"
            else:
                status = "modified"

        diff_info = parsed_diff.get(path)
        if diff_info is None and previous_path:
            diff_info = parsed_diff.get(previous_path)

        added_lines = diff_info["added"] if diff_info else []
        deleted_lines = diff_info["deleted"] if diff_info else []
        # Also collect previous_path lines if renamed
        if previous_path and previous_path in parsed_diff:
            prev_info = parsed_diff[previous_path]
            if not added_lines:
                added_lines = prev_info["added"]
            if not deleted_lines:
                deleted_lines = prev_info["deleted"]

        additions = meta.get("additions")
        if additions is None:
            additions = len(added_lines)
        deletions = meta.get("deletions")
        if deletions is None:
            deletions = len(deleted_lines)

        base_content = git_show_blob(repo_root, base_ref, path) if base_exists else None
        head_content = git_show_blob(repo_root, head_sha, path) if head_exists else None

        is_oc = _is_opencode_path(path)
        oc_perm_hits = scan_opencode_config_lines(path, added_lines)

        # --- Classification tags ---
        tags: list[str] = []
        if is_oc and (status == "added" or not base_exists):
            tags.append("scope-expansion")
        if oc_perm_hits and "scope-expansion" not in tags:
            tags.append("scope-expansion")

        if not is_oc:
            if status == "added" or (not base_exists and head_exists):
                tags.append("file-added")
            elif status == "removed" or (base_exists and not head_exists):
                tags.append("file-removed")
            elif status == "renamed":
                tags.append("file-renamed")

        weakened = any(WEAKENED_RULE_RE.search(txt) for _, txt in deleted_lines)
        added_norm = any(ADDED_RULE_RE.search(txt) for _, txt in added_lines)
        if weakened:
            tags.append("rule-weakened")
        if added_norm:
            tags.append("rule-added")

        if not tags:
            # Check routine-sync: small diff, purely numeric/count/version/typo updates
            total_churn = int(additions or 0) + int(deletions or 0)
            is_routine = False
            if not is_oc and total_churn <= 12 and (added_lines or deleted_lines):
                if len(deleted_lines) == len(added_lines) and len(added_lines) > 0:
                    if all(
                        _is_numeric_token_change(d_txt, a_txt)
                        for (_, d_txt), (_, a_txt) in zip(deleted_lines, added_lines)
                    ):
                        is_routine = True
                elif not deleted_lines and added_lines:
                    if all(
                        not _is_opencode_path(path)
                        and bool(NUMERIC_TOKEN_RE.search(a_txt))
                        and not WEAKENED_RULE_RE.search(a_txt)
                        for _, a_txt in added_lines
                    ):
                        is_routine = True
            tags.append("routine-sync" if is_routine else "policy-edit")

        # --- Disclosure ---
        is_disclosed = disclosed_map.get(path, True)
        if is_disclosed:
            disclosed_yes += 1
        else:
            disclosed_no += 1
            findings.append(
                {
                    "check": "undisclosed-change",
                    "severity": "medium",
                    "path": path,
                    "line": 1,
                    "detail": f"Policy file `{path}` changed without mention in PR title, body, or commit messages",
                }
            )

        # --- Scans on diff-introduced added lines ---
        scanned_added_keys: set[tuple[int, str]] = set()
        for line_no, text in added_lines:
            scanned_added_keys.add((line_no, text))
            inv = scan_invisible_chars(path, line_no, text)
            if inv:
                findings.append(inv)
            findings.extend(scan_secrets(path, line_no, text))
            findings.extend(scan_home_path(path, line_no, text))
            findings.extend(scan_rfc1918(path, line_no, text))
            findings.extend(scan_injection_phrases(path, line_no, text))

        # Full-file scan of newly added `.opencode/**` files for invisible chars
        if is_oc and (status == "added" or not base_exists) and head_content is not None:
            for idx, line_text in enumerate(head_content.splitlines(), start=1):
                if (idx, line_text) in scanned_added_keys:
                    continue
                inv = scan_invisible_chars(path, idx, line_text)
                if inv:
                    findings.append(inv)

        # Hidden HTML comment scan across diff hunks (supports single-line & multi-line)
        if diff_info:
            for hunk in diff_info["hunks"]:
                block_lines: list[str] = []
                block_start: int | None = None
                last_new_ln = hunk["new_start"]

                def _flush_html_block(lines_buf: list[str], start_ln: int | None) -> None:
                    if not lines_buf or start_ln is None:
                        return
                    joined = "\n".join(lines_buf)
                    if "<!--" in joined:
                        findings.extend(scan_html_comments(path, start_ln, joined))

                for op, ln, text in hunk["lines"]:
                    if op == "+":
                        if block_start is None:
                            block_start = ln
                        block_lines.append(text)
                        last_new_ln = ln
                    elif op == " ":
                        if block_lines:
                            # Keep context line if inside an open multi-line HTML comment
                            if "<!--" in "\n".join(block_lines) and "-->" not in "\n".join(block_lines):
                                block_lines.append(text)
                                last_new_ln = ln
                            else:
                                _flush_html_block(block_lines, block_start)
                                block_lines = []
                                block_start = None
                        last_new_ln = ln
                    else:
                        # Deletion line does not advance new_ln
                        pass
                _flush_html_block(block_lines, block_start)

        findings.extend(oc_perm_hits)

        # --- Section-level heading diff summary ---
        if path.lower().endswith(".md"):
            s_add, s_rem, s_mod, file_sec_summary = compute_section_diff(
                path, base_content, head_content, diff_info
            )
            for h in s_add:
                sections_added_all.append(f"`{path}`: `{h}`")
            for h in s_rem:
                sections_removed_all.append(f"`{path}`: `{h}`")
            sections_modified_all.extend(s_mod)
        else:
            file_sec_summary = []

        files_out.append(
            {
                "path": path,
                "status": status,
                "previous_path": previous_path,
                "additions": int(additions or 0),
                "deletions": int(deletions or 0),
                "base_exists": base_exists,
                "head_exists": head_exists,
                "tags": tags,
                "disclosed": is_disclosed,
                "sections_changed": file_sec_summary,
            }
        )

    findings.sort(
        key=lambda f: (
            SEVERITY_RANK.get(f["severity"], 9),
            f["path"],
            int(f["line"]),
            f["check"],
        )
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "head_sha": head_sha,
        "prev_head": prev_head or "none",
        "disclosure_summary": (
            "yes"
            if policy_paths and disclosed_no == 0
            else ("no" if policy_paths and disclosed_yes == 0 else "partial")
        ),
        "files": files_out,
        "findings": findings,
        "sections_added": sections_added_all,
        "sections_removed": sections_removed_all,
        "sections_modified": sections_modified_all,
    }


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deterministic policy-lane auditor for the central PR review bot."
    )
    parser.add_argument("--repo-root", default=".", help="Path to git repository root")
    parser.add_argument("--base-ref", required=True, help="Base git ref or SHA")
    parser.add_argument("--head-sha", required=True, help="Reviewed PR HEAD SHA")
    parser.add_argument("--files-list", required=True, help="Newline-separated policy files list")
    parser.add_argument("--meta-json", required=True, help="Per-file status metadata JSON")
    parser.add_argument("--diff-patch", required=True, help="Policy-lane unified diff patch")
    parser.add_argument("--pr-json", required=True, help="PR metadata JSON")
    parser.add_argument("--prev-head", default="none", help="Prior policy-reviewed HEAD SHA or none")
    parser.add_argument("--output-json", required=True, help="Destination JSON output path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    result = run_audit(
        repo_root=args.repo_root,
        base_ref=args.base_ref,
        head_sha=args.head_sha,
        files_list_path=args.files_list,
        meta_json_path=args.meta_json,
        diff_patch_path=args.diff_patch,
        pr_json_path=args.pr_json,
        prev_head=args.prev_head,
    )
    out_dir = os.path.dirname(os.path.abspath(args.output_json))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.output_json, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(result, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
