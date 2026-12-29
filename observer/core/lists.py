"""Stacked list files and additive user-list merge.

A list file is one domain per line, `#` comments and blank lines allowed.
The user owns ``/etc/zapret/user-lists/*``; the Observer only appends missing
entries to a managed block at the end of the user's file, preserving the
original text, comments and line order. A manual exclusion (``!domain``) has
priority: an excluded domain is never re-added. A domain the user deleted is
remembered in state so it is not re-added without consent.

Managed additions are isolated in a block delimited by:

    # >>> observer:managed (source=...; reason=...)
    # source=<provenance>
    example.com
    # <<< observer:managed
"""

from __future__ import annotations

import os
import re

from .errors import InvalidRequest
from .util import atomic_write_text

MANAGED_BEGIN = "# >>> observer:managed"
MANAGED_END = "# <<< observer:managed"
_DOMAIN_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
_IPV4_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


class ListFormatError(InvalidRequest):
    reason = "invalid_list"


def normalize_entry(raw):
    """Return a bare domain/pattern or None for blanks and comments."""
    line = raw.strip()
    if not line or line.startswith("#"):
        return None
    return line


def parse_list_text(text):
    """Split list text into active entries, exclusions and comments."""
    entries = []
    exclusions = set()
    comments = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            if line.startswith(MANAGED_BEGIN) or line.startswith(MANAGED_END):
                continue
            comments.append(line)
            continue
        if line.startswith("!"):
            value = line[1:].strip().lower()
            if value:
                exclusions.add(value)
            continue
        value = line.lower()
        if value not in entries:
            entries.append(value)
    return entries, exclusions, comments


def validate_entry(entry):
    """Return None if the entry is syntactically plausible, else a message."""
    value = entry.strip()
    if not value or value.startswith("#") or value.startswith("!"):
        return "empty or comment entry"
    if " " in value or "\t" in value:
        return "entry contains whitespace: %r" % entry
    if value.startswith("/") or value.startswith("http://") or value.startswith("https://"):
        return "entry must be a host/domain or pattern, not a path/url: %r" % entry
    candidate = value
    if candidate.startswith("*."):
        candidate = candidate[2:]
    if candidate.startswith("."):
        candidate = candidate[1:]
    if _IPV4_RE.match(candidate):
        octets = [int(p) for p in candidate.split(".")]
        if any(o > 255 for o in octets):
            return "invalid IPv4 entry: %r" % entry
        return None
    if not _DOMAIN_RE.match(candidate):
        return "invalid domain entry: %r" % entry
    return None


def validate_list_text(text, *, required=False, min_entries=0, max_entries=None,
                       max_growth=None, previous_count=None, name="list"):
    """Return a list of problems. Empty result means the list is acceptable."""
    problems = []
    seen = set()
    entries = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        bad = validate_entry(line)
        if bad:
            problems.append("%s: %s" % (name, bad))
            continue
        value = line.lower()
        if value in seen:
            problems.append("%s: duplicate entries present: %s" % (name, value))
            continue
        seen.add(value)
        entries.append(value)
    if len(set(entries)) != len(entries):
        problems.append("%s: duplicate entries present" % name)
    if required and not entries:
        problems.append("%s: required list is empty" % name)
    if min_entries and len(entries) < min_entries:
        problems.append("%s: too few entries (%d < %d)" % (name, len(entries), min_entries))
    if max_entries is not None and len(entries) > max_entries:
        problems.append("%s: too many entries (%d > %d)" % (name, len(entries), max_entries))
    if max_growth is not None and previous_count is not None and previous_count > 0:
        growth = (len(entries) - previous_count) / float(previous_count)
        if growth > max_growth:
            problems.append("%s: unexpected growth +%.0f%%" % (name, growth * 100))
    return problems


def load_list(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def _split_managed_blocks(lines):
    """Return (body_lines, blocks) where blocks is a list of (source, entries, header_comment)."""
    body = []
    blocks = []
    inside = False
    current = None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(MANAGED_BEGIN):
            inside = True
            source = None
            info = {}
            for part in stripped.split("(", 1)[-1].rstrip(")").split(";"):
                if "=" in part:
                    key, value = part.split("=", 1)
                    info[key.strip()] = value.strip()
            source = info.get("source")
            current = {"source": source, "entries": [], "provenance": []}
            continue
        if stripped.startswith(MANAGED_END):
            if current is not None:
                blocks.append(current)
            current = None
            inside = False
            continue
        if inside and current is not None:
            if stripped.startswith("# source="):
                current["provenance"].append(stripped[len("# source="):].strip())
                continue
            entry = normalize_entry(line)
            if entry and not entry.startswith("#"):
                current["entries"].append(entry.lower())
            continue
        body.append(line)
    return body, blocks


def _render_block(source, entries, provenance=None):
    lines = ["%s (source=%s; reason=%s)" % (MANAGED_BEGIN, source, "managed-additions")]
    if provenance:
        lines.append("# source=%s" % provenance)
    lines.extend(entries)
    lines.append(MANAGED_END)
    return lines


def merge_managed_text(user_text, desired, *, source, excluded_deleted=None, provenance=None):
    """Return (merged_text, added, skipped_excluded, skipped_present).

    *desired* is the ordered list of base-snapshot entries the Observer would
    like the user to have. The user's own body and comments are untouched.
    """
    excluded_deleted = set(excluded_deleted or ())
    lines = user_text.splitlines()
    has_trailing_newline = user_text.endswith("\n") or user_text == ""
    body, blocks = _split_managed_blocks(lines)

    _, exclusions, _ = parse_list_text(user_text)
    present = {e.lower() for e in parse_list_text("\n".join(body))[0]}
    for block in blocks:
        present.update(block["entries"])

    new_entries = []
    skipped_excluded = []
    skipped_present = []
    seen_new = set()
    for raw in desired:
        entry = normalize_entry(raw)
        if not entry:
            continue
        entry = entry.lower()
        if entry in exclusions or entry in excluded_deleted:
            skipped_excluded.append(entry)
            continue
        if entry in present or entry in seen_new:
            skipped_present.append(entry)
            continue
        seen_new.add(entry)
        new_entries.append(entry)

    # Existing managed entries from earlier runs that remain desired stay in
    # their block; entries the user deleted from our block are remembered as
    # excluded and not restored.
    existing_managed = []
    for block in blocks:
        for entry in block["entries"]:
            if entry not in existing_managed:
                existing_managed.append(entry)
    desired_lower = {normalize_entry(raw).lower() for raw in desired if normalize_entry(raw)}
    kept = [e for e in existing_managed
            if e in desired_lower and e not in exclusions and e not in excluded_deleted]
    block_entries = list(kept)
    for entry in new_entries:
        if entry not in block_entries:
            block_entries.append(entry)

    out = list(body)
    # Preserve the original text byte-for-byte when nothing changes.
    if block_entries:
        if out and out[-1].strip():
            out.append("")
        out.extend(_render_block(source, block_entries, provenance=provenance))
    if out:
        text = "\n".join(out)
        if has_trailing_newline or text:
            text += "\n"
    else:
        text = ""
    return text, new_entries, skipped_excluded, skipped_present


def managed_entries(text):
    _, blocks = _split_managed_blocks(text.splitlines())
    result = []
    for block in blocks:
        result.extend(block["entries"])
    return result


def diff_lists(old_text, new_text):
    """Return a structured diff: added, removed, and the managed block."""
    old_entries, old_excl, _ = parse_list_text(old_text)
    new_entries, new_excl, _ = parse_list_text(new_text)
    old_set = set(old_entries)
    new_set = set(new_entries)
    return {
        "added": [e for e in new_entries if e not in old_set],
        "removed": [e for e in old_entries if e not in new_set],
        "exclusions_added": sorted(new_excl - old_excl),
        "exclusions_removed": sorted(old_excl - new_excl),
        "managed": managed_entries(new_text),
    }


def merge_user_list_file(path, desired, *, source, excluded_deleted=None, provenance=None,
                         dry_run=False):
    """Merge *desired* into the user list file at *path*.

    Returns a dict with before/after text, added entries and skipped entries.
    When ``dry_run`` is true the file is not written.
    """
    before = load_list(path)
    after, added, skipped_excluded, skipped_present = merge_managed_text(
        before, desired, source=source, excluded_deleted=excluded_deleted, provenance=provenance
    )
    if not dry_run and after != before:
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        atomic_write_text(path, after)
    return {
        "path": path,
        "changed": after != before,
        "before": before,
        "after": after,
        "added": added,
        "skipped_excluded": skipped_excluded,
        "skipped_present": skipped_present,
    }
